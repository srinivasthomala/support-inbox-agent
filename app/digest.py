"""The weekly digest: one email every Monday morning to the business owner.

What both agents did last week, in plain words, read from their own records:
the same numbers the dashboard shows, counted for the seven days before Monday.
Nothing here is written by a model, so nothing can be made up.

Scheduling uses the durable job table: each scheduler tick makes sure next
Monday's digest is queued (its key is unique, so it is queued once), and the
scheduler sends it when it is due. A digest missed while the app was down goes
out as soon as it is back. Off until DIGEST_TO is set.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from html import escape
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.dashboard import AUTOMATIC, _aware, _money
from app.db import ProcessedEmail, RefundApproval, utcnow
from app.leads.dashboard import booked_lead_ids, real_leads, short_time
from app.leads.models import Job, Lead, LeadMessage
from app.leads.scheduler import EXTRA_HANDLERS

logger = logging.getLogger(__name__)

KIND = "weekly_digest"
SEND_AT = time(9, 0)  # Monday, in the owner's time zone


# --- When --------------------------------------------------------------------------------
def _tz(s: Settings) -> tzinfo:
    try:
        return ZoneInfo(s.digest_timezone)
    except Exception:
        logger.warning("unknown DIGEST_TIMEZONE %r, using UTC", s.digest_timezone)
        return timezone.utc


def next_send_time(now: datetime, s: Settings) -> datetime:
    """The next Monday at 9:00 in the owner's time zone, as UTC (now itself if it is exactly then)."""
    local = _aware(now).astimezone(_tz(s))
    monday = local.date() - timedelta(days=local.weekday())
    at = datetime.combine(monday, SEND_AT, tzinfo=local.tzinfo)
    if at < local:
        at = datetime.combine(monday + timedelta(days=7), SEND_AT, tzinfo=local.tzinfo)
    return at.astimezone(timezone.utc)


def week_for(monday: date, s: Settings) -> tuple[datetime, datetime]:
    """The seven days before the Monday a digest is sent on: Monday 00:00 to Monday 00:00, local."""
    end = datetime.combine(monday, time(0, 0), tzinfo=_tz(s))
    return end - timedelta(days=7), end


def ensure_next_digest(db: Session, s: Settings, now: datetime | None = None) -> Job | None:
    """Queue next Monday's digest if it is not queued yet. Safe to call on every tick."""
    if not s.digest_to:
        return None
    due = next_send_time(now or utcnow(), s)
    key = f"digest:{due.astimezone(_tz(s)).date().isoformat()}"
    existing = db.scalar(select(Job).where(Job.key == key))
    if existing:
        return existing
    job = Job(key=key, kind=KIND, ref_id=0, due_at=due, status="pending", created_at=utcnow())
    db.add(job)
    try:
        db.commit()
    except IntegrityError:  # another worker queued it first
        db.rollback()
        return db.scalar(select(Job).where(Job.key == key))
    return job


# --- What --------------------------------------------------------------------------------
@dataclass
class Digest:
    start: datetime  # local
    end: datetime  # local, exclusive
    emails: int = 0
    automatic: int = 0
    refunds_approved: int = 0
    refunds_total: float = 0.0
    escalated: int = 0
    avg_seconds: float | None = None
    leads: int = 0
    replied: int = 0
    typical_first_reply: float | None = None
    hot: int = 0
    booked: int = 0
    followups: int = 0
    waiting: list[dict] = field(default_factory=list)

    @property
    def quiet(self) -> bool:
        return self.emails == 0 and self.leads == 0


def _in_week(dt: datetime | None, start: datetime, end: datetime) -> bool:
    return dt is not None and start <= _aware(dt) < end


