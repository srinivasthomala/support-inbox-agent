"""Tools for one run of the lead agent on one lead.

The toolbox is bound to the lead's thread, so:

- replies always go to the lead, in the same thread (no "to" field for a
  prompt injection to redirect);
- every dollar figure in an outgoing email must come from the price list,
  from a ``quote_price`` result in this run, or from an offer a person approved.
  Percentages are blocked outright in replies. A reply that breaks this is
  refused and the model is told why, so it can fix it;
- the only link allowed is the booking link, inserted by code from config;
- discounts and custom prices can only be *requested*. The rules in
  ``rules.check_offer`` decide what may be asked for, and a person decides in Slack.

Each run ends in exactly one final action: send_reply, request_offer_approval,
escalate_to_human or mark_not_a_lead. Every tool call, allowed or blocked, is
recorded as a step on the lead's timeline as it happens.
"""
from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import utcnow
from app.integrations.slack import slack_escape
from app.leads import catalog, rules
from app.leads.models import (
    BOOKED, CLOSED, WAITING_APPROVAL, WAITING_ON_LEAD, WITH_PERSON, Lead, LeadMessage, QuoteApproval,
)
from app.leads.services import LeadServices, add_event

PRODUCT_IDS = [p["id"] for p in catalog.catalog()["products"]]
QUESTIONS = ["volume", "roast_grind", "start_date"]
BUSINESS_TYPES = ["cafe", "restaurant", "office", "retailer", "hotel", "other"]
INTENTS = ["ready_to_order", "evaluating", "just_browsing"]
BOOKING_PLACEHOLDER = "[booking link]"

_NULLABLE_STR = {"type": ["string", "null"]}


def _nullable_enum(values: list[str], description: str = "") -> dict:
    """One of the values, or null. The API rejects a list "type" combined with "enum",
    so the null goes in its own anyOf branch."""
    schema: dict = {"anyOf": [{"type": "string", "enum": list(values)}, {"type": "null"}]}
    if description:
        schema["description"] = description
    return schema

