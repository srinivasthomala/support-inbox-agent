"""Agent 2's dashboard (lead follow-up), read-only, behind the same login.

- Overview (/dashboard/leads): new leads, first-reply time, calls booked, hot
  leads, offers waiting for a person, and the average AI cost per lead.
- Leads (/dashboard/leads/list): every lead with its score and status.
- One lead (/dashboard/leads/{id}): its steps in plain words, with the
  person's Slack decision as its own "Person" step. Approver names are never shown.
- Approvals (/dashboard/leads/approvals): offers, pending and decided.

Everything from an email is escaped before it is shown: it is untrusted input.
"""
from __future__ import annotations

import json
import statistics
from collections import defaultdict
from datetime import datetime, timedelta
from html import escape
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.dashboard import _aware, _money, _page, _secs, _when, require_login
from app.db import get_db, utcnow
from app.leads import catalog
from app.leads.models import Lead, LeadEvent, QuoteApproval

router = APIRouter(prefix="/dashboard/leads", include_in_schema=False)

STATUS = {  # status: (label, css class)
    "new": ("New", "a-ignored"),
    "waiting_on_lead": ("Waiting for their reply", "a-approval"),
    "waiting_approval": ("Waiting for your approval", "a-escalated"),
    "with_person": ("With a person", "a-person"),
    "booked": ("Call booked", "a-replied"),
    "closed:no_reply": ("Closed, no reply", "a-ignored"),
    "closed:not_a_lead": ("Not a lead", "a-ignored"),
}
SCORES = {"hot": "s-hot", "warm": "s-warm", "cold": "s-cold"}
PERIODS = {"month": "This month", "30d": "Last 30 days", "all": "Since launch"}

CSS = """
.a-person{background:#fff;border:1px dashed var(--peach)}
.score{display:inline-block;border-radius:999px;padding:2px 10px;font:600 11px Inter,system-ui,sans-serif;
  letter-spacing:.06em;text-transform:uppercase;border:1px solid transparent}
.s-hot{background:var(--peach);color:#fff}
.s-warm{background:var(--peach-soft);color:var(--peach-deep)}
.s-cold{background:#fff;color:var(--muted);border-color:var(--line)}
.tagrow{display:flex;gap:8px;flex-wrap:wrap;margin-top:6px}
.tag{display:inline-block;border:1px solid var(--line);border-radius:999px;padding:2px 11px;font-size:12.5px;color:var(--muted);background:#fff}
.tag.alert{background:var(--peach-soft);color:var(--peach-deep);border-color:var(--peach-line)}
.step.lead .num{background:#fff;color:var(--ink)}
.step.system p{color:var(--muted);font-size:14px}
.step.system .num{background:transparent;border-style:dashed;color:var(--muted)}
.who.lead{background:var(--soft)}
.lead-sub{color:var(--muted);font-size:13.5px}
"""


def status_key(lead: Lead) -> str:
    return f"closed:{lead.closed_reason or 'no_reply'}" if lead.status == "closed" else lead.status


def status_badge(lead: Lead) -> str:
    label, cls = STATUS.get(status_key(lead), (lead.status, "a-ignored"))
    return f"<span class='badge {cls}'>{escape(label)}</span>"


def score_pill(score: str) -> str:
    return f"<span class='score {SCORES.get(score, 's-cold')}'>{escape(score)}</span>"


def _period_start(period: str) -> datetime | None:
    now = utcnow()
    if period == "month":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if period == "30d":
        return now - timedelta(days=30)
    return None


def leads_in(db: Session, period: str = "all", status: str | None = None) -> list[Lead]:
    q = select(Lead).order_by(Lead.created_at.desc(), Lead.id.desc())
    since = _period_start(period)
    if since is not None:
        q = q.where(Lead.created_at >= since)
    rows = list(db.scalars(q))
    if status:
        rows = [lead for lead in rows if status_key(lead) == status]
    return rows


def real_leads(leads: list[Lead]) -> list[Lead]:
    return [lead for lead in leads if not (lead.status == "closed" and lead.closed_reason == "not_a_lead")]


