"""Agent 1's dashboard (support inbox), plus the login and layout shared by
every page under /dashboard (the client home and Agent 2's pages too).

Agent 1's pages, all behind one admin password (DASHBOARD_PASSWORD):

- Overview (/dashboard/support): emails handled, the share handled with no person involved, refunds
  waiting for approval, escalations and the average time to handle.
- Activity: every email with the action the agent chose; each one opens the
  steps it took (model and tool calls) written in plain words.
- Approvals: refund requests, pending, approved and rejected, and who decided.

Nothing here writes to the database. With no password set, the dashboard is off
(404), so it is never public by accident. Every value from an email (subject,
summaries, tool inputs) is escaped before it is shown: it is untrusted input.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import ProcessedEmail, RefundApproval, get_db, utcnow

router = APIRouter(prefix="/dashboard", include_in_schema=False)

COOKIE = "brewline_dashboard"
SESSION_SECONDS = 12 * 3600
MAX_FAILURES = 8  # wrong passwords per IP per window
FAILURE_WINDOW = 15 * 60
_failures: dict[str, list[float]] = defaultdict(list)


# --- Access -------------------------------------------------------------------
def _password() -> str:
    return get_settings().dashboard_password


def _sign(password: str, expires: int) -> str:
    key = hashlib.sha256(b"brewline-dashboard-session\0" + password.encode()).digest()
    return hmac.new(key, str(expires).encode(), hashlib.sha256).hexdigest()


def make_session(password: str, now: float | None = None) -> str:
    expires = int(now if now is not None else time.time()) + SESSION_SECONDS
    return f"{expires}.{_sign(password, expires)}"


def session_ok(token: str | None, password: str, now: float | None = None) -> bool:
    """A token is valid if it was signed with the current password and has not expired.
    Changing the password signs everyone out."""
    if not token or not password or "." not in token:
        return False
    expires, sig = token.split(".", 1)
    if not expires.isdigit() or int(expires) < (now if now is not None else time.time()):
        return False
    return hmac.compare_digest(sig, _sign(password, int(expires)))


class _LoginRequired(Exception):
    pass


def require_login(request: Request) -> None:
    password = _password()
    if not password:
        raise HTTPException(status_code=404)
    if not session_ok(request.cookies.get(COOKIE), password):
        raise _LoginRequired()


def login_redirect(_request: Request, _exc: _LoginRequired) -> Response:
    return RedirectResponse("/dashboard/login", status_code=303)


def _client_ip(request: Request) -> str:
    # Fly puts the real client address here; fall back to the socket peer locally.
    return request.headers.get("fly-client-ip") or (request.client.host if request.client else "?")


@router.get("/login")
def login_page(request: Request, error: str = ""):
    if not _password():
        raise HTTPException(status_code=404)
    if session_ok(request.cookies.get(COOKIE), _password()):
        return RedirectResponse("/dashboard", status_code=303)
    return HTMLResponse(_login_html(error))


@router.post("/login")
async def login(request: Request):
    password = _password()
    if not password:
        raise HTTPException(status_code=404)
    ip, now = _client_ip(request), time.time()
    recent = [t for t in _failures[ip] if now - t < FAILURE_WINDOW]
    _failures[ip] = recent
    if len(recent) >= MAX_FAILURES:
        return HTMLResponse(_login_html("Too many tries. Wait 15 minutes and try again."), status_code=429)
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    given = (form.get("password") or [""])[0]
    if not hmac.compare_digest(given.encode(), password.encode()):
        _failures[ip].append(now)
        return HTMLResponse(_login_html("That password is not right."), status_code=401)
    _failures.pop(ip, None)
    response = RedirectResponse("/dashboard", status_code=303)
    secure = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie(COOKIE, make_session(password), max_age=SESSION_SECONDS, httponly=True,
                        secure=secure, samesite="lax", path="/dashboard")
    return response


@router.post("/logout")
def logout():
    response = RedirectResponse("/dashboard/login", status_code=303)
    response.delete_cookie(COOKIE, path="/dashboard")
    return response


# --- Data -----------------------------------------------------------------------
PERIODS = {"7d": (7, "This week", "this week"), "30d": (30, "Last 30 days", "in the last 30 days"),
           "all": (None, "Since launch", "since launch")}

ACTIONS = {  # outcome: (label, css class)
    "replied": ("Replied", "a-replied"),
    "approval_requested": ("Asked for approval", "a-approval"),
    "escalated": ("Escalated to a person", "a-escalated"),
    "skipped": ("Ignored", "a-ignored"),
    "failed": ("Failed", "a-escalated"),
    "processing": ("In progress", "a-ignored"),
}
AUTOMATIC = ("replied", "skipped")  # finished with no person involved

CATEGORIES = {
    "order_status": "Order status", "shipping": "Shipping", "refund_request": "Refund",
    "product_question": "Product question", "subscription": "Subscription", "complaint": "Complaint",
    "other": "Other", "spam_or_automated": "Spam or automated",
}

POLICY_TOPICS = {
    "shipping": "shipping", "returns_refunds": "returns and refunds", "products": "products",
    "subscriptions": "subscriptions", "contact": "contacting support",
}


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _since(period: str) -> datetime | None:
    days = PERIODS.get(period, PERIODS["7d"])[0]
    return utcnow() - timedelta(days=days) if days else None


def _emails(db: Session, period: str = "all", action: str | None = None) -> list[ProcessedEmail]:
    q = select(ProcessedEmail).order_by(ProcessedEmail.created_at.desc(), ProcessedEmail.id.desc())
    since = _since(period)
    if since is not None:
        q = q.where(ProcessedEmail.created_at >= since)
    if action == "customers":  # everything the agent actually read: hides filtered-out automated mail
        q = q.where(ProcessedEmail.outcome != "skipped")
    elif action:
        q = q.where(ProcessedEmail.outcome == action)
    return list(db.scalars(q))


@dataclass
class Summary:
    total: int
    automatic: int
    escalated: int
    pending_approvals: int
    approvals_in_period: int
    avg_seconds: float | None
    by_action: dict[str, int]

    @property
    def automatic_share(self) -> float | None:
        return self.automatic / self.total if self.total else None


def summarize(db: Session, period: str = "7d") -> Summary:
    emails = _emails(db, period)
    by_action: dict[str, int] = defaultdict(int)
    for e in emails:
        by_action[e.outcome] += 1
    # Time to handle counts the emails the agent actually read; ignored mail is
    # filtered out before the model is called and would pull the average to zero.
    timed = [e.latency_ms for e in emails if e.steps > 0 and e.latency_ms > 0]
    pending_count = db.scalar(
        select(func.count()).select_from(RefundApproval).where(RefundApproval.status == "pending")) or 0
    return Summary(
        total=len(emails),
        automatic=sum(by_action[a] for a in AUTOMATIC),
        escalated=by_action["escalated"] + by_action["failed"],
        pending_approvals=pending_count,
        approvals_in_period=by_action["approval_requested"],
        avg_seconds=(sum(timed) / len(timed) / 1000) if timed else None,
        by_action=dict(by_action),
    )


def plain_steps(trace: list[dict]) -> list[dict]:
    """Turn the stored trace into steps a store owner can read.
    Returns dicts with: text, detail (optional long text), ok, ms, kind."""
    steps = []
    for t in trace:
        if t.get("type") == "model":
            if "error" in t:
                text = "Could not reach the AI model, so the email went to a person"
                steps.append({"kind": "model", "text": text, "ok": False, "ms": None})
                continue
            stop = t.get("stop_reason")
            text = {"tool_use": "Read the conversation and decided what to do next",
                    "end_turn": "Checked the result and finished",
                    "max_tokens": "Ran out of room before finishing",
                    "refusal": "The model declined to continue"}.get(stop, "Thought about the email")
            tokens = (t.get("input_tokens") or 0) + (t.get("output_tokens") or 0)
            steps.append({"kind": "model", "text": text, "ok": stop in ("tool_use", "end_turn"),
                          "ms": t.get("ms"), "note": f"{tokens:,} tokens" if tokens else None})
            continue
        name, inp = t.get("name"), t.get("input") or {}
        detail = None
        if name == "lookup_orders":
            text = f"Looked up order {inp['order_id']}" if inp.get("order_id") else "Looked up the customer's recent orders"
        elif name == "get_policy":
            text = f"Read the store policy on {POLICY_TOPICS.get(inp.get('topic'), inp.get('topic', 'a topic'))}"
        elif name == "send_reply":
            text, detail = "Replied to the customer in the same thread", inp.get("body")
        elif name == "request_refund_approval":
            amount = inp.get("amount")
            amount_text = f"${amount:.2f}" if isinstance(amount, (int, float)) else "a"
            text = (f"Asked a person to approve a {amount_text} refund on {inp.get('order_id', 'the order')}: "
                    "posted the buttons to Slack and told the customer it is being reviewed")
            detail = inp.get("holding_reply")  # older records only: the words are fixed now
        elif name == "escalate_to_human":
            text, detail = "Handed the email to a person in Slack", inp.get("summary")
            if inp.get("reason"):
                text += f": {inp['reason']}"
        elif name == "mark_no_action":
            text = f"Decided no reply was needed: {inp.get('reason', '')}".rstrip(": ")
        else:
            text = f"Used the {name} tool"
        if not t.get("ok", True):
            text = f"Tried this, and the safety checks stopped it: {text[0].lower()}{text[1:]}"
            detail = t.get("error")
        steps.append({"kind": "tool", "text": text, "detail": detail, "ok": t.get("ok", True), "ms": t.get("ms")})
    return steps


def _after(start: datetime | None, end: datetime | None) -> str:
    start, end = _aware(start), _aware(end)
    if not start or not end:
        return ""
    mins = max(0, int((end - start).total_seconds() // 60))
    if mins < 1:
        return "under a minute after the agent asked"
    if mins < 120:
        return f"{mins} min after the agent asked"
    return f"{mins // 60} h after the agent asked"


def person_step(a: RefundApproval) -> dict:
    """The human decision on a refund, shown as its own step so it is never
    mistaken for something the agent did."""
    if a.status == "approved":
        text = "A person clicked Approve in Slack. The refund was applied and the customer was emailed."
    elif a.status == "rejected":
        text = "A person clicked Reject in Slack. No refund, no email to the customer."
    elif a.status == "pending":
        text = "Waiting for a person to click Approve or Reject in Slack. Nothing is refunded until then."
    elif a.status in ("asked", "answered"):
        text = "A person clicked Ask for proof in Slack. The customer was asked for a photo. Nothing was refunded."
    else:
        text = "No one decided before the demo was reset, so nothing was refunded."
    return {"kind": "person", "text": text, "ok": True, "ms": None,
            "note": _after(a.created_at, a.decided_at) if a.decided_at else None}


def approvals_by_status(db: Session) -> dict[str, list[tuple[RefundApproval, ProcessedEmail | None]]]:
    rows = db.execute(
        select(RefundApproval, ProcessedEmail)
        .join(ProcessedEmail, ProcessedEmail.id == RefundApproval.email_id, isouter=True)
        .order_by(RefundApproval.created_at.desc(), RefundApproval.id.desc())
    ).all()
    groups: dict[str, list] = {"pending": [], "approved": [], "rejected": [], "expired": []}
    for approval, email in rows:
        groups.setdefault(approval.status, []).append((approval, email))
    return groups


# --- Formatting -------------------------------------------------------------------
def _when(dt: datetime | None, with_year: bool = False) -> str:
    dt = _aware(dt)
    if dt is None:
        return ""
    return dt.strftime("%b %d, %Y %H:%M" if with_year else "%b %d, %H:%M").replace(" 0", " ")


def _duration(e: ProcessedEmail) -> str:
    if e.steps == 0:
        return "instant"
    return _secs(e.latency_ms / 1000)


def _secs(s: float | None) -> str:
    if s is None:
        return "n/a"
    return f"{s:.1f} s" if s < 60 else f"{int(s // 60)} min {int(s % 60)} s"


def _ms(ms: int) -> str:
    return f"{ms} ms" if ms < 1000 else _secs(ms / 1000)


def _badge(outcome: str) -> str:
    label, cls = ACTIONS.get(outcome, (outcome, "a-ignored"))
    return f"<span class='badge {cls}'>{escape(label)}</span>"


def _money(x: float) -> str:
    return f"${x:,.2f}"


# --- Pages ------------------------------------------------------------------------
@router.get("/support")
def overview(request: Request, range: str = "7d", _=Depends(require_login), db: Session = Depends(get_db)):
    period = range if range in PERIODS else "7d"
    s = summarize(db, period)
    _, label, phrase = PERIODS[period]
    share = f"{s.automatic_share:.0%}" if s.automatic_share is not None else "n/a"

    picker = "".join(
        f"<a class='pill small{' on' if key == period else ''}' href='/dashboard/support?range={key}'>{escape(name)}</a>"
        for key, (_, name, _) in PERIODS.items()
    )
    order = ["replied", "skipped", "approval_requested", "escalated", "failed"]
    segments, legend = "", ""
    for key in order:
        n = s.by_action.get(key, 0)
        if not n:
            continue
        lab, cls = ACTIONS[key]
        segments += f"<span class='seg {cls}' style='flex:{n}' title='{escape(lab)}: {n}'></span>"
        legend += f"<li><span class='dot {cls}'></span>{escape(lab)} <b>{n}</b></li>"
    bar = (f"<div class='bar'>{segments}</div><ul class='legend'>{legend}</ul>" if s.total
           else "<p class='muted'>No emails came in during this period.</p>")

    if s.total:
        lead = (f"{s.automatic} of them were finished with no one stepping in. "
                f"{s.approvals_in_period} needed a one-click refund approval and {s.escalated} went to a person.")
    else:
        lead = f"No emails arrived {phrase}. Pick a longer period to see earlier ones."

    groups = approvals_by_status(db)
    if groups["pending"]:
        waiting = "".join(
            f"<li><b>{_money(a.amount)}</b> on {escape(a.order_id)} <span class='muted'>· asked {_when(a.created_at)}</span></li>"
            for a, _e in groups["pending"][:5])
        waiting = f"<ul class='plain'>{waiting}</ul><a class='pill primary' href='/dashboard/approvals'>Review approvals</a>"
    else:
        waiting = "<p class='muted'>Nothing is waiting for you.</p>"

    rows = [
        ("Emails handled", str(s.total), label.lower()),
        ("Handled automatically", share, "replied or ignored, no person needed"),
        ("Waiting for approval", str(s.pending_approvals), "refunds, right now"),
        ("Escalated to a person", str(s.escalated), label.lower()),
        ("Average time to handle", _secs(s.avg_seconds), "emails the agent read"),
    ]
    hot = {"Waiting for approval": s.pending_approvals > 0}  # red only for what needs action now
    figures = "".join(
        f"<div class='fig{' hot' if hot.get(k) else ''}'><span class='mono'>{escape(k)}</span><span class='val'>{escape(v)}</span>"
        f"<span class='muted small-text'>{escape(note)}</span></div>" for k, v, note in rows)

    body = f"""