TOOL_DEFINITIONS: dict[str, dict[str, Any]] = {
    "get_wholesale_catalog": {
        "name": "get_wholesale_catalog",
        "description": "Read Brewline's wholesale price list and terms: coffees, price per kg by weekly volume, "
                       "minimum order, grind, roast days, delivery, samples, payment.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    "quote_price": {
        "name": "quote_price",
        "description": "Work out the list price for a coffee at a weekly volume: price per kg, weekly total, "
                       "4-week total and delivery. Use it for every price you quote for a volume.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "product_id": {"type": "string", "enum": PRODUCT_IDS},
                "kg_per_week": {"type": "number", "description": "Total kg per week for this coffee."},
            },
            "required": ["product_id", "kg_per_week"],
            "additionalProperties": False,
        },
    },
    "update_lead": {
        "name": "update_lead",
        "description": "Record what you learned about the lead. Pass null for anything not known or not "
                       "changed. The score (hot, warm, cold) is computed from these facts and returned.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "headline": {"type": ["string", "null"],
                             "description": "Short title, e.g. 'Wholesale beans for Corner Café'."},
                "contact_name": _NULLABLE_STR,
                "business_name": _NULLABLE_STR,
                "business_type": _nullable_enum(BUSINESS_TYPES),
                "location": _NULLABLE_STR,
                "kg_per_week": {"type": ["number", "null"], "description": "Total weekly volume in kg."},
                "coffees": {"type": ["string", "null"], "description": "Coffees they are interested in."},
                "roast": _NULLABLE_STR,
                "grind": {"type": ["string", "null"], "description": "Whole bean, or the grind they want."},
                "start_date": {"type": ["string", "null"], "description": "In their words, e.g. 'early January'."},
                "start_within_days": {"type": ["integer", "null"],
                                      "description": "Your estimate of days from today until they start."},
                "intent": _nullable_enum(INTENTS),
                "notes": {"type": ["string", "null"], "description": "Anything else useful for the team."},
            },
            "required": ["headline", "contact_name", "business_name", "business_type", "location", "kg_per_week",
                         "coffees", "roast", "grind", "start_date", "start_within_days", "intent", "notes"],
            "additionalProperties": False,
        },
    },
    "send_reply": {
        "name": "send_reply",
        "description": "FINAL ACTION. Reply to the lead in this thread. Every $ amount must come from the price "
                       "list or quote_price; no percentages; no links except [booking link], which is replaced "
                       "with the real booking link when include_booking_link is true.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "body": {"type": "string", "description": "Plain-text email, signed by the wholesale team."},
                "include_booking_link": {"type": "boolean"},
                "questions_asked": {"type": "array", "items": {"type": "string", "enum": QUESTIONS},
                                    "description": "Which qualifying questions this reply asks."},
            },
            "required": ["body", "include_booking_link", "questions_asked"],
            "additionalProperties": False,
        },
    },
    "request_offer_approval": {
        "name": "request_offer_approval",
        "description": "FINAL ACTION. Ask a person to approve a discount (discount_pct) or a custom price "
                       "(offer_price_per_kg); give exactly one, the other null. Checked against the rules; if it "
                       "fails you get an error explaining why. The holding reply is sent now and must not "
                       "mention any number. The offer reply is sent only if a person clicks Approve in Slack.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "product_id": {"type": "string", "enum": PRODUCT_IDS},
                "kg_per_week": {"type": "number"},
                "discount_pct": {"type": ["number", "null"]},
                "offer_price_per_kg": {"type": ["number", "null"]},
                "reason": {"type": "string", "description": "One line for the approver."},
                "holding_reply": {"type": "string", "description": "Sent now: the team will confirm shortly."},
                "reply_if_approved": {"type": "string",
                                      "description": "Sent after approval; states the offer clearly."},
            },
            "required": ["product_id", "kg_per_week", "discount_pct", "offer_price_per_kg", "reason",
                         "holding_reply", "reply_if_approved"],
            "additionalProperties": False,
        },
    },
    "escalate_to_human": {
        "name": "escalate_to_human",
        "description": "FINAL ACTION. Hand the lead to a person in Slack. No reply is sent, and the agent stops "
                       "following up on this lead.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "reason": {"type": "string"},
                "summary": {"type": "string", "description": "2-3 lines for the team."},
            },
            "required": ["reason", "summary"],
            "additionalProperties": False,
        },
    },
    "mark_not_a_lead": {
        "name": "mark_not_a_lead",
        "description": "FINAL ACTION. For spam, sales pitches to Brewline, job applications and anything that "
                       "is not about buying coffee. Nothing is sent and the lead is closed.",
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {"reason": {"type": "string"}},
            "required": ["reason"],
            "additionalProperties": False,
        },
    },
}

MODE_TOOLS = {
    "enquiry": list(TOOL_DEFINITIONS),
    "reply": list(TOOL_DEFINITIONS),
    "followup": ["get_wholesale_catalog", "quote_price", "send_reply", "escalate_to_human"],
}


def tools_for(mode: str) -> list[dict]:
    return [TOOL_DEFINITIONS[name] for name in MODE_TOOLS[mode]]


class ToolError(Exception):
    pass


class _Empty(BaseModel):
    pass


class _Quote(BaseModel):
    product_id: Literal[tuple(PRODUCT_IDS)]  # type: ignore[valid-type]
    kg_per_week: float = Field(gt=0, le=1000)


class _Update(BaseModel):
    headline: str | None = Field(default=None, max_length=120)
    contact_name: str | None = Field(default=None, max_length=120)
    business_name: str | None = Field(default=None, max_length=200)
    business_type: Literal[tuple(BUSINESS_TYPES)] | None = None  # type: ignore[valid-type]
    location: str | None = Field(default=None, max_length=200)
    kg_per_week: float | None = Field(default=None, ge=0, le=5000)
    coffees: str | None = Field(default=None, max_length=200)
    roast: str | None = Field(default=None, max_length=100)
    grind: str | None = Field(default=None, max_length=100)
    start_date: str | None = Field(default=None, max_length=100)
    start_within_days: int | None = Field(default=None, ge=0, le=3650)
    intent: Literal[tuple(INTENTS)] | None = None  # type: ignore[valid-type]
    notes: str | None = Field(default=None, max_length=1000)


class _Reply(BaseModel):
    body: str = Field(min_length=20, max_length=4000)
    include_booking_link: bool
    questions_asked: list[Literal[tuple(QUESTIONS)]] = Field(max_length=3)  # type: ignore[valid-type]