def booked_lead_ids(db: Session, since=None) -> set[int]:
    """Leads with a call that still stands: their latest booking event is a booking (not a
    cancellation), made in the period. A booked-then-cancelled call does not count."""
    events = db.scalars(select(LeadEvent).where(LeadEvent.code.in_(("booked", "booking_cancelled")))
                        .order_by(LeadEvent.at, LeadEvent.id)).all()
    latest = {e.lead_id: e for e in events}
    return {lead_id for lead_id, e in latest.items()
            if e.code == "booked" and (since is None or _aware(e.at) >= _aware(since))}


def summarize(db: Session, period: str = "month") -> dict:
    leads = real_leads(leads_in(db, period))
    firsts = [lead.first_reply_seconds for lead in leads if lead.first_reply_seconds is not None]
    booked = len(booked_lead_ids(db, _period_start(period)))
    costs = [lead.cost_usd for lead in leads if lead.runs]
    by_status: dict[str, int] = defaultdict(int)
    for lead in leads:
        by_status[status_key(lead)] += 1
    pending = db.scalars(select(QuoteApproval).where(QuoteApproval.status == "pending")
                         .order_by(QuoteApproval.created_at)).all()
    return {
        "total": len(leads), "hot": sum(1 for lead in leads if lead.score == "hot"),
        "booked": booked, "median_first_reply": statistics.median(firsts) if firsts else None,
        "replied": len(firsts), "pending": list(pending), "by_status": dict(by_status),
        "closed_no_reply": by_status.get("closed:no_reply", 0),
        "avg_cost": sum(costs) / len(costs) if costs else None,
        "followups": sum(lead.followups_total for lead in leads),
    }