<section class='intro'>
  <p class='mono muted'>Overview · {escape(label)}</p>
  <h1><em>{s.total}</em> {'email' if s.total == 1 else 'emails'} handled {escape(phrase)}.</h1>
  <p class='lead'>{escape(lead)}</p>
  <div class='picker'>{picker}</div>
</section>
<section class='grid-2'>
  <div class='card'>
    <h2>What the agent did</h2>
    {bar}
    <a class='link' href='/dashboard/activity'>See every email</a>
  </div>
  <div class='card {"alert" if groups["pending"] else "quiet"}'>
    <h2>Waiting on you</h2>
    {waiting}
  </div>
</section>
<section class='card figures'>{figures}</section>
"""
    return HTMLResponse(_page("Support inbox", "overview", body))


@router.get("/activity")
def activity(request: Request, action: str = "", _=Depends(require_login), db: Session = Depends(get_db)):
    action = action if action in ACTIONS or action == "customers" else ""
    emails = _emails(db, "all", action or None)
    filters = "<a class='pill small{}' href='/dashboard/activity'>All</a>".format("" if action else " on")
    for key in ("customers", "replied", "approval_requested", "escalated", "skipped"):
        label = "Customer emails" if key == "customers" else ACTIONS[key][0]
        filters += (f"<a class='pill small{' on' if key == action else ''}' "
                    f"href='/dashboard/activity?{urlencode({'action': key})}'>{escape(label)}</a>")
    if emails:
        rows = "".join(
            f"<tr class='go' onclick=\"location.href='/dashboard/activity/{e.id}'\">"
            f"<td class='mono-cell'>{_when(e.created_at)}</td>"
            f"<td><a href='/dashboard/activity/{e.id}'>{escape(e.subject or '(no subject)')}</a></td>"
            f"<td class='nowrap'>{escape(CATEGORIES.get(e.category or '', e.category or ''))}</td>"
            f"<td>{_badge(e.outcome)}</td>"
            f"<td class='mono-cell right'>{_duration(e)}</td></tr>"
            for e in emails)
        table = (f"<table><thead><tr><th>Received (UTC)</th><th>Subject</th><th>Category</th>"
                 f"<th>What the agent did</th><th class='right'>Time</th></tr></thead><tbody>{rows}</tbody></table>")
    else:
        table = "<p class='muted pad'>No emails yet.</p>"
    body = f"""
