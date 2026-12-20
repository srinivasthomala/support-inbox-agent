"""The client home at /dashboard: both agents on one page, read from their own records.

In order, as in the approved layout:
1. Which agents are running (from the poller and scheduler heartbeats).
2. Waiting on you: refunds (Agent 1) and offers (Agent 2) waiting for a person.
3. One tab per agent with this month's numbers and recent items.
4. "Request a new agent": the only thing on the dashboard that writes. The
   request is saved first, then sent to the operator in Slack and by email. If
   sending fails, the scheduler retries it, so a request is never lost.
"""
from __future__ import annotations

import logging

from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import parse_qs, urlparse

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import DateTime, Integer, String, Text, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from app.config import Settings, get_settings
from app.dashboard import ACTIONS, AUTOMATIC, _aware, _duration, _money, _page, _when, require_login
from app.db import Base, ProcessedEmail, RefundApproval, get_db, session, utcnow
from app.integrations.slack import slack_escape
from app.leads.dashboard import STATUS, booked_lead_ids, offer_words, short_time, status_key
from app.leads.models import Job, Lead, LeadEvent, QuoteApproval
from app.leads.scheduler import EXTRA_HANDLERS, run_one

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/dashboard", include_in_schema=False)

MAX_REQUESTS_PER_HOUR = 5
STALE_HEARTBEAT = timedelta(minutes=5)