class _Offer(BaseModel):
    product_id: Literal[tuple(PRODUCT_IDS)]  # type: ignore[valid-type]
    kg_per_week: float
    discount_pct: float | None
    offer_price_per_kg: float | None
    reason: str = Field(min_length=3, max_length=500)
    holding_reply: str = Field(min_length=20, max_length=4000)
    reply_if_approved: str = Field(min_length=20, max_length=4000)


class _Escalate(BaseModel):
    reason: str = Field(min_length=3, max_length=500)
    summary: str = Field(min_length=3, max_length=2000)


class _NotALead(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


_MONEY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)")
_PERCENT = re.compile(r"\d+(?:\.\d+)?\s*(?:%|percent\b|per cent\b)", re.I)
_URL = re.compile(r"(https?://\S+|www\.\S+)", re.I)


def amounts_in(text: str) -> list[float]:
    return [round(float(m.replace(",", "")), 2) for m in _MONEY.findall(text)]


def clean_text(text: str) -> str:
    """House style for anything emailed: no em or en dashes."""
    text = re.sub(r"\s*\u2014\s*", ", ", text)
    return text.replace("\u2013", "-").strip()


def reply_subject(subject: str) -> str:
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


def missing_questions(lead: Lead) -> list[str]:
    """Qualifying facts the lead has not given yet. Roast counts as known if they named a
    roast or a coffee; grind must be known on its own (whole bean or a grind)."""
    missing = []
    if lead.kg_per_week is None:
        missing.append("volume")
    if not lead.grind or not (lead.roast or lead.coffees):
        missing.append("roast_grind")
    if not lead.start_date and lead.start_within_days is None:
        missing.append("start_date")
    return missing


# Words that show what a question is about. Only sentences ending in "?" are read, so
# "Book a call?" or "Any questions?" never count as asking about the order.
QUESTION_TOPICS = {
    "volume": re.compile(r"\bkg\b|kilo|volume|how much|how many|pounds?\b|\blbs?\b|per week|a week|weekly", re.I),
    "roast_grind": re.compile(r"roast|grind|ground|whole[- ]?beans?|espresso|filter|brew|pour[- ]?over|blend|"
                              r"single[- ]origin|decaf|flavou?r|taste", re.I),
    "start_date": re.compile(r"\bwhen\b|start|begin|switch|open|launch|\bdate\b|timing|timeline|month|"
                             r"january|february|march|april|\bmay\b|june|july|august|september|october|"
                             r"november|december|spring|summer|autumn|fall\b|winter", re.I),
}


def asked_topics(body: str) -> set[str]:
    """Which qualifying topics the email really asks about, from its question sentences."""
    questions = [q.strip() for q in re.split(r"(?<=[.!?])\s+|\n", body) if q.strip().endswith("?")]
    return {topic for topic, pattern in QUESTION_TOPICS.items() if any(pattern.search(q) for q in questions)}