<section class='intro'>
  <p class='mono muted'>Activity · {len(emails)} {'email' if len(emails) == 1 else 'emails'}</p>
  <h1>Every email, and what the agent chose to do.</h1>
  <div class='picker'>{filters}</div>
</section>
<section class='card flush'>{table}</section>
"""
    return HTMLResponse(_page("Activity", "activity", body))


@router.get("/activity/{email_id}")
def activity_detail(email_id: int, request: Request, _=Depends(require_login), db: Session = Depends(get_db)):
    e = db.get(ProcessedEmail, email_id)
    if e is None:
        raise HTTPException(status_code=404)
    try:
        trace = json.loads(e.trace or "[]")
    except ValueError:
        trace = []
    steps = plain_steps(trace)
    approval = db.scalar(select(RefundApproval).where(RefundApproval.email_id == e.id))
    if approval:
        steps.append(person_step(approval))
    if steps:
        items = ""
        for i, st in enumerate(steps, 1):
            meta = " · ".join(x for x in (_ms(st["ms"]) if st.get("ms") is not None else None,
                                          st.get("note")) if x)
            detail = f"<blockquote>{escape(st['detail'])}</blockquote>" if st.get("detail") else ""
            tag = "<span class='who mono'>Person</span>" if st["kind"] == "person" else ""
            items += (f"<li class='step {st['kind']}{'' if st['ok'] else ' blocked'}'>"
                      f"<span class='num mono'>{i:02d}</span><div>{tag}<p>{escape(st['text'])}</p>{detail}</div>"
                      f"<span class='meta muted'>{escape(meta)}</span></li>")
        timeline = f"<ol class='steps'>{items}</ol>"
    else:
        timeline = (f"<p>{escape(e.summary or 'No steps recorded.')}</p>"
                    "<p class='muted'>This email was filtered out before the AI model was called, so it cost nothing.</p>")
    approval_html = ""
    if approval:
        if approval.status in ("approved", "rejected") and approval.decided_at:
            verb = "Approve" if approval.status == "approved" else "Reject"
            decided = (f"<b>{escape(approval.status.capitalize())} by a person.</b> "
                       f"They clicked {verb} in Slack on {_when(approval.decided_at, True)} UTC, "
                       f"{escape(_after(approval.created_at, approval.decided_at))}.")
        elif approval.status == "pending":
            decided = "<b>Waiting for a person.</b> The Approve and Reject buttons are in Slack."
        elif approval.status == "asked":
            decided = "<b>Asked for proof.</b> Waiting for the customer to reply with a photo."
        elif approval.status == "answered":
            decided = "<b>Asked for proof.</b> The customer replied, which opened a new request."
        else:
            decided = "<b>Not decided.</b> The request expired when the demo was reset."
        approval_html = (f"<div class='card tint'><h2>Refund approval</h2><p><b>{_money(approval.amount)}</b> on "
                         f"{escape(approval.order_id)}</p><p>{decided}</p>"
                         f"<p class='muted'>The agent can only ask. Only a person can approve a refund.</p>"
                         f"<p class='muted'>Agent's reason: {escape(approval.reason)}</p></div>")
    facts = [("Received", _when(e.created_at, True) + " UTC"), ("From", e.sender),
             ("Category", CATEGORIES.get(e.category or "", e.category or "")), ("Order", e.order_id or "none"),
             ("Time to handle", _duration(e)), ("Model calls", str(e.steps)),
             ("Tokens", f"{e.input_tokens + e.output_tokens:,}")]
    facts_html = "".join(f"<div><dt class='mono'>{escape(k)}</dt><dd>{escape(v)}</dd></div>" for k, v in facts)
    body = f"""
