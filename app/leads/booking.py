"""Cal.com booking webhook: when a lead books the call, mark them booked.

Cal.com signs each webhook with the secret you set on the webhook
(X-Cal-Signature-256: hex HMAC-SHA256 of the raw body). Unsigned or wrongly
signed requests are rejected. The booking is matched to the most recent lead
with the attendee's email address.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.integrations.slack import slack_escape
from app.leads.models import BOOKED, WAITING_ON_LEAD, WITH_PERSON, Lead
from app.leads.pipeline import cancel_jobs, gmail_link, schedule_first_followup, sync_sheet
from app.leads.services import LEAD_LOCK, LeadServices, add_event

logger = logging.getLogger(__name__)


def signature_ok(body: bytes, signature: str, secret: str) -> bool:
    if not secret or not signature:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.strip().lower())


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def handle_booking(db: Session, payload: dict, services: LeadServices, s: Settings) -> str:
    event = payload.get("triggerEvent", "")
    data = payload.get("payload") or {}
    emails = [a.get("email", "").lower() for a in data.get("attendees") or [] if a.get("email")]
    if not emails:
        return "no attendee"
    with LEAD_LOCK:
        lead = db.scalar(select(Lead).where(Lead.email.in_(emails)).order_by(Lead.created_at.desc()))
        if lead is None:
            return "no matching lead"
        start = _parse_time(data.get("startTime"))
        if event == "BOOKING_CREATED" or event == "BOOKING_RESCHEDULED":
            was = lead.status
            lead.booked_for = start
            if lead.status != WITH_PERSON:
                lead.status, lead.closed_reason, lead.closed_at = BOOKED, None, None
            db.commit()
            cancelled = cancel_jobs(db, lead.id)
            add_event(db, lead.id, "booked", actor="lead", start=start.isoformat() if start else None,
                      rescheduled=event == "BOOKING_RESCHEDULED", cancelled_followups=cancelled)
            when = f"{start:%a %b %d, %H:%M} UTC" if start else "a time to be confirmed"
            services.notifier.post_escalation(
                f":calendar: *Call booked* with {slack_escape(lead.business_name or lead.contact_name or lead.email)} "
                f"for {when}. Score: {lead.score}.{' (A person already owns this lead.)' if was == WITH_PERSON else ''}"
                f"\n{gmail_link(lead)}")
            sync_sheet(db, lead, services)
            return "booked"
        if event == "BOOKING_CANCELLED":
            if lead.status == BOOKED:
                lead.status, lead.booked_for = WAITING_ON_LEAD, None
                db.commit()
                add_event(db, lead.id, "booking_cancelled", actor="lead")
                anchor = f"cancel-{data.get('uid') or (start.isoformat() if start else 'booking')}"
                schedule_first_followup(db, lead, s, anchor)
                sync_sheet(db, lead, services)
            return "cancelled"
        return "ignored"

