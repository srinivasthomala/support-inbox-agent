"""Durable scheduled work: follow-ups, closing quiet leads, and notifications.

Jobs live in the database, so a restart or a deploy loses nothing: the next
tick picks up whatever is due. Each job is claimed atomically
(pending -> running) before it runs, so two workers can never both send the
same follow-up.

Failure handling, chosen so nothing is sent twice and nothing is lost silently:
- an exception: retried up to 3 times with a growing delay, then marked failed
  and a person is told in Slack;
- a job stuck in "running" (the process died mid-job): never retried, because
  the email may already have gone out. It is marked failed and a person is
  asked to check.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import utcnow
from app.integrations.slack import slack_escape
from app.leads.models import CLOSED, WAITING_ON_LEAD, Job, Lead, LeadMessage
from app.leads.pipeline import (
    after_run, followup_message, hand_to_person, limit_reason, run_lead_agent, schedule, sync_sheet,
)
from app.leads.services import LEAD_LOCK, LeadServices, add_event, alias_address
from app.leads.tools import reply_subject

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
STALE_AFTER = timedelta(minutes=15)

# Extra job kinds registered by other modules (the client home's request form).
EXTRA_HANDLERS: dict[str, Callable[[Session, Job, Settings], None]] = {}


def _aware(dt):
    from datetime import timezone

    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fallback_followup(lead: Lead, n: int, s: Settings) -> str:
    """Plain wording used only when the model can't write the follow-up. No prices,
    no offers: nothing that could be wrong."""
    link = f"\n\nIf a quick call is easier, you can book 15 minutes here: {s.booking_url}" if s.booking_url else ""
    if n == 1:
        text = (f"Hi {lead.first_name},\n\nJust checking you saw my note about wholesale coffee for "
                f"{lead.business_name or 'your business'}. Happy to answer any questions or send samples.{link}")
    else:
        text = (f"Hi {lead.first_name},\n\nOne last check-in from me. If the timing isn't right, no problem at all, "
                f"just reply whenever you're ready and we'll pick it up.{link}")
    return f"{text}\n\n{s.leads_signature}"


def run_followup(db: Session, job: Job, services: LeadServices, client, s: Settings) -> None:
    lead = db.get(Lead, job.ref_id)
    if lead is None or lead.status != WAITING_ON_LEAD:
        return  # booked, waiting for approval, with a person, or closed: nothing to chase
    if lead.last_inbound_at and _aware(lead.last_inbound_at) > _aware(job.created_at):
        return  # they replied after this was scheduled
    if lead.last_outbound_at and _aware(lead.last_outbound_at) > _aware(job.created_at):
        return  # something already went out since (e.g. a retry after a late failure): never send twice
    why = limit_reason(db, lead, s)
    if why:
        hand_to_person(db, lead, services, why)
        return
    since = _aware(lead.last_outbound_at or lead.created_at)
    days_quiet = (utcnow() - since).total_seconds() / 86400
    reply_to = alias_address(getattr(services.inbox, "address", ""), s.leads_inbox_tag)
    run, toolbox = run_lead_agent(db, lead, services, client, s, mode="followup",
                                  message=followup_message(db, lead, job.n, days_quiet), reply_to=reply_to,
                                  followup_n=job.n)
    if toolbox.final_action == "escalated":
        sync_sheet(db, lead, services, run.id)
        return
    if toolbox.final_action != "replied":
        body = fallback_followup(lead, job.n, s)
        message_id = services.inbox.send_reply(
            to=lead.email, subject=reply_subject(lead.subject), body=body, thread_id=lead.thread_id,
            in_reply_to=lead.last_rfc822_id, reply_to=reply_to)
        now = utcnow()
        msg = LeadMessage(lead_id=lead.id, direction="out", kind="followup", body=body, at=now,
                          message_id=message_id or f"local-out-{lead.id}-{now.timestamp()}")
        db.add(msg)
        lead.last_outbound_at = now
        db.commit()
        add_event(db, lead.id, "followup_fallback", actor="agent", run_id=run.id, n=job.n, body=body,
                  reason=run.status)
        anchor = msg.message_id
    else:
        anchor = toolbox.sent_message.message_id
    lead.followups_sent += 1
    lead.followups_total += 1
    db.commit()
    after_run(db, lead, services, s, run, toolbox)
    if job.n == 1:
        schedule(db, "followup", lead, 2, utcnow() + timedelta(days=s.followup_2_days), anchor)
    else:
        schedule(db, "close", lead, 0, utcnow() + timedelta(days=s.close_after_days), anchor)


def run_close(db: Session, job: Job, services: LeadServices, s: Settings) -> None:
    lead = db.get(Lead, job.ref_id)
    if lead is None or lead.status != WAITING_ON_LEAD:
        return
    if lead.last_inbound_at and _aware(lead.last_inbound_at) > _aware(job.created_at):
        return
    lead.status, lead.closed_reason, lead.closed_at = CLOSED, "no_reply", utcnow()
    db.commit()
    add_event(db, lead.id, "closed_no_reply", actor="system", followups=lead.followups_sent)
    sync_sheet(db, lead, services)


def _alert(services: LeadServices, text: str) -> None:
    try:
        services.notifier.post_escalation(text)
    except Exception:
        logger.exception("could not post scheduler alert")


def _job_label(db: Session, job: Job) -> str:
    if job.kind in ("followup", "close"):
        lead = db.get(Lead, job.ref_id)
        who = f"{slack_escape(lead.title)} ({lead.email})" if lead else f"lead {job.ref_id}"
        return f"{'follow-up ' + str(job.n) if job.kind == 'followup' else 'closing'} for {who}"
    return f"{job.kind} #{job.ref_id}"


def recover_stale(db: Session, services: LeadServices | None) -> int:
    cutoff = utcnow() - STALE_AFTER
    stale = list(db.scalars(select(Job).where(Job.status == "running", Job.started_at < cutoff)))
    for job in stale:
        job.status, job.finished_at = "failed", utcnow()
        job.last_error = "Stopped while running (restart?). Not retried, to avoid sending twice."
        db.commit()
        if job.kind in ("followup", "close"):
            add_event(db, job.ref_id, "job_stuck", actor="system", ok=False, kind=job.kind, n=job.n)
        if services is not None:
            _alert(services, f"*Scheduler*: the {_job_label(db, job)} was interrupted. It may or may not have "
                             "gone out, so it was not retried. Please check the thread.")
    return len(stale)


def run_due_jobs(db: Session, services: LeadServices | None, client, s: Settings, limit: int = 20) -> int:
    recover_stale(db, services)
    now = utcnow()
    due = list(db.scalars(select(Job.id).where(Job.status == "pending", Job.due_at <= now)
                          .order_by(Job.due_at).limit(limit)))
    return sum(1 for job_id in due if run_one(db, job_id, services, client, s))


def run_one(db: Session, job_id: int, services: LeadServices | None, client, s: Settings) -> bool:
    """Claim one pending job and run it. False if someone else had it or it failed."""
    claimed = db.execute(update(Job).where(Job.id == job_id, Job.status == "pending")
                         .values(status="running", started_at=utcnow(), attempts=Job.attempts + 1)).rowcount
    db.commit()
    if not claimed:
        return False
    job = db.get(Job, job_id)
    db.refresh(job)
    try:
        with LEAD_LOCK:
            if job.kind == "followup":
                run_followup(db, job, services, client, s)
            elif job.kind == "close":
                run_close(db, job, services, s)
            elif job.kind in EXTRA_HANDLERS:
                EXTRA_HANDLERS[job.kind](db, job, s)
            else:
                raise ValueError(f"unknown job kind {job.kind}")
        job.status, job.finished_at, job.last_error = "done", utcnow(), None
        db.commit()
        return True
    except Exception as e:
        logger.exception("job %s (%s) failed", job_id, job.kind)
        db.rollback()
        job = db.get(Job, job_id)
        job.last_error = f"{type(e).__name__}: {e}"[:500]
        if job.attempts < MAX_ATTEMPTS:
            job.status, job.due_at = "pending", utcnow() + timedelta(minutes=5 * job.attempts)
            db.commit()
        else:
            job.status, job.finished_at = "failed", utcnow()
            db.commit()
            if job.kind in ("followup", "close"):
                add_event(db, job.ref_id, "job_failed", actor="system", ok=False, kind=job.kind, n=job.n,
                          error=job.last_error)
            if services is not None:
                _alert(services, f"*Scheduler*: the {_job_label(db, job)} failed {MAX_ATTEMPTS} times "
                                 f"({slack_escape(job.last_error)}). Please handle it by hand.")
        return False