<a class='link back' href='/dashboard/activity'>Back to activity</a>
<section class='intro'>
  <p class='mono muted'>Email #{e.id}</p>
  <h1>{escape(e.subject or '(no subject)')}</h1>
  <p>{_badge(e.outcome)}</p>
</section>
<section class='grid-2 wide-left'>
  <div class='card'><h2>Step by step</h2>{timeline}</div>
  <div class='stack'><div class='card'><dl class='facts'>{facts_html}</dl></div>{approval_html}</div>
</section>
"""
    return HTMLResponse(_page(e.subject or "Email", "activity", body))


@router.get("/approvals")
def approvals(request: Request, _=Depends(require_login), db: Session = Depends(get_db)):
    groups = approvals_by_status(db)
    refunded = sum(a.amount for a, _e in groups["approved"])
    headline = (f"{_money(refunded)} refunded, every one approved by a person." if groups["approved"]
                else "No refunds issued yet.")
    sections = ""
    titles = {"pending": "Waiting for a decision", "asked": "Asked for proof", "approved": "Approved", "rejected": "Rejected",
              "expired": "Expired (demo reset)"}
    for status, title in titles.items():
        rows = groups.get(status, [])
        if status in ("expired", "asked") and not rows:
            continue
        if rows:
            trs = "".join(
                f"<tr><td class='mono-cell'>{escape(a.order_id)}</td><td class='right'><b>{_money(a.amount)}</b></td>"
                f"<td>{escape(a.reason)}</td><td class='mono-cell'>{_when(a.created_at)}</td>"
                f"<td class='mono-cell'>{_when(a.decided_at)}</td>"
                f"<td class='right'>{f'<a class=link href=/dashboard/activity/{e.id}>Email</a>' if e else ''}</td></tr>"
                for a, e in rows)
            table = (f"<table><thead><tr><th>Order</th><th class='right'>Amount</th><th>Reason</th><th>Asked (UTC)</th>"
                     f"<th>Decided in Slack (UTC)</th><th></th></tr></thead><tbody>{trs}</tbody></table>")
        else:
            table = "<p class='muted pad'>None.</p>"
        sections += (f"<section class='card flush'><h2 class='pad-h'>{escape(title)} "
                     f"<span class='count mono'>{len(rows)}</span></h2>{table}</section>")
    body = f"""