class LeadToolbox:
    def __init__(self, db: Session, lead: Lead, services: LeadServices, settings: Settings, *,
                 mode: str, run_id: int | None, reply_to: str = "", followup_n: int = 0):
        self.db = db
        self.lead = lead
        self.services = services
        self.settings = settings
        self.mode = mode
        self.run_id = run_id
        self.reply_to = reply_to
        self.followup_n = followup_n
        self.final_action: str | None = None  # replied | approval_requested | escalated | not_a_lead
        self.allowed_amounts: set[float] = set(catalog.known_amounts())
        self.sent_message: LeadMessage | None = None
        for a in db.scalars(select(QuoteApproval).where(QuoteApproval.lead_id == lead.id,
                                                        QuoteApproval.status == "approved")):
            self.allowed_amounts |= _offer_amounts(a.offer_price_per_kg, a.kg_per_week, a.list_price_per_kg)

    def execute(self, name: str, raw_input: Any) -> tuple[str, bool]:
        handlers = {
            "get_wholesale_catalog": (_Empty, self._catalog),
            "quote_price": (_Quote, self._quote),
            "update_lead": (_Update, self._update),
            "send_reply": (_Reply, self._send_reply),
            "request_offer_approval": (_Offer, self._request_offer),
            "escalate_to_human": (_Escalate, self._escalate),
            "mark_not_a_lead": (_NotALead, self._not_a_lead),
        }
        if name not in handlers or name not in MODE_TOOLS[self.mode]:
            return f"Unknown tool: {name}", True
        model, handler = handlers[name]
        inp = raw_input if isinstance(raw_input, dict) else {}
        try:
            args = model.model_validate(inp)
            result, step = handler(args)
        except ValidationError as e:
            add_event(self.db, self.lead.id, name, ok=False, run_id=self.run_id, input=inp,
                      error=f"Invalid input: {e.errors(include_url=False)}"[:500])
            return f"Invalid input: {e.errors(include_url=False)}", True
        except (ToolError, rules.OfferRejected) as e:
            add_event(self.db, self.lead.id, name, ok=False, run_id=self.run_id, input=inp, error=str(e)[:500])
            return str(e), True
        add_event(self.db, self.lead.id, name, run_id=self.run_id, **step)
        return json.dumps(result, default=str), False

    # -- checks ---------------------------------------------------------------------
    def _require_open(self):
        if self.final_action:
            raise ToolError(f"This run already finished ({self.final_action}). Stop now.")

    def _check_text(self, text: str, *, what: str, extra_amounts: set[float] = frozenset(),
                    allow_percent: float | None = None) -> None:
        for url in _URL.findall(text):
            if not (self.settings.booking_url and url.rstrip(".,)") == self.settings.booking_url):
                raise ToolError(f"The {what} contains a link ({url}). The only link allowed is "
                                f"{BOOKING_PLACEHOLDER}, set include_booking_link to add it.")
        for m in _PERCENT.findall(text):
            value = float(re.match(r"\d+(?:\.\d+)?", m).group())
            if allow_percent is None or abs(value - allow_percent) > 0.05:
                raise ToolError(f"The {what} mentions '{m}'. Percentages and discounts can't be offered in a "
                                "reply: use request_offer_approval so a person can approve it first.")
        allowed = self.allowed_amounts | set(extra_amounts)
        for amount in amounts_in(text):
            if not any(abs(amount - a) < 0.005 for a in allowed):
                raise ToolError(
                    f"The {what} quotes ${amount:,.2f}, which is not on the price list or from quote_price in "
                    "this conversation. Use quote_price for totals; special prices need request_offer_approval.")

    def _insert_booking_link(self, body: str) -> str:
        url = self.settings.booking_url
        if BOOKING_PLACEHOLDER in body:
            return body.replace(BOOKING_PLACEHOLDER, url)
        signature = self.settings.leads_signature
        line = f"If it helps, book a 15-minute call here: {url}"
        if signature in body:
            head, _, tail = body.rpartition(signature)
            return f"{head.rstrip()}\n\n{line}\n\n{signature}{tail}"
        return f"{body.rstrip()}\n\n{line}"

    def _send(self, body: str, kind: str) -> LeadMessage:
        lead = self.lead
        message_id = self.services.inbox.send_reply(
            to=lead.email, subject=reply_subject(lead.subject), body=body, thread_id=lead.thread_id,
            in_reply_to=lead.last_rfc822_id, reply_to=self.reply_to,
        )
        now = utcnow()
        msg = LeadMessage(lead_id=lead.id, direction="out", message_id=message_id or f"local-out-{lead.id}-{now.timestamp()}",
                          kind=kind, body=body, at=now)
        self.db.add(msg)
        if lead.first_reply_seconds is None and lead.created_at:
            lead.first_reply_seconds = max(0.0, (now - _aware(lead.created_at)).total_seconds())
        lead.last_outbound_at = now
        self.db.commit()
        return msg

    # -- read tools -------------------------------------------------------------------
    def _catalog(self, _args):
        return catalog.public_view(), {}

    def _quote(self, args: _Quote):
        q = catalog.quote(args.product_id, args.kg_per_week)
        self.allowed_amounts |= {q.price_per_kg, q.weekly_total, q.four_week_total, q.delivery_per_week}
        if q.next_tier:
            self.allowed_amounts.add(round(q.next_tier["price_per_kg"], 2))
        return q.as_dict(), {"product": q.product_name, "kg_per_week": q.kg_per_week,
                             "price_per_kg": q.price_per_kg, "weekly_total": q.weekly_total}

    def _update(self, args: _Update):
        lead = self.lead
        changed = {}
        for field, value in args.model_dump().items():
            if value is None:
                continue
            if isinstance(value, str):
                value = value.strip()[:1000]
                if not value:
                    continue
            if getattr(lead, field) != value:
                setattr(lead, field, value)
                changed[field] = value
        score = rules.score_lead(lead.kg_per_week, lead.start_within_days, lead.intent, lead.business_type)
        previous = lead.score
        lead.score, lead.score_reasons = score.level, json.dumps(score.reasons)
        self.db.commit()
        return ({"score": score.level, "why": score.reasons, "still_to_ask": missing_questions(lead)},
                {"changed": changed, "score": score.level, "previous_score": previous, "why": score.reasons})

    # -- final actions ------------------------------------------------------------------
    def _send_reply(self, args: _Reply):
        self._require_open()
        lead = self.lead
        body = clean_text(args.body)
        first_reply = lead.last_outbound_at is None
        if first_reply and self.mode == "enquiry" and self.settings.booking_url and not args.include_booking_link \
                and lead.status != BOOKED:
            raise ToolError("The first reply to a new lead must offer a call: set include_booking_link and put "
                            f"{BOOKING_PLACEHOLDER} where the link should go.")
        if args.include_booking_link and not self.settings.booking_url:
            body = body.replace(BOOKING_PLACEHOLDER, "").replace("  ", " ")
        if BOOKING_PLACEHOLDER in body and not args.include_booking_link:
            raise ToolError(f"The reply contains {BOOKING_PLACEHOLDER} but include_booking_link is false.")
        if self.mode == "enquiry":
            missing = missing_questions(lead)
            asked = asked_topics(body) & set(args.questions_asked)
            not_asked = [m for m in missing if m not in asked]
            if not_asked:
                words = {"volume": "how many kg a week", "roast_grind": "which roast and whole bean or ground",
                         "start_date": "when they want to start"}
                raise ToolError("The lead has not told us " + "; ".join(words[m] for m in not_asked)
                                + ". Ask about each in its own short question ending in '?', and list it in "
                                "questions_asked.")
        self._check_text(body, what="reply")
        if args.include_booking_link and self.settings.booking_url:
            body = self._insert_booking_link(body)
            lead.booking_link_sent = 1
        kind = "followup" if self.mode == "followup" else "answer"
        self.sent_message = self._send(body, kind)
        if lead.status not in (BOOKED, WAITING_APPROVAL):
            lead.status, lead.closed_reason, lead.closed_at = WAITING_ON_LEAD, None, None
        self.db.commit()
        self.final_action = "replied"
        return ({"status": "sent"},
                {"body": body, "booking_link": bool(args.include_booking_link and self.settings.booking_url),
                 "questions": list(args.questions_asked), "followup_n": self.followup_n, "mode": self.mode})

    def _request_offer(self, args: _Offer):
        self._require_open()
        lead = self.lead
        pending = self.db.scalar(select(QuoteApproval).where(QuoteApproval.lead_id == lead.id,
                                                             QuoteApproval.status == "pending"))
        if pending:
            raise ToolError("An offer for this lead is already waiting for a person in Slack. Reply without "
                            "mentioning numbers, or escalate_to_human.")
        offer = rules.check_offer(args.product_id, args.kg_per_week, args.discount_pct, args.offer_price_per_kg)
        holding = clean_text(args.holding_reply)
        approved_reply = clean_text(args.reply_if_approved)
        self._check_text(holding, what="holding reply")
        offer_amounts = _offer_amounts(offer.offer_price_per_kg, offer.kg_per_week, offer.list_price_per_kg)
        self._check_text(approved_reply, what="offer reply", extra_amounts=offer_amounts,
                         allow_percent=offer.discount_pct)
        if not any(abs(a - offer.offer_price_per_kg) < 0.005 for a in amounts_in(approved_reply)) and \
                not (args.discount_pct is not None and _PERCENT.search(approved_reply)):
            raise ToolError(f"The offer reply must state the offer: ${offer.offer_price_per_kg:.2f}/kg"
                            + (f" ({offer.discount_pct:g}% off)" if args.discount_pct is not None else "") + ".")
        approval = QuoteApproval(
            lead_id=lead.id, kind="discount" if args.discount_pct is not None else "custom_price",
            product_id=offer.product_id, kg_per_week=offer.kg_per_week, list_price_per_kg=offer.list_price_per_kg,
            offer_price_per_kg=offer.offer_price_per_kg, discount_pct=offer.discount_pct, reason=args.reason,
            reply_if_approved=approved_reply, status="pending", created_at=utcnow(),
        )
        self.db.add(approval)
        lead.status = WAITING_APPROVAL
        self.db.commit()
        approval.slack_ts = self.services.notifier.post_approval(approval.id, offer_text(lead, approval), kind="quote")
        self.db.commit()
        self.sent_message = self._send(holding, "holding")
        self.final_action = "approval_requested"
        return ({"status": "awaiting_approval", "approval_id": approval.id},
                {"approval_id": approval.id, "product": offer.product_name, "discount_pct": offer.discount_pct,
                 "offer_price_per_kg": offer.offer_price_per_kg, "kg_per_week": offer.kg_per_week,
                 "holding_reply": holding, "reason": args.reason})

    def _escalate(self, args: _Escalate):
        self._require_open()
        lead = self.lead
        self.services.notifier.post_escalation(
            f"*Lead needs a person*: {slack_escape(lead.title)}\n"
            f"From: {slack_escape(lead.contact_name)} <{lead.email}>\nWhy: {slack_escape(args.reason)}\n"
            f"{slack_escape(args.summary)}\n{gmail_link(lead)}")
        lead.status = WITH_PERSON
        self.db.commit()
        self.final_action = "escalated"
        return {"status": "escalated"}, {"reason": args.reason, "summary": args.summary}

    def _not_a_lead(self, args: _NotALead):
        self._require_open()
        lead = self.lead
        lead.status, lead.closed_reason, lead.closed_at = CLOSED, "not_a_lead", utcnow()
        self.db.commit()
        self.final_action = "not_a_lead"
        return {"status": "closed"}, {"reason": args.reason}