def collect(db: Session, start: datetime, end: datetime) -> Digest:
    """Count the week [start, end) from the agents' own records."""
    from app.home import waiting_items  # app.home registers this module's handler; import late

    d = Digest(start=start, end=end)
    s_utc, e_utc = start.astimezone(timezone.utc), end.astimezone(timezone.utc)

    emails = [e for e in db.scalars(select(ProcessedEmail).where(
        ProcessedEmail.created_at >= s_utc, ProcessedEmail.created_at < e_utc)) if e.outcome != "processing"]
    d.emails = len(emails)
    d.automatic = sum(1 for e in emails if e.outcome in AUTOMATIC)
    d.escalated = sum(1 for e in emails if e.outcome == "escalated")
    timed = [e.latency_ms / 1000 for e in emails if e.steps > 0 and e.latency_ms]
    d.avg_seconds = sum(timed) / len(timed) if timed else None

    approved = db.scalars(select(RefundApproval).where(
        RefundApproval.status == "approved", RefundApproval.decided_at >= s_utc,
        RefundApproval.decided_at < e_utc)).all()
    d.refunds_approved = len(approved)
    d.refunds_total = sum(a.amount for a in approved)

    leads = real_leads(list(db.scalars(select(Lead).where(Lead.created_at >= s_utc, Lead.created_at < e_utc))))
    d.leads = len(leads)
    firsts = sorted(lead.first_reply_seconds for lead in leads if lead.first_reply_seconds is not None)
    d.replied = len(firsts)
    d.typical_first_reply = firsts[len(firsts) // 2] if firsts else None
    d.hot = sum(1 for lead in leads if lead.score == "hot")
    d.booked = len(booked_lead_ids(db, s_utc) - booked_lead_ids(db, e_utc))
    d.followups = db.scalar(select(func.count()).select_from(LeadMessage).where(
        LeadMessage.direction == "out", LeadMessage.kind == "followup",
        LeadMessage.at >= s_utc, LeadMessage.at < e_utc)) or 0

    d.waiting = waiting_items(db)
    return d


# --- Words -------------------------------------------------------------------------------
def _n(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _range(d: Digest) -> str:
    last = d.end - timedelta(days=1)
    if d.start.month == last.month:
        return f"{d.start.day} to {last.day} {last:%b}"
    return f"{d.start.day} {d.start:%b} to {last.day} {last:%b}"


def subject(d: Digest, s: Settings) -> str:
    if d.quiet:
        return f"Your agents last week: a quiet week ({_range(d)})"
    parts = []
    if d.emails:
        parts.append(_n(d.emails, "email handled", "emails handled"))
    if d.leads:
        parts.append(_n(d.leads, "new lead", "new leads"))
    if d.waiting:
        parts.append(f"{len(d.waiting)} waiting on you")
    return f"Your agents last week: {', '.join(parts)}"


def support_lines(d: Digest) -> list[str]:
    if not d.emails:
        return ["No customer emails came in."]
    lines = [f"{_n(d.emails, 'email handled', 'emails handled')}, {d.automatic} with no one stepping in"]
    if d.refunds_approved:
        lines.append(f"{_n(d.refunds_approved, 'refund', 'refunds')} approved by you ({_money(d.refunds_total)})")
    if d.escalated:
        lines.append(f"{d.escalated} sent to your team")
    if d.avg_seconds is not None:
        lines.append(f"{d.avg_seconds:.0f} s average time per email")
    return lines


def leads_lines(d: Digest) -> list[str]:
    if not d.leads and not d.followups:
        return ["No new leads came in."]
    lines = []
    if d.leads == 1 and d.replied == 1:
        lines.append(f"1 new lead, replied to in {short_time(d.typical_first_reply)}")
    elif d.leads:
        replied = "every one replied to" if d.replied == d.leads else f"{d.replied} replied to"
        # "typically" only with more than one reply: one reply is not a typical time
        first = (f", typically within {short_time(d.typical_first_reply)}"
                 if d.typical_first_reply is not None and d.replied > 1 else "")
        lines.append(f"{_n(d.leads, 'new lead', 'new leads')}, {replied}{first}")
    if d.hot:
        lines.append(f"{_n(d.hot, 'hot lead', 'hot leads')} sent to your team in Slack")
    if d.booked:
        lines.append(f"{_n(d.booked, 'call', 'calls')} booked")
    if d.followups:
        lines.append(f"{_n(d.followups, 'follow-up', 'follow-ups')} sent to quiet leads")
    return lines


def render_text(d: Digest, s: Settings) -> str:
    out = [f"{s.store_name} · weekly digest", f"Your agents, {_range(d)}", ""]
    out += ["AGENT 1 · SUPPORT INBOX"] + [f"- {line}" for line in support_lines(d)] + [""]
    out += ["AGENT 2 · LEAD FOLLOW-UP"] + [f"- {line}" for line in leads_lines(d)] + [""]
    if d.waiting:
        out.append(f"WAITING ON YOU · {len(d.waiting)}")
        out += [f"- {w['what']} ({w['agent']['name']})" for w in d.waiting]
    else:
        out.append("Nothing is waiting on you.")
    if s.dashboard_url:
        out += ["", f"Open your dashboard: {s.dashboard_url}"]
    out += ["", "Need a new agent, a change or a fix? Use the box on your dashboard.",
            "", "Sent every Monday morning from your agents' own records."]
    return "\n".join(out)


_FONT = "font-family:Inter,-apple-system,Segoe UI,Helvetica,Arial,sans-serif"  # no quotes: attributes use them


def _section(title: str, lines: list[str]) -> str:
    items = "".join(f"<li style='margin:0 0 6px'>{escape(line)}</li>" for line in lines)
    return (f"<p style='margin:28px 0 8px;font-size:12px;letter-spacing:.08em;text-transform:uppercase;"
            f"color:#474747'>{escape(title)}</p>"
            f"<ul style='margin:0;padding-left:18px;font-size:16px;line-height:1.5;color:#0A0A0A'>{items}</ul>")


def _big(value: str, label: str) -> str:
    return (f"<td style='padding:0 24px 0 0;vertical-align:top'>"
            f"<div style='font-size:34px;font-weight:600;letter-spacing:-.02em;color:#0A0A0A'>{escape(value)}</div>"
            f"<div style='font-size:13px;color:#474747'>{escape(label)}</div></td>")


def render_html(d: Digest, s: Settings) -> str:
    bigs = "".join([
        _big(str(d.emails), "email handled" if d.emails == 1 else "emails handled"),
        _big(str(d.leads), "new lead" if d.leads == 1 else "new leads"),
        _big(str(len(d.waiting)), "waiting on you"),
    ])
    if d.waiting:
        rows = "".join(
            f"<li style='margin:0 0 6px'>{escape(w['what'])} <span style='color:#474747'>· "
            f"{escape(w['agent']['name'])}</span></li>" for w in d.waiting)
        waiting = (f"<div style='margin:28px 0 0;padding:16px 18px;border:1px solid #FCD34D;background:#FEF3C7;"
                   f"border-radius:12px'><p style='margin:0 0 8px;font-weight:600;color:#B45309'>"
                   f"Waiting on you · {len(d.waiting)}</p><ul style='margin:0;padding-left:18px;font-size:15px;"
                   f"color:#0A0A0A'>{rows}</ul></div>")
    else:
        waiting = ("<p style='margin:28px 0 0;padding:14px 18px;border:1px dashed #D4D4D4;border-radius:12px;"
                   "color:#474747'>Nothing is waiting on you.</p>")
    button = (f"<p style='margin:28px 0 0'><a href='{escape(s.dashboard_url)}' style='display:inline-block;"
              f"background:#0A0A0A;color:#FFFFFF;text-decoration:none;padding:12px 20px;border-radius:999px;"
              f"font-weight:500'>Open your dashboard</a></p>") if s.dashboard_url else ""
    return (
        f"<!doctype html><html><body style='margin:0;background:#F5F5F5;{_FONT}'>"
        f"<div style='max-width:560px;margin:0 auto;padding:32px 16px'>"
        f"<div style='background:#FFFFFF;border:1px solid #E5E5E5;border-radius:16px;padding:32px'>"
        f"<p style='margin:0;font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:#474747'>"
        f"{escape(s.store_name)} · weekly digest</p>"
        f"<h1 style='margin:10px 0 24px;font-size:28px;line-height:1.2;letter-spacing:-.02em;color:#0A0A0A'>"
        f"Your agents, {escape(_range(d))}</h1>"
        f"<table role='presentation' cellpadding='0' cellspacing='0'><tr>{bigs}</tr></table>"
        f"{_section('Agent 1 · Support inbox', support_lines(d))}"
        f"{_section('Agent 2 · Lead follow-up', leads_lines(d))}"
        f"{waiting}{button}"
        f"<p style='margin:28px 0 0;font-size:14px;color:#474747'>Need a new agent, a change or a fix? "
        f"Use the box on your dashboard.</p></div>"
        f"<p style='margin:16px 0 0;text-align:center;font-size:12px;color:#6B6B6B'>Sent every Monday morning "
        f"from your agents' own records.</p></div></body></html>"
    )


# --- Send --------------------------------------------------------------------------------
def build(db: Session, s: Settings, monday: date) -> tuple[str, str, str]:
    start, end = week_for(monday, s)
    d = collect(db, start, end)
    return subject(d, s), render_text(d, s), render_html(d, s)


def send_with(s: Settings):
    """How the digest is sent. Replaced in tests."""
    from app.integrations.google import GmailInbox

    gmail = GmailInbox(s)
    return lambda to, subj, text, html: gmail.send_new(to, subj, text, html=html)


def send_digest(db: Session, job: Job, s: Settings) -> None:
    if not s.digest_to:
        return  # turned off after it was queued
    # The week comes from the Monday in the key, so a retry or a late send reports the same week.
    monday = date.fromisoformat(job.key.split(":", 1)[1])
    subj, text, html = build(db, s, monday)
    send_with(s)(s.digest_to, subj, text, html)
    logger.info("weekly digest sent for %s", job.key)


EXTRA_HANDLERS[KIND] = send_digest
