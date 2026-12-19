"""A person's decision on an offer (the Slack Approve / Reject buttons).

Same pattern as refunds in the support agent: an atomic pending -> decided
claim, so a double click or two people clicking at once changes nothing the
second time; and the rules are checked again at click time, in case the price
list changed since the agent asked.
"""
from __future__ import annotations

import logging

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import utcnow
from app.leads import rules
from app.leads.models import WAITING_APPROVAL, WAITING_ON_LEAD, WITH_PERSON, Lead, LeadMessage, QuoteApproval
from app.leads.pipeline import cancel_jobs, schedule_first_followup, sync_sheet
from app.leads.services import LEAD_LOCK, LeadServices, add_event, alias_address
from app.leads.tools import offer_text, reply_subject

logger = logging.getLogger(__name__)


def decide(db: Session, approval_id: int, approve: bool, decided_by: str, services: LeadServices,
           s: Settings) -> str:
    with LEAD_LOCK:
        return _decide(db, approval_id, approve, decided_by, services, s)


def _decide(db, approval_id, approve, decided_by, services: LeadServices, s: Settings) -> str:
    new_status = "approved" if approve else "rejected"
    claimed = db.execute(
        update(QuoteApproval)
        .where(QuoteApproval.id == approval_id, QuoteApproval.status == "pending")
        .values(status=new_status, decided_by=decided_by, decided_at=utcnow())
    ).rowcount
    db.commit()
    approval = db.get(QuoteApproval, approval_id)
    if approval is None:
        return "That offer no longer exists."
    if not claimed:
        return f"Already {approval.status}."
    lead = db.get(Lead, approval.lead_id)
    details = offer_text(lead, approval)

    if approve:
        try:
            rules.check_offer(approval.product_id, approval.kg_per_week,
                              approval.discount_pct if approval.kind == "discount" else None,
                              approval.offer_price_per_kg if approval.kind != "discount" else None)
        except rules.OfferRejected as e:
            approval.status = "rejected"
            db.commit()
            msg = f"Not sent: the offer no longer passes the rules ({e})"
            services.notifier.update_approval(approval.slack_ts, f"{details}\n\n:warning: {msg}")
            add_event(db, lead.id, "offer_blocked", actor="system", ok=False, approval_id=approval.id, error=str(e))
            lead.status = WITH_PERSON
            db.commit()
            return msg
        reply_to = alias_address(getattr(services.inbox, "address", ""), s.leads_inbox_tag)
        message_id = services.inbox.send_reply(
            to=lead.email, subject=reply_subject(lead.subject), body=approval.reply_if_approved,
            thread_id=lead.thread_id, in_reply_to=lead.last_rfc822_id, reply_to=reply_to)
        now = utcnow()
        msg = LeadMessage(lead_id=lead.id, direction="out", kind="offer", body=approval.reply_if_approved, at=now,
                          message_id=message_id or f"local-offer-{approval.id}")
        db.add(msg)
        lead.last_outbound_at = now
        if lead.status == WAITING_APPROVAL:
            lead.status = WAITING_ON_LEAD
        db.commit()
        add_event(db, lead.id, "person_decision", actor="person", approval_id=approval.id, decision="approved",
                  body=approval.reply_if_approved)
        schedule_first_followup(db, lead, s, msg.message_id)
        text = (f":white_check_mark: Approved by {decided_by}. The offer was emailed to the lead in the same "
                "thread. Follow-ups resume in 2 days if they go quiet.")
    else:
        lead.status = WITH_PERSON
        db.commit()
        cancel_jobs(db, lead.id)
        add_event(db, lead.id, "person_decision", actor="person", approval_id=approval.id, decision="rejected")
        text = (f":x: Rejected by {decided_by}. Nothing was offered and the agent has stopped on this lead; "
                "please reply to them yourself.")
    services.notifier.update_approval(approval.slack_ts, f"{details}\n\n{text}")
    sync_sheet(db, lead, services)
    return text