def _offer_amounts(price: float, kg: float, list_price: float) -> set[float]:
    return {round(price, 2), round(price * kg, 2), round(price * kg * 4, 2), round(list_price, 2),
            round(list_price * kg, 2), round(list_price * kg * 4, 2)}


def offer_text(lead: Lead, a: QuoteApproval) -> str:
    """The Slack approval message: what is offered, against the list price, and that the rules passed."""
    product = catalog.product(a.product_id)
    what = (f"{a.discount_pct:g}% off {product['name']}" if a.kind == "discount"
            else f"Custom price on {product['name']}")
    weekly_list, weekly_offer = round(a.list_price_per_kg * a.kg_per_week, 2), round(a.offer_price_per_kg * a.kg_per_week, 2)
    who = lead.business_name or lead.contact_name or lead.email
    lines = [
        f"*Offer to approve: {what}* for {slack_escape(who)}",
        f"From: {slack_escape(lead.contact_name)} <{lead.email}> · score *{lead.score}*",
        "",
        f"• List price at {a.kg_per_week:g} kg a week: ${a.list_price_per_kg:.2f}/kg (${weekly_list:,.2f} a week)",
        f"• Offer: *${a.offer_price_per_kg:.2f}/kg* (${weekly_offer:,.2f} a week, saves "
        f"${weekly_list - weekly_offer:,.2f} a week)",
        f"• Rules checked: at most {catalog.catalog()['discount_rules']['max_discount_pct']:g}% off, "
        f"{catalog.catalog()['discount_rules']['min_kg_per_week_for_discount']:g} kg a week or more, "
        "above the floor price",
        "",
        f"*Why:* {slack_escape(a.reason)}",
        "Nothing is offered until someone clicks Approve.",
    ]
    return "\n".join(lines)


def gmail_link(lead: Lead) -> str:
    return f"<https://mail.google.com/mail/u/0/#all/{lead.thread_id}|Open the thread in Gmail>"


def _aware(dt):
    from datetime import timezone

    return dt if dt is None or dt.tzinfo else dt.replace(tzinfo=timezone.utc)