def short_time(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    if seconds < 60:
        return f"{seconds:.0f} s"
    if seconds < 3600:
        return f"{seconds / 60:.0f} min"
    return f"{seconds / 3600:.1f} h"


def offer_words(a: QuoteApproval) -> str:
    try:
        name = catalog.product(a.product_id)["name"]
    except KeyError:
        name = a.product_id
    if a.kind == "discount":
        return f"{a.discount_pct:g}% off {name}"
    return f"${a.offer_price_per_kg:.2f}/kg for {name}"


# --- Steps in plain words -------------------------------------------------------------
VERBS = {
    "get_wholesale_catalog": "read the price list", "quote_price": "work out a price",
    "update_lead": "update the lead", "send_reply": "send a reply",
    "request_offer_approval": "ask a person to approve an offer", "escalate_to_human": "hand the lead to a person",
    "mark_not_a_lead": "mark this as not a lead",
}
QUESTION_WORDS = {"volume": "weekly volume", "roast_grind": "roast and grind", "start_date": "start date"}


def _and(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


TYPE_WORDS = {"cafe": "café"}


def type_word(kind: str | None) -> str | None:
    return TYPE_WORDS.get(kind, kind) if kind else kind


def _facts_text(changed: dict) -> str:
    parts = []
    if changed.get("business_name"):
        kind = type_word(changed.get("business_type"))
        parts.append(changed["business_name"] + (f" ({kind})" if kind and kind != "other" else ""))
    elif changed.get("business_type"):
        parts.append(f"a {type_word(changed['business_type'])}")
    if changed.get("location"):
        parts.append(f"in {changed['location']}")
    if changed.get("kg_per_week") is not None:
        parts.append(f"about {changed['kg_per_week']:g} kg a week")
    if changed.get("coffees"):
        parts.append(changed["coffees"])
    if changed.get("grind"):
        parts.append(changed["grind"])
    if changed.get("start_date"):
        parts.append(f"starting {changed['start_date']}")
    return ", ".join(parts)


def _event_step(e: LeadEvent, lead: Lead) -> dict | None:
    d = json.loads(e.data or "{}")
    code, detail, actor = e.code, None, e.actor
    if not e.ok and code in VERBS:
        return {"actor": "agent", "text": f"Tried to {VERBS[code]}, and the safety checks stopped it",
                "detail": d.get("error"), "ok": False, "at": e.at}
    if code == "inbound":
        first = d.get("kind") == "enquiry"
        text = "The enquiry arrived" if first else f"{lead.first_name if lead.first_name != 'there' else 'The lead'} replied"
        if d.get("cancelled_followups") and not first:
            text += ", so the planned follow-up was cancelled"
        detail = d.get("excerpt")
    elif code == "get_wholesale_catalog":
        text = "Read the wholesale price list"
    elif code == "quote_price":
        text = (f"Worked out the price: {d.get('kg_per_week', 0):g} kg a week of {d.get('product')} at "
                f"${d.get('price_per_kg', 0):.2f}/kg, ${d.get('weekly_total', 0):,.2f} a week")
    elif code == "update_lead":
        facts = _facts_text(d.get("changed") or {})
        score, prev = d.get("score"), d.get("previous_score")
        scored = f"scored the lead {score}" + (f" (was {prev})" if prev and prev != score else "")
        text = f"Noted {facts}, and {scored}" if facts else f"Checked what it knew about the lead, and {scored}"
        if d.get("why"):
            why = [w if i == 0 else w[:1].lower() + w[1:] for i, w in enumerate(d["why"])]
            detail = "Why: " + "; ".join(why)
    elif code == "send_reply":
        if d.get("mode") == "followup":
            text = f"Sent follow-up {d.get('followup_n')} of 2 in the same thread, as there was no reply"
        else:
            bits = []
            if "$" in (d.get("body") or ""):
                bits.append("wholesale prices")
            qs = [QUESTION_WORDS[q] for q in d.get("questions") or [] if q in QUESTION_WORDS]
            if qs:
                bits.append("questions about " + _and(qs))
            if d.get("booking_link"):
                bits.append("a booking link")
            text = "Replied in the same thread" + (" with " + _and(bits) if bits else "")
        detail = d.get("body")
    elif code == "request_offer_approval":
        pct = d.get("discount_pct")
        text = (f"Asked a person in Slack to approve {pct:g}% off {d.get('product')} "
                f"(${d.get('offer_price_per_kg', 0):.2f}/kg), and told the lead the team will confirm")
        detail = d.get("holding_reply")
    elif code == "escalate_to_human":
        text, detail = f"Handed the lead to a person in Slack: {d.get('reason', '')}", d.get("summary")
    elif code == "mark_not_a_lead":
        text = f"Decided this is not a sales lead: {d.get('reason', '')}"
    elif code == "sheet_updated":
        who = d.get("business") or lead.contact_name or lead.email
        kg = f" · {d['kg_per_week']:g} kg a week" if d.get("kg_per_week") is not None else ""
        text = f"Logged the lead in the sheet: {who}{kg} · {d.get('score')}"
    elif code == "sheet_failed":
        actor, text = "system", "Could not update the sheet this time; it catches up on the next step"
    elif code == "hot_alert":
        text = "Sent the hot lead to a person in Slack with a summary"
    elif code == "followup_scheduled":
        due = _aware(datetime.fromisoformat(d["due"])) if d.get("due") else None
        when = due.strftime("%b %d").replace(" 0", " ") if due else "later"
        text = (f"Will follow up on {when} if there is no reply" if d.get("n") == 1
                else f"Will send a last follow-up on {when} if there is still no reply")
    elif code == "close_scheduled":
        due = _aware(datetime.fromisoformat(d["due"])) if d.get("due") else None
        text = f"Will close the lead on {due.strftime('%b %d').replace(' 0', ' ') if due else 'later'} if there is still no reply"
    elif code == "followup_fallback":
        text = (f"Sent follow-up {d.get('n')} of 2 in standard wording, because the AI model could not write it")
        detail = d.get("body")
    elif code == "closed_no_reply":
        text = "No reply after two follow-ups, so the lead was closed"
    elif code == "person_decision":
        if d.get("decision") == "approved":
            text = "A person clicked Approve in Slack. The offer was emailed to the lead."
            detail = d.get("body")
        else:
            text = "A person clicked Reject in Slack. Nothing was offered, and a person is following up."
    elif code == "booked":
        start = _aware(datetime.fromisoformat(d["start"])) if d.get("start") else None
        when = f" for {start:%b %d, %H:%M} UTC".replace(" 0", " ") if start else ""
        text = f"{'Moved' if d.get('rescheduled') else 'Booked'} a call{when} with the booking link"
        if d.get("cancelled_followups"):
            text += ", so the planned follow-ups were cancelled"
    elif code == "booking_cancelled":
        text = "Cancelled the call"
    elif code in ("stopped", "agent_failed", "error"):
        text = f"Stopped automatic handling: {d.get('reason', 'a problem')}. A person was told in Slack."
    elif code == "left_for_person":
        text = "A person is handling this lead, so the agent did not reply and told the team in Slack"
    elif code == "ignored":
        text = f"Did not reply: {d.get('reason', '')}"
    elif code == "reopened":
        text = "The lead came back after it was closed, so it was reopened"
    elif code == "skipped":
        text = f"Skipped an automatic email ({d.get('reason', '')}) without calling the AI model"
    elif code == "model_error":
        text = "Could not reach the AI model"
    elif code in ("job_stuck", "job_failed"):
        text = f"A scheduled {d.get('kind', 'job')} did not finish; a person was asked to check"
    elif code == "offer_blocked":
        text = "The offer no longer passed the rules when it was approved, so it was not sent"
    else:
        text = code.replace("_", " ").capitalize()
    return {"actor": actor, "text": text, "detail": detail, "ok": bool(e.ok), "at": e.at}


def lead_steps(db: Session, lead: Lead) -> list[dict]:
    events = db.scalars(select(LeadEvent).where(LeadEvent.lead_id == lead.id)
                        .order_by(LeadEvent.at, LeadEvent.id)).all()
    steps = [s for s in (_event_step(e, lead) for e in events) if s]
    for a in db.scalars(select(QuoteApproval).where(QuoteApproval.lead_id == lead.id,
                                                    QuoteApproval.status == "pending")):
        steps.append({"actor": "person", "text": "Waiting for a person to click Approve or Reject in Slack. "
                      "No discount is offered until then.", "detail": None, "ok": True, "at": None})
    return steps


def since_start(lead: Lead, at: datetime | None, first: bool) -> str:
    if at is None:
        return "now"
    secs = max(0.0, (_aware(at) - _aware(lead.created_at)).total_seconds())
    if first:
        return "0:00"
    if secs < 60:
        return f"0:{int(secs):02d}"
    if secs < 3600:
        return f"{max(1, round(secs / 60))} min"
    if secs < 86400:
        return f"{secs / 3600:.0f} h"
    return f"Day {int(secs // 86400)}"


def steps_html(lead: Lead, steps: list[dict]) -> str:
    if not steps:
        return "<p class='muted'>No steps recorded yet.</p>"
    items, n = "", 0
    for i, st in enumerate(steps):
        actor = st["actor"]
        if actor == "person":
            badge = "<span class='num mono'>P</span>"
            tag = "<span class='who mono'>Person</span>"
        else:
            n += 1
            badge = f"<span class='num mono'>{n:02d}</span>"
            tag = "<span class='who lead mono'>Lead</span>" if actor == "lead" else ""
        kind = {"agent": "tool", "lead": "lead", "person": "person", "system": "system"}.get(actor, "tool")
        detail = f"<blockquote>{escape(st['detail'])}</blockquote>" if st.get("detail") else ""
        items += (f"<li class='step {kind}{'' if st['ok'] else ' blocked'}'>{badge}"
                  f"<div>{tag}<p>{escape(st['text'])}</p>{detail}</div>"
                  f"<span class='meta muted'>{escape(since_start(lead, st['at'], i == 0))}</span></li>")
    return f"<ol class='steps'>{items}</ol>"


def page(title: str, active: str, body: str) -> HTMLResponse:
    return HTMLResponse(_page(title, active, f"<style>{CSS}</style>{body}"))


# --- Pages ------------------------------------------------------------------------------
@router.get("")
def overview(request: Request, range: str = "month", _=Depends(require_login), db: Session = Depends(get_db)):
    period = range if range in PERIODS else "month"
    s = summarize(db, period)
    label = PERIODS[period]
    picker = "".join(
        f"<a class='pill small{' on' if key == period else ''}' href='/dashboard/leads?range={key}'>{escape(name)}</a>"
        for key, name in PERIODS.items())
    segments, legend = "", ""
    for key in ("booked", "waiting_on_lead", "waiting_approval", "with_person", "closed:no_reply", "new"):
        n = s["by_status"].get(key, 0)
        if not n:
            continue
        lab, cls = STATUS[key]
        segments += f"<span class='seg {cls}' style='flex:{n}' title='{escape(lab)}: {n}'></span>"
        legend += f"<li><span class='dot {cls}'></span>{escape(lab)} <b>{n}</b></li>"
    bar = (f"<div class='bar'>{segments}</div><ul class='legend'>{legend}</ul>" if s["total"]
           else "<p class='muted'>No leads came in during this period.</p>")
    if s["total"]:
        lead_line = (f"Every one got a reply, typically within {short_time(s['median_first_reply'])}. "
                     if s["replied"] == s["total"] else
                     f"{s['replied']} got a reply, typically within {short_time(s['median_first_reply'])}. ")
        lead_line += f"{s['booked']} booked a call and {s['hot']} {'was' if s['hot'] == 1 else 'were'} hot."
    else:
        lead_line = "No leads yet in this period. Pick a longer period to see earlier ones."
    if s["pending"]:
        rows = ""
        for a in s["pending"][:5]:
            lead = db.get(Lead, a.lead_id)
            rows += (f"<li><b>{escape(offer_words(a))}</b> for {escape(lead.business_name or lead.title)} "
                     f"<span class='muted'>· asked {_when(a.created_at)}</span> "
                     f"<a class='link' href='/dashboard/leads/{lead.id}'>Lead</a></li>")
        waiting = (f"<ul class='plain'>{rows}</ul><p class='muted'>Approve or reject in Slack. "
                   "Nothing is offered until then.</p>")
    else:
        waiting = "<p class='muted'>Nothing is waiting for you.</p>"
    figures = [
        ("New leads", str(s["total"]), label.lower()),
        ("First reply", short_time(s["median_first_reply"]), "typical time to reply"),
        ("Calls booked", str(s["booked"]), "through the booking link"),
        ("Hot leads", str(s["hot"]), "sent to a person in Slack"),
        ("Waiting for approval", str(len(s["pending"])), "offers, right now"),
        ("AI cost per lead", _money(s["avg_cost"]) if s["avg_cost"] is not None else "n/a", "average, all steps"),
    ]
    figs = "".join(
        f"<div class='fig{' hot' if k == 'Waiting for approval' and s['pending'] else ''}'><span class='mono'>{escape(k)}</span>"
        f"<span class='val'>{escape(v)}</span><span class='muted small-text'>{escape(note)}</span></div>"
        for k, v, note in figures)
    body = f"""
<section class='intro'>
  <p class='mono muted'>Lead follow-up · {escape(label)}</p>
  <h1><em>{s['total']}</em> new {'lead' if s['total'] == 1 else 'leads'} {escape(label.lower())}.</h1>
  <p class='lead'>{escape(lead_line)}</p>
  <div class='picker'>{picker}</div>
</section>
<section class='grid-2'>
  <div class='card'><h2>Where the leads are</h2>{bar}<a class='link' href='/dashboard/leads/list'>See every lead</a></div>
  <div class='card {"alert" if s["pending"] else "quiet"}'><h2>Waiting on you</h2>{waiting}</div>
</section>
<section class='card figures' style='grid-template-columns:repeat(6,1fr)'>{figs}</section>
"""
    return page("Lead follow-up", "leads-overview", body)


@router.get("/list")
def lead_list(request: Request, status: str = "", _=Depends(require_login), db: Session = Depends(get_db)):
    status = status if status in STATUS else ""
    leads = leads_in(db, "all", status or None)
    filters = f"<a class='pill small{'' if status else ' on'}' href='/dashboard/leads/list'>All</a>"
    for key in ("waiting_on_lead", "waiting_approval", "booked", "with_person", "closed:no_reply", "closed:not_a_lead"):
        filters += (f"<a class='pill small{' on' if key == status else ''}' "
                    f"href='/dashboard/leads/list?{urlencode({'status': key})}'>{escape(STATUS[key][0])}</a>")
    if leads:
        rows = "".join(
            f"<tr class='go' onclick=\"location.href='/dashboard/leads/{lead.id}'\">"
            f"<td class='mono-cell'>{_when(lead.created_at)}</td>"
            f"<td><a href='/dashboard/leads/{lead.id}'>{escape(lead.title)}</a>"
            f"<div class='lead-sub'>{escape(lead.business_name or lead.contact_name or lead.email)}</div></td>"
            f"<td>{score_pill(lead.score)}</td><td>{status_badge(lead)}</td>"
            f"<td class='mono-cell right'>{f'{lead.kg_per_week:g} kg' if lead.kg_per_week is not None else ''}</td>"
            f"<td class='mono-cell right'>{short_time(lead.first_reply_seconds) if lead.first_reply_seconds is not None else ''}</td>"
            f"<td class='mono-cell right'>{lead.followups_total}</td></tr>"
            for lead in leads)
        table = (f"<table><thead><tr><th>First contact (UTC)</th><th>Lead</th><th>Score</th><th>Status</th>"
                 f"<th class='right'>A week</th><th class='right'>First reply</th><th class='right'>Follow-ups</th>"
                 f"</tr></thead><tbody>{rows}</tbody></table>")
    else:
        table = "<p class='muted pad'>No leads yet.</p>"
    body = f"""
<section class='intro'>
  <p class='mono muted'>Leads · {len(leads)}</p>
  <h1>Every lead, scored and followed up.</h1>
  <div class='picker'>{filters}</div>
</section>
<section class='card flush'>{table}</section>
"""
    return page("Leads", "leads-list", body)


@router.get("/approvals")
def approvals(request: Request, _=Depends(require_login), db: Session = Depends(get_db)):
    rows = db.execute(select(QuoteApproval, Lead).join(Lead, Lead.id == QuoteApproval.lead_id)
                      .order_by(QuoteApproval.created_at.desc(), QuoteApproval.id.desc())).all()
    groups: dict[str, list] = {"pending": [], "approved": [], "rejected": [], "expired": []}
    for a, lead in rows:
        groups.setdefault(a.status, []).append((a, lead))
    n_ok = len(groups["approved"])
    headline = ("No offers sent yet." if not n_ok else
                "1 offer sent, approved by a person." if n_ok == 1 else
                f"{n_ok} offers sent, every one approved by a person.")
    sections = ""
    for status, title in {"pending": "Waiting for a decision", "approved": "Approved", "rejected": "Rejected",
                          "expired": "Expired (demo reset)"}.items():
        items = groups.get(status, [])
        if status == "expired" and not items:
            continue
        if items:
            trs = "".join(
                f"<tr><td><b>{escape(offer_words(a))}</b><div class='lead-sub'>{a.kg_per_week:g} kg a week · "
                f"list ${a.list_price_per_kg:.2f}/kg, offer ${a.offer_price_per_kg:.2f}/kg</div></td>"
                f"<td>{escape(lead.business_name or lead.title)}</td><td>{escape(a.reason)}</td>"
                f"<td class='mono-cell'>{_when(a.created_at)}</td><td class='mono-cell'>{_when(a.decided_at)}</td>"
                f"<td class='right nowrap'><a class='link' href='/dashboard/leads/{lead.id}'>Lead</a></td></tr>"
                for a, lead in items)
            table = (f"<table><thead><tr><th>Offer</th><th>Lead</th><th>Agent's reason</th><th>Asked (UTC)</th>"
                     f"<th>Decided in Slack (UTC)</th><th></th></tr></thead><tbody>{trs}</tbody></table>")
        else:
            table = "<p class='muted pad'>None.</p>"
        sections += (f"<section class='card flush'><h2 class='pad-h'>{escape(title)} "
                     f"<span class='count mono'>{len(items)}</span></h2>{table}</section>")
    rules = catalog.catalog()["discount_rules"]
    body = f"""
<section class='intro'>
  <p class='mono muted'>Approvals · discounts and custom prices</p>
  <h1>{escape(headline)}</h1>
  <p class='lead'>The agent can only ask. Rules in code allow at most {rules['max_discount_pct']:g}% off, only at
  {rules['min_kg_per_week_for_discount']:g} kg a week or more, never below a set floor price. An offer is emailed only when
  someone clicks Approve in Slack, and the rules are checked again at that moment.</p>
</section>
{sections}
"""
    return page("Offer approvals", "leads-approvals", body)


@router.get("/{lead_id}")
def lead_detail(lead_id: int, request: Request, _=Depends(require_login), db: Session = Depends(get_db)):
    lead = db.get(Lead, lead_id)
    if lead is None:
        raise HTTPException(status_code=404)
    steps = lead_steps(db, lead)
    tag_html = f"<span class='tag{' alert' if lead.status == 'waiting_approval' else ''}'>{escape(STATUS.get(status_key(lead), (lead.status,))[0].lower())}</span>"
    if lead.first_reply_seconds is not None:
        tag_html += f"<span class='tag'>first reply in {escape(short_time(lead.first_reply_seconds))}</span>"
    tag_html += score_pill(lead.score)
    reasons = json.loads(lead.score_reasons or "[]")
    reasons = [r if i == 0 else r[:1].lower() + r[1:] for i, r in enumerate(reasons)]
    facts = [
        ("First contact", _when(lead.created_at, True) + " UTC"), ("From", f"{lead.contact_name} <{lead.email}>"),
        ("Business", ", ".join(x for x in (lead.business_name, type_word(lead.business_type), lead.location) if x) or "not known yet"),
        ("Volume", f"about {lead.kg_per_week:g} kg a week" if lead.kg_per_week is not None else "not known yet"),
        ("Coffee", ", ".join(x for x in (lead.coffees, lead.roast, lead.grind) if x) or "not known yet"),
        ("Start", lead.start_date or "not known yet"),
        ("Score", f"{lead.score}: " + "; ".join(reasons) if reasons else lead.score),
        ("Follow-ups", f"{lead.followups_total} sent"),
        ("AI cost", f"{_money(lead.cost_usd)} over {lead.runs} {'run' if lead.runs == 1 else 'runs'}"),
    ]
    if lead.booked_for:
        facts.insert(6, ("Call", _when(lead.booked_for, True) + " UTC"))
    facts_html = "".join(f"<div><dt class='mono'>{escape(k)}</dt><dd>{escape(v)}</dd></div>" for k, v in facts)
    offer_html = ""
    offers = db.scalars(select(QuoteApproval).where(QuoteApproval.lead_id == lead.id)
                        .order_by(QuoteApproval.created_at.desc())).all()
    for a in offers:
        if a.status == "pending":
            state = "<b>Waiting for a person.</b> The Approve and Reject buttons are in Slack."
        elif a.status in ("approved", "rejected") and a.decided_at:
            verb = "Approve" if a.status == "approved" else "Reject"
            state = (f"<b>{escape(a.status.capitalize())} by a person.</b> They clicked {verb} in Slack on "
                     f"{_when(a.decided_at, True)} UTC.")
        else:
            state = "<b>Not decided.</b> The request expired."
        offer_html += (f"<div class='card tint'><h2>Offer</h2><p><b>{escape(offer_words(a))}</b> at "
                       f"{a.kg_per_week:g} kg a week</p><p>List ${a.list_price_per_kg:.2f}/kg, offer "
                       f"${a.offer_price_per_kg:.2f}/kg ({_money(a.offer_price_per_kg * a.kg_per_week)} a week)</p>"
                       f"<p>{state}</p><p class='muted'>The agent can only ask. Only a person can approve an offer.</p>"
                       f"<p class='muted'>Agent's reason: {escape(a.reason)}</p></div>")
    body = f"""
<a class='link back' href='/dashboard/leads/list'>Back to leads</a>
<section class='intro'>
  <p class='mono muted'>Lead · {_when(lead.created_at).split(',')[0]}</p>
  <h1>{escape(lead.title)}</h1>
  <div class='tagrow'>{tag_html}</div>
</section>
<section class='grid-2 wide-left'>
  <div class='card'><h2>Step by step</h2>{steps_html(lead, steps)}</div>
  <div class='stack'><div class='card'><dl class='facts'>{facts_html}</dl></div>{offer_html}</div>
</section>
"""
    return page(lead.title, "leads-list", body)