<section class='intro'>
  <p class='mono muted'>Approvals · refunds</p>
  <h1>{headline}</h1>
  <p class='lead'>The agent can only ask. A refund is applied when someone clicks Approve in Slack, and the
  amount and refund window are checked again at that moment.</p>
</section>
{sections}
"""
    return HTMLResponse(_page("Approvals", "approvals", body))


# --- Layout -----------------------------------------------------------------------
_FONTS = "https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap"

_CSS = """
:root{--paper:#FAFAFA;--ink:#0A0A0A;--muted:#6B6B6B;--line:#E5E5E5;--line-2:#F0F0F0;--soft:#F5F5F5;--card:#FFFFFF;
  --black:#0A0A0A;--black-2:#262626;--gray-soft:#F5F5F5;--gray-mid:#A3A3A3;
  --accent:#0A0A0A;--accent-ink:#0A0A0A;--accent-soft:#F5F5F5;--accent-line:#D4D4D4;--accent-deep:#0A0A0A;
  --alert:#0A0A0A;--alert-soft:#F5F5F5;--ok:#16A34A}
*{box-sizing:border-box}
html{color-scheme:light}
body{margin:0;background:var(--paper);color:var(--ink);font:15px/1.6 Inter,system-ui,sans-serif;
  -webkit-font-smoothing:antialiased;font-feature-settings:'cv11','ss01'}
a{color:inherit}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.wrap{max-width:1120px;margin:0 auto;padding:28px 32px 72px}
.mono{font-size:12px;font-weight:500;letter-spacing:.06em;text-transform:uppercase}
.mono-cell{font-size:13.5px;white-space:nowrap;font-variant-numeric:tabular-nums}
.muted{color:var(--muted)}
h1,h2{font-family:Inter,system-ui,sans-serif;font-weight:600;letter-spacing:-.02em;margin:0}
h1{font-size:44px;line-height:1.12;max-width:24ch;margin:.2em 0 .3em}
h1 em{font-style:normal;color:var(--accent)}
h2{font-size:19px;line-height:1.3;margin-bottom:14px}
.top{display:flex;align-items:center;justify-content:space-between;gap:24px;padding-bottom:20px;
  border-bottom:1px solid var(--line);margin-bottom:40px;flex-wrap:wrap}
.brand{display:flex;align-items:baseline;gap:12px}
.brand b{font-weight:600;font-size:18px;letter-spacing:-.01em}
.tabs{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.pill{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:8px 16px;background:var(--card);
  color:var(--ink);text-decoration:none;transition:background .12s,border-color .12s;
  font:500 14px Inter,system-ui,sans-serif;cursor:pointer}
.pill:hover{background:var(--soft)}
.pill.on{background:var(--black);border-color:var(--black);color:#fff}
.pill.small{padding:5px 13px;font-size:13px}
.pill.ghost{border-color:transparent;background:transparent}.pill.ghost:hover{background:var(--soft)}
.pill.primary{background:var(--black);color:#fff;border-color:var(--black);padding:10px 20px}
.pill.primary:hover{background:var(--black-2)}
.intro{margin-bottom:36px}
.lead{font-size:18px;max-width:60ch;margin:0 0 22px;color:var(--muted)}
.picker{display:flex;gap:10px;flex-wrap:wrap}
.card{border:1px solid var(--line);border-radius:14px;background:var(--card);padding:24px 26px;margin-bottom:24px;
  box-shadow:0 1px 2px rgba(0,0,0,.04)}
.card.tint{background:var(--gray-soft);border-color:var(--line)}
.card.quiet{background:transparent;border-style:dashed;box-shadow:none}
.card.alert{border-color:var(--black);background:#fff;box-shadow:none}
.card.alert h2{color:var(--accent-deep)}
.fig.hot .val{color:var(--accent-ink)}
.card.flush{padding:20px 0 6px;overflow-x:auto}
.pad{padding:0 26px}.pad-h{padding:0 26px}
.grid-2{display:grid;grid-template-columns:1.5fr 1fr;gap:24px;align-items:start}
.grid-2.wide-left{grid-template-columns:1.7fr 1fr}
.grid-2>.card,.stack>.card{margin-bottom:0}.stack{display:grid;gap:24px}
.grid-2{margin-bottom:24px}
.bar{display:flex;height:28px;border-radius:999px;overflow:hidden;margin:6px 0 18px;background:var(--soft)}
.seg{display:block;height:100%;border-right:2px solid #fff}.seg:last-child{border-right:0}
.a-replied{background:var(--black);color:#fff}
.a-approval{background:var(--gray-mid);color:#fff}
.a-escalated{background:#525252;color:#fff}
.a-ignored{background:repeating-linear-gradient(135deg,#fff 0 5px,#E0E0E0 5px 7px)}
.legend{list-style:none;padding:0;margin:0 0 20px;display:grid;grid-template-columns:1fr 1fr;gap:8px 20px}
.legend li{display:flex;align-items:center;gap:10px}.legend b{margin-left:auto;font-weight:600;font-variant-numeric:tabular-nums}
.dot{width:12px;height:12px;border-radius:50%;display:inline-block;flex:none;box-shadow:inset 0 0 0 1px rgba(0,0,0,.12)}
.link{font-weight:600;color:var(--ink);text-decoration:none;border-bottom:1.5px solid var(--ink)}
.link:hover{color:var(--muted);border-color:var(--muted)}
.link::after{content:' \\2192'}
.back::after{content:''}.back::before{content:'\\2190  '}
.back{display:inline-block;margin-bottom:22px}
.figures{display:grid;grid-template-columns:repeat(5,1fr);padding:0}
.fig{padding:20px 22px;border-right:1px solid var(--line);display:flex;flex-direction:column;gap:6px}
.fig:last-child{border-right:0}
.fig .mono{min-height:2.8em;color:var(--muted)}
.fig .val{font-weight:600;font-size:34px;line-height:1.05;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.small-text{font-size:13px}
ul.plain{list-style:none;padding:0;margin:0 0 18px}ul.plain li{padding:8px 0;border-bottom:1px solid var(--line-2)}
table{width:100%;border-collapse:collapse}
th{font:500 11.5px Inter,system-ui,sans-serif;letter-spacing:.06em;text-transform:uppercase;color:var(--muted);
  text-align:left;padding:10px 16px;border-bottom:1px solid var(--line)}
td{padding:13px 16px;border-bottom:1px solid var(--line-2);vertical-align:top}
th:first-child,td:first-child{padding-left:26px}th:last-child,td:last-child{padding-right:26px}
tbody tr:last-child td{border-bottom:0}
tr.go{cursor:pointer}tr.go:hover td{background:#FAFAFA}
th{white-space:nowrap}
td a{text-decoration:none;font-weight:500}
.right{text-align:right}.nowrap{white-space:nowrap}
.step .meta{font-size:12.5px;white-space:nowrap;color:var(--muted);font-variant-numeric:tabular-nums}
.badge{display:inline-block;border:1px solid transparent;border-radius:999px;padding:2px 11px;font-size:12.5px;
  font-weight:500;white-space:nowrap;background:var(--soft)}
.badge.a-replied{background:#F0F0F0;color:var(--black)}
.badge.a-approval{background:#E5E5E5;color:var(--black)}
.badge.a-escalated{background:var(--black);color:#fff}
.badge.a-ignored{background:#fff;color:var(--muted);border-color:var(--line)}
.count{display:inline-block;border-radius:999px;padding:1px 9px;font-size:12px;background:var(--soft);
  vertical-align:middle;margin-left:6px;letter-spacing:0}
.steps{list-style:none;padding:0;margin:0}
.step{display:grid;grid-template-columns:44px 1fr auto;gap:14px;padding:14px 0;border-bottom:1px solid var(--line-2);align-items:start}
.step:last-child{border-bottom:0}
.step p{margin:0}
.step .num{display:inline-grid;place-items:center;width:32px;height:32px;border:1px solid var(--line);border-radius:50%;
  font-size:12px;font-weight:500;letter-spacing:0;background:#fff;font-variant-numeric:tabular-nums}
.step.tool .num{background:var(--black);border-color:var(--black);color:#fff}
.step.model p{color:var(--muted)}
.step.blocked .num{background:var(--accent-deep);border-color:var(--accent-deep);color:#fff}
.step.person{background:var(--accent-soft);margin:6px -14px 0;padding:14px;border:1px solid var(--accent-line);border-radius:12px}
.step.person .num{background:#fff;border:1px dashed var(--accent)}
.step.person p{font-weight:500}
.who{display:inline-block;font-size:11px;border:1px solid var(--line);border-radius:999px;padding:1px 9px;
  margin-bottom:6px;background:#fff}
blockquote{margin:10px 0 0;padding:12px 16px;border-left:3px solid var(--black);background:#FAFAFA;
  white-space:pre-wrap;font-size:14px;border-radius:0 10px 10px 0}
.facts{margin:0;display:grid;gap:12px}.facts div{display:grid;grid-template-columns:120px 1fr;gap:12px}
.facts dt{color:var(--muted);padding-top:3px}.facts dd{margin:0;overflow-wrap:anywhere}
.login{max-width:440px;margin:12vh auto 0}
.login input{width:100%;font:16px Inter,system-ui,sans-serif;padding:12px 14px;border:1px solid var(--line);
  border-radius:10px;background:#fff;margin:8px 0 20px}
.err{color:var(--accent-deep);font-weight:500}
footer{margin-top:48px;padding-top:18px;border-top:1px solid var(--line);display:flex;justify-content:space-between}
:root{--green:#15803D;--green-solid:#16A34A;--green-soft:#DCFCE7;--amber:#B45309;--amber-solid:#F59E0B;--amber-soft:#FEF3C7;
  --amber-line:#FCD34D;--red:#B91C1C;--red-solid:#DC2626;--red-soft:#FEE2E2;--blue:#1D4ED8;--blue-solid:#3B82F6;--blue-soft:#DBEAFE}
.a-replied{background:var(--green-solid);color:#fff}
.a-approval{background:var(--amber-solid);color:#fff}
.a-escalated{background:var(--red-solid);color:#fff}
.a-waiting{background:var(--blue-solid);color:#fff}
.badge.a-replied{background:var(--green-soft);color:var(--green)}
.badge.a-approval{background:var(--amber-soft);color:var(--amber)}
.badge.a-escalated{background:var(--red-soft);color:var(--red)}
.badge.a-waiting{background:var(--blue-soft);color:var(--blue)}
.card.alert{border-color:var(--amber-line);background:var(--amber-soft)}
.card.alert h2{color:var(--amber)}
.fig.hot .val{color:var(--amber)}
@media (max-width:900px){h1{font-size:34px}.grid-2,.grid-2.wide-left{grid-template-columns:1fr}
  .figures{grid-template-columns:1fr 1fr}.fig{border-bottom:1px solid var(--line)}}
"""


def _head(title: str) -> str:
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'>"
            f"<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<meta name='robots' content='noindex,nofollow'><title>{escape(title)} · Brewline agents</title>"
            f"<link rel='preconnect' href='https://fonts.googleapis.com'>"
            f"<link rel='preconnect' href='https://fonts.gstatic.com' crossorigin>"
            f"<link rel='stylesheet' href='{_FONTS}'><style>{_CSS}{EXTRA_CSS}</style></head>")


# page key: (section, label, href). Sections: home, support (Agent 1), leads (Agent 2).
NAV = {
    "home": ("home", "Home", "/dashboard"),
    "overview": ("support", "Overview", "/dashboard/support"),
    "activity": ("support", "Activity", "/dashboard/activity"),
    "approvals": ("support", "Approvals", "/dashboard/approvals"),
    "leads-overview": ("leads", "Overview", "/dashboard/leads"),
    "leads-list": ("leads", "Leads", "/dashboard/leads/list"),
    "leads-approvals": ("leads", "Approvals", "/dashboard/leads/approvals"),
}
SECTIONS = (("home", "Home", "/dashboard"), ("support", "Agent 1 · Support inbox", "/dashboard/support"),
            ("leads", "Agent 2 · Lead follow-up", "/dashboard/leads"))

EXTRA_CSS = """
.sub{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:-22px 0 36px}
.sub .mono{margin-right:6px}
"""


def _page(title: str, active: str, body: str) -> str:
    section = NAV.get(active, ("home",))[0]
    tabs = "".join(
        f"<a class='pill{' on' if key == section else ''}' href='{href}'>{escape(label)}</a>"
        for key, label, href in SECTIONS)
    sub = ""
    if section != "home":
        agent = "Agent 1 · Support inbox" if section == "support" else "Agent 2 · Lead follow-up"
        links = "".join(
            f"<a class='pill small{' on' if key == active else ''}' href='{href}'>{escape(label)}</a>"
            for key, (sec, label, href) in NAV.items() if sec == section)
        sub = f"<nav class='sub'><span class='mono muted'>{escape(agent)}</span>{links}</nav>"
    return (f"{_head(title)}<body><div class='wrap'>"
            f"<header class='top'><div class='brand'><b>Brewline Coffee Co.</b>"
            f"<span class='mono muted'>Your agents</span></div>"
            f"<nav class='tabs'>{tabs}<form method='post' action='/dashboard/logout' style='margin:0'>"
            f"<button class='pill ghost small'>Sign out</button></form></nav></header>{sub}"
            f"<main>{body}</main>"
            f"<footer class='mono muted'><span>Read-only · from the agents' own records</span>"
            f"<span>Times in UTC</span></footer></div></body></html>")


def _login_html(error: str) -> str:
    err = f"<p class='err'>{escape(error)}</p>" if error else ""
    return (f"{_head('Sign in')}<body><div class='wrap'><div class='login'>"
            f"<p class='mono muted'>Brewline Coffee Co. · Support inbox agent</p>"
            f"<h1>Sign in to the dashboard.</h1>"
            f"<form method='post' action='/dashboard/login' class='card'>{err}"
            f"<label class='mono' for='pw'>Password</label>"
            f"<input id='pw' type='password' name='password' autocomplete='current-password' required autofocus>"
            f"<button class='pill primary' type='submit'>Sign in</button></form></div></div></body></html>")