class AgentRequest(Base):
    __tablename__ = "agent_requests"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    description: Mapped[str] = mapped_column(Text)
    contact: Mapped[str] = mapped_column(String(255), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    channels: Mapped[str] = mapped_column(String(64), default="")  # e.g. "slack,email"


class AgentHeartbeat(Base):
    """Last time each worker (inbox poller, scheduler) finished a round."""

    __tablename__ = "agent_heartbeats"
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


def heartbeat(db: Session, name: str, ok: bool, error: str | None = None) -> None:
    hb = db.get(AgentHeartbeat, name) or AgentHeartbeat(name=name)
    if ok:
        hb.last_ok_at = utcnow()
    else:
        hb.last_error, hb.last_error_at = (error or "")[:300], utcnow()
    db.merge(hb)
    db.commit()


# --- Agent status -----------------------------------------------------------------------
AGENTS = [
    {"key": "support", "n": 1, "name": "Support inbox", "does": "Answers customer emails",
     "workers": ("inbox",), "href": "/dashboard/support"},
    {"key": "leads", "n": 2, "name": "Lead follow-up", "does": "Follows up every new lead",
     "workers": ("inbox", "scheduler"), "href": "/dashboard/leads"},
]


def agent_status(db: Session, workers: tuple[str, ...]) -> tuple[str, str]:
    """(state, words): running | attention | off."""
    now = utcnow()
    oldest_ok = None
    for name in workers:
        hb = db.get(AgentHeartbeat, name)
        if hb is None or hb.last_ok_at is None:
            return "off", "not running"
        ok_at = _aware(hb.last_ok_at)
        if hb.last_error_at and _aware(hb.last_error_at) > ok_at:
            return "attention", "needs attention"
        if now - ok_at > STALE_HEARTBEAT:
            return "attention", f"last checked {_ago(now - ok_at)} ago"
        oldest_ok = ok_at if oldest_ok is None else min(oldest_ok, ok_at)
    return "running", f"running · checked {_ago(now - oldest_ok)} ago"


def _ago(delta: timedelta) -> str:
    secs = int(delta.total_seconds())
    if secs < 90:
        return f"{max(secs, 1)} s"
    if secs < 5400:
        return f"{secs // 60} min"
    if secs < 172800:
        return f"{secs // 3600} h"
    return f"{secs // 86400} days"


# --- Data for the page ------------------------------------------------------------------
def waiting_items(db: Session) -> list[dict]:
    items = []
    for a in db.scalars(select(RefundApproval).where(RefundApproval.status == "pending")
                        .order_by(RefundApproval.created_at)):
        items.append({"what": f"{_money(a.amount)} refund on {a.order_id}", "agent": AGENTS[0],
                      "href": f"/dashboard/activity/{a.email_id}", "at": a.created_at})
    for q in db.scalars(select(QuoteApproval).where(QuoteApproval.status == "pending")
                        .order_by(QuoteApproval.created_at)):
        lead = db.get(Lead, q.lead_id)
        who = lead.business_name or lead.contact_name or "a lead"
        items.append({"what": f"{offer_words(q)} for {who}", "agent": AGENTS[1],
                      "href": f"/dashboard/leads/{q.lead_id}", "at": q.created_at})
    return sorted(items, key=lambda i: _aware(i["at"]) or utcnow())


LAUNCH = datetime(2020, 1, 1, tzinfo=timezone.utc)  # before any record: totals since launch


def support_totals(db: Session) -> dict:
    since = LAUNCH
    emails = list(db.scalars(select(ProcessedEmail).where(ProcessedEmail.created_at >= since)
                             .order_by(ProcessedEmail.created_at.desc(), ProcessedEmail.id.desc())))
    refunds = db.scalar(select(func.count()).select_from(RefundApproval).where(
        RefundApproval.status == "approved", RefundApproval.decided_at >= since)) or 0
    recent = [e for e in emails if e.outcome != "skipped"][:5]
    return {
        "numbers": [(str(len(emails)), "email handled" if len(emails) == 1 else "emails handled"),
                    (str(sum(1 for e in emails if e.outcome in AUTOMATIC)), "with no one stepping in"),
                    (str(refunds), "refund approved by you" if refunds == 1 else "refunds approved by you")],
        "recent": [(e.subject or "(no subject)", ACTIONS.get(e.outcome, (e.outcome,))[0], _duration(e),
                    f"/dashboard/activity/{e.id}") for e in recent],
    }


def leads_totals(db: Session) -> dict:
    since = LAUNCH
    leads = [lead for lead in db.scalars(select(Lead).where(Lead.created_at >= since)
                                         .order_by(Lead.created_at.desc(), Lead.id.desc()))
             if lead.closed_reason != "not_a_lead"]
    booked = booked_lead_ids(db, since)
    firsts = sorted(lead.first_reply_seconds for lead in leads if lead.first_reply_seconds is not None)
    median = firsts[len(firsts) // 2] if firsts else None
    recent = []
    for lead in leads[:5]:
        did = STATUS.get(status_key(lead), (lead.status,))[0]
        if lead.status == "waiting_on_lead" and lead.followups_sent:
            did = f"Follow-up {lead.followups_sent} sent"
        recent.append((lead.title, did, short_time(lead.first_reply_seconds) if lead.first_reply_seconds else "",
                       f"/dashboard/leads/{lead.id}"))
    return {
        "numbers": [(str(len(leads)), "new lead" if len(leads) == 1 else "new leads"),
                    (str(len(booked)), "call booked" if len(booked) == 1 else "calls booked"),
                    (short_time(median), "first reply" if len(firsts) == 1 else "typical first reply")],
        "recent": recent,
    }


HOME_CSS = """
.agents{list-style:none;padding:0;margin:18px 0 0;display:grid;gap:12px}
.agents li{border:1px solid var(--line);border-radius:14px;background:#fff;padding:18px 22px;box-shadow:0 1px 2px rgba(0,0,0,.04)}
.agents .head{display:flex;align-items:center;gap:14px}
.agents .n{display:inline-grid;place-items:center;width:30px;height:30px;border-radius:50%;background:var(--black);color:#fff;
  font:600 12px Inter,system-ui,sans-serif;flex:none}
.agents .name{flex:1;min-width:0}.agents a{text-decoration:none}
.agents .per{margin:16px 0 8px;padding-top:14px;border-top:1px solid var(--line-2)}
.agents .nums{display:grid;grid-template-columns:repeat(3,1fr) auto;gap:18px;align-items:end}
.agents .v{font-weight:600;font-size:40px;line-height:1.05;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.agents .open{white-space:nowrap;font-weight:500}
.state{display:flex;align-items:center;gap:8px;font-size:13px;color:var(--muted);white-space:nowrap}
.state i{width:8px;height:8px;border-radius:50%;background:var(--ok);display:inline-block}
.state.attention i{background:var(--amber-solid)}.state.off i{background:#C4C4C4}
.label{margin:38px 0 10px}
.label.red{color:var(--amber)}
.waiting{list-style:none;margin:0;padding:0}
.waiting li{display:flex;justify-content:space-between;align-items:center;gap:14px;padding:12px 0;border-top:1px solid var(--amber-line)}
.waiting li:first-child{border-top:0;padding-top:2px}
.waiting .pill{background:#fff;font-size:13px;padding:5px 14px;border-color:var(--amber-line)}
.ask{border:1px solid var(--line);border-radius:14px;margin-top:38px;background:#fff}
.ask summary{display:flex;justify-content:space-between;align-items:center;gap:16px;padding:14px 20px;cursor:pointer;list-style:none}
.ask summary::-webkit-details-marker{display:none}
.ask summary .pill{font-size:13px;padding:5px 14px}
.ask[open] summary .pill{display:none}
.ask form{padding:0 20px 18px}
.kinds{display:flex;flex-wrap:wrap;gap:8px;margin:4px 0 10px}
.kinds label{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:999px;padding:6px 14px;
  font-size:14px;cursor:pointer}
.kinds input{accent-color:var(--black);margin:0}
.kinds label:has(input:checked){border-color:var(--black);background:var(--gray-soft)}
.ask textarea,.ask input[type=text]{width:100%;font:15px Inter,system-ui,sans-serif;padding:10px 12px;border:1px solid var(--line);
  border-radius:10px;background:var(--paper);margin:0 0 10px}
.ask textarea{min-height:72px;resize:vertical}
.ask .send{display:flex;gap:10px;align-items:center;flex-wrap:wrap}.ask .send input{flex:1;min-width:200px;margin:0}
.ok{background:var(--gray-soft);border:1px solid var(--line);border-radius:10px;padding:12px 16px;margin:0 0 12px}
@media (max-width:900px){.agents .nums{grid-template-columns:1fr 1fr}}
"""


@router.get("")
def home(request: Request, agent: str = "support", sent: str = "", error: str = "",
         _=Depends(require_login), db: Session = Depends(get_db)):
    agent = agent if agent in ("support", "leads") else "support"
    states = [(a, *agent_status(db, a["workers"])) for a in AGENTS]
    running = sum(1 for _a, state, _w in states if state == "running")
    if running == len(AGENTS):
        headline = f"<em>{running}</em> agents are running."
    elif running:
        headline = f"<em>{running}</em> of {len(AGENTS)} agents {'is' if running == 1 else 'are'} running."
    else:
        headline = f"<em>{len(AGENTS)}</em> agents, none running right now."
    months = {"support": support_totals(db), "leads": leads_totals(db)}
    rows = "".join(
        f"<li><div class='head'><span class='n'>{a['n']}</span><a class='name' href='{a['href']}'><b>{escape(a['name'])}</b> "
        f"<span class='muted'>· {escape(a['does'])}</span></a>"
        f"<span class='state {state}'><i aria-hidden='true'></i>{escape(words)}</span></div>"
        f"<p class='mono muted per'>Since launch</p><div class='nums'>"
        + "".join(f"<div><div class='v'>{escape(v)}</div><div class='muted'>{escape(label)}</div></div>"
                  for v, label in months[a['key']]['numbers'])
        + f"<a class='link open' href='{a['href']}'>Open Agent {a['n']}</a></div></li>"
        for a, state, words in states)
    waiting = waiting_items(db)
    if waiting:
        items = "".join(
            f"<li><span><b>{escape(w['what'])}</b><br><span class='mono muted' style='text-transform:none;letter-spacing:0'>"
            f"Agent {w['agent']['n']} · {escape(w['agent']['name'])}</span></span>"
            f"<a class='pill' href='{w['href']}'>Review</a></li>" for w in waiting)
        waiting_html = (f"<p class='mono label red'>Waiting on you · {len(waiting)}</p>"
                        f"<div class='card alert'><ul class='waiting'>{items}</ul></div>")
    else:
        waiting_html = ("<p class='mono label muted'>Waiting on you · 0</p>"
                        "<div class='card quiet'><p class='muted' style='margin:0'>Nothing is waiting for you.</p></div>")

    kinds = "".join(
        f"<label><input type='radio' name='kind' value='{k}'{' checked' if k == 'new' else ''}> {escape(label)}</label>"
        for k, (label, _subject) in REQUEST_KINDS.items())
    notice = ""
    if sent:
        notice = "<p class='ok'>Request sent. You'll hear back about it soon.</p>"
    elif error:
        notice = f"<p class='err'>{escape(error)}</p>"
    body = f"""
<style>{HOME_CSS}</style>
<p class='mono muted'>Your agents</p>
<h1>{headline}</h1>
<ul class='agents'>{rows}</ul>
{waiting_html}
<details class='ask' id='request'{' open' if (sent or error) else ''}>
  <summary><span><b>Need something?</b> <span class='muted'>A new agent, a change, or a fix.</span></span>
    <span class='pill primary'>+ New request</span></summary>
  <form method='post' action='/dashboard/request-agent'>
  {notice}
  <div class='kinds' role='radiogroup' aria-label='What do you need?'>{kinds}</div>
  <textarea name='description' required minlength='10' maxlength='2000' aria-label='What do you need?'
    placeholder='For example: chase unpaid wholesale invoices after 14 days, or reply to Spanish emails too.'></textarea>
  <div class='send'><input type='text' name='contact' maxlength='200' placeholder='Your email or phone (optional)' aria-label='Your email or phone'>
  <button class='pill primary' type='submit'>Send request</button></div>
  </form>
</details>
"""
    return HTMLResponse(_page("Home", "home", body))


# --- Request a new agent ----------------------------------------------------------------
def _same_origin(request: Request) -> bool:
    """Extra CSRF guard on top of the SameSite=Lax session cookie."""
    origin = request.headers.get("origin") or request.headers.get("referer")
    if not origin:
        return True
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return urlparse(origin).netloc == host


REQUEST_KINDS = {
    "new": ("A new agent", "New agent request"),
    "change": ("A change to an agent", "Change request"),
    "fix": ("Something isn't right", "Fix request"),
}


@router.post("/request-agent")
async def request_agent(request: Request, background: BackgroundTasks, _=Depends(require_login),
                        db: Session = Depends(get_db)):
    if not _same_origin(request):
        raise HTTPException(status_code=403)
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    description = (form.get("description") or [""])[0].strip()
    contact = (form.get("contact") or [""])[0].strip()[:200]
    kind = (form.get("kind") or ["new"])[0]
    kind = kind if kind in REQUEST_KINDS else "new"
    if not 10 <= len(description) <= 2000:
        return RedirectResponse("/dashboard?error=Please+describe+it+in+10+to+2000+characters.#request",
                                status_code=303)
    hour_ago = utcnow() - timedelta(hours=1)
    recent = db.scalar(select(func.count()).select_from(AgentRequest).where(AgentRequest.created_at >= hour_ago)) or 0
    if recent >= MAX_REQUESTS_PER_HOUR:
        return RedirectResponse("/dashboard?error=Too+many+requests+this+hour.+Please+try+again+later.#request",
                                status_code=303)
    req = AgentRequest(description=f"{REQUEST_KINDS[kind][0]}: {description}", contact=contact, created_at=utcnow())
    db.add(req)
    db.commit()
    job = Job(key=f"notify_request:{req.id}", kind="notify_request", ref_id=req.id, due_at=utcnow(),
              status="pending", created_at=utcnow())
    db.add(job)
    db.commit()
    background.add_task(_deliver_now, job.id)
    return RedirectResponse("/dashboard?sent=1#request", status_code=303)


def _deliver_now(job_id: int) -> None:
    db = session()
    try:
        run_one(db, job_id, None, None, get_settings())
    except Exception:
        logger.exception("could not deliver agent request job %s", job_id)
    finally:
        db.close()


def request_channels(s: Settings) -> list[tuple[str, callable]]:
    """Where a request goes. Replaced in tests."""
    channels = []
    if s.slack_bot_token and (s.slack_requests_channel_id or s.slack_channel_id):
        from app.integrations.slack import SlackNotifier

        slack = SlackNotifier(s, channel=s.slack_requests_channel_id or s.slack_channel_id)
        channels.append(("slack", lambda subject, text: slack.post_escalation(f"*{subject}*\n{text}")))
    if s.owner_notify_email and s.google_refresh_token:
        from app.integrations.google import GmailInbox

        gmail = GmailInbox(s)
        channels.append(("email", lambda subject, text: gmail.send_new(s.owner_notify_email, subject, text)))
    return channels


def notify_request(db: Session, job: Job, s: Settings) -> None:
    req = db.get(AgentRequest, job.ref_id)
    if req is None or req.notified_at:
        return
    channels = request_channels(s)
    if not channels:
        raise RuntimeError("no channel configured (set SLACK_BOT_TOKEN or OWNER_NOTIFY_EMAIL)")
    label = req.description.split(":", 1)[0]
    subject = next((subj for lab, subj in REQUEST_KINDS.values() if lab == label), "New agent request")
    subject = f"{subject} from {s.store_name}"
    text = (f"{slack_escape(req.description)}\n\nReach them at: {slack_escape(req.contact) or 'not given'}\n"
            f"Sent from the client dashboard at {req.created_at:%Y-%m-%d %H:%M} UTC.")
    sent, errors = [], []
    for name, send in channels:
        try:
            send(subject, text)
            sent.append(name)
        except Exception as e:  # one channel down is fine if another works
            logger.exception("agent request via %s failed", name)
            errors.append(f"{name}: {type(e).__name__}")
    if not sent:
        raise RuntimeError("; ".join(errors))
    req.notified_at, req.channels = utcnow(), ",".join(sent)
    db.commit()


EXTRA_HANDLERS["notify_request"] = notify_request

