"""End-to-end behaviour of the lead follow-up agent with fake Gmail, Sheets, Slack and Claude."""
import json
from datetime import datetime, timedelta, timezone

import anthropic
import httpx
import pytest

from app import clock
from app.leads import approvals, rules
from app.leads.models import Job, Lead, LeadEvent, LeadMessage, LeadRun, QuoteApproval
from app.leads.tools import asked_topics, missing_questions
from app.leads.pipeline import is_lead_email, process_lead_email
from app.leads.scheduler import run_due_jobs
from app.leads.services import fake_lead_services
from app.mailroom import process_mail
from app.config import Settings
from app.integrations.base import FakeInbox, fake_services
from tests.conftest import FakeClient, make_email, reply, text, tool_use

ALIAS = "brewline.support+wholesale@gmail.com"
BOOKING = "https://cal.com/brewline/wholesale-call"
START = datetime(2026, 12, 14, 15, 0, tzinfo=timezone.utc)

UPDATE = {
    "headline": "Wholesale beans for Corner Café", "contact_name": "Jo Rivera", "business_name": "Corner Café",
    "business_type": "cafe", "location": "Portland, OR", "kg_per_week": 12, "coffees": "House Espresso",
    "roast": None, "grind": "whole bean", "start_date": "early January", "start_within_days": 20,
    "intent": "ready_to_order", "notes": None,
}
EMPTY_UPDATE = {k: None for k in UPDATE}

REPLY_BODY = (
    "Hi Jo,\n\nThanks for reaching out. At 12 kg a week, House Espresso is $21.50/kg, so $258.00 a week, "
    "with free delivery. We roast Monday and Thursday.\n\nCould you tell me which roast suits your menu, "
    "and when you'd like the first delivery?\n\nHappy to talk it through: [booking link]\n\nBrewline Wholesale"
)


@pytest.fixture
def s():
    return Settings(anthropic_api_key="test", booking_url=BOOKING, _env_file=None)


@pytest.fixture
def svc():
    inbox = FakeInbox()
    inbox.address = "brewline.support@gmail.com"
    return fake_lead_services(inbox)


@pytest.fixture(autouse=True)
def frozen():
    clock.freeze(START)


def enquiry(body="Hi! We're Corner Café in Portland. We go through about 12 kg of espresso beans a week. "
                 "What are your wholesale prices?", **kw):
    kw.setdefault("sender", "jo.demo@example.com")
    kw.setdefault("name", "Jo Rivera")
    kw.setdefault("subject", "Wholesale beans for our café")
    kw.setdefault("headers", {"to": ALIAS})
    return make_email(body=body, **kw)


def happy_path(body=REPLY_BODY):
    return [
        reply("tool_use", tool_use("get_wholesale_catalog", {}, id="a"),
              tool_use("quote_price", {"product_id": "house-espresso", "kg_per_week": 12}, id="b")),
        reply("tool_use", tool_use("update_lead", UPDATE)),
        reply("tool_use", tool_use("send_reply", {"body": body, "include_booking_link": True,
                                                  "questions_asked": ["roast_grind", "start_date"]})),
        reply("end_turn", text("Done")),
    ]


def run_enquiry(db, svc, s, email=None, responses=None):
    client = FakeClient(*(responses or happy_path()))
    lead = process_lead_email(db, email or enquiry(), svc, client, s, own_address="brewline.support@gmail.com")
    return lead, client


def events(db, lead):
    return [e.code for e in db.query(LeadEvent).filter_by(lead_id=lead.id).order_by(LeadEvent.id)]


# --- routing ---------------------------------------------------------------------------
def test_routing_by_alias_and_by_thread(db, s):
    assert is_lead_email(db, enquiry(), s)
    assert is_lead_email(db, enquiry(headers={"delivered-to": ALIAS}), s)
    assert not is_lead_email(db, make_email(headers={"to": "brewline.support@gmail.com"}), s)
    db.add(Lead(thread_id="known", email="x@example.com", created_at=START))
    db.commit()
    # A reply in a lead's thread goes to the lead agent even when sent to the plain address.
    assert is_lead_email(db, make_email(thread_id="known", headers={"to": "brewline.support@gmail.com"}), s)
    assert not is_lead_email(db, enquiry(), Settings(leads_inbox_tag="", _env_file=None))


def test_mailroom_sends_each_email_to_the_right_agent(db, s):
    support_email = make_email()
    lead_email = enquiry()
    support = fake_services([support_email, lead_email])
    leads = fake_lead_services(support.inbox)
    client = FakeClient(
        reply("tool_use", tool_use("lookup_orders", {"order_id": "BRW-1042"})),
        reply("tool_use", tool_use("send_reply", {"category": "order_status", "order_id": "BRW-1042",
                                                  "body": "Hi Maya, it shipped with UPS. Brewline Support"})),
        reply("end_turn", text("ok")),
        *happy_path(),
    )
    handled = process_mail(db, support, leads, client, s)
    assert handled == {"support": 1, "leads": 1}
    assert {m["to"] for m in support.inbox.sent} == {"maya.demo@example.com", "jo.demo@example.com"}


# --- the happy path ---------------------------------------------------------------------
def test_enquiry_gets_priced_reply_booking_link_score_sheet_and_followup(db, svc, s):
    lead, client = run_enquiry(db, svc, s)
    assert lead.status == "waiting_on_lead" and lead.score == "hot"
    assert lead.business_name == "Corner Café" and lead.kg_per_week == 12
    sent = svc.inbox.sent[0]
    assert sent["to"] == "jo.demo@example.com" and sent["thread_id"] == lead.thread_id
    assert sent["subject"] == "Re: Wholesale beans for our café"
    assert sent["reply_to"] == ALIAS  # their next reply comes back to the wholesale alias
    assert BOOKING in sent["body"] and "[booking link]" not in sent["body"]
    # The model saw real prices from the price list.
    quote = json.loads(client.requests[1]["messages"][-1]["content"][1]["content"])
    assert quote["price_per_kg"] == 21.5 and quote["weekly_total"] == 258.0
    # Sheet row, hot alert, a follow-up 2 days out.
    row = svc.sheet.rows[f"L-{lead.id}"]
    assert "Corner Café" in row and "hot" in row and "12" in row
    assert any("Hot lead" in m and "Corner Café" in m for m in svc.notifier.escalations)
    job = db.query(Job).one()
    assert job.kind == "followup" and job.n == 1
    assert job.due_at.replace(tzinfo=timezone.utc) == START + timedelta(days=2)
    # Cost and steps recorded.
    run = db.query(LeadRun).one()
    assert run.final_action == "replied" and run.cost_usd > 0 and lead.cost_usd == run.cost_usd
    assert events(db, lead) == ["inbound", "get_wholesale_catalog", "quote_price", "update_lead", "send_reply",
                                "sheet_updated", "hot_alert", "followup_scheduled"]
    assert svc.inbox.processed == [lead.thread_id.replace("t", "m")]


def test_score_rules():
    assert rules.score_lead(12, 20, None, "cafe").level == "hot"
    assert rules.score_lead(30, None, None, None).level == "hot"
    assert rules.score_lead(12, 90, "evaluating", "cafe").level == "warm"
    assert rules.score_lead(6, 10, "ready_to_order", "cafe").level == "warm"
    assert rules.score_lead(3, 5, "ready_to_order", "cafe").level == "cold"
    assert rules.score_lead(None, None, None, None).level == "cold"
    assert rules.score_lead(40, 5, "just_browsing", "cafe").level == "cold"


# --- guards on what can be emailed -----------------------------------------------------------
@pytest.mark.parametrize("bad, expect", [
    (REPLY_BODY.replace("$258.00", "$240.00"), "$240.00, which is not on the price list"),
    (REPLY_BODY.replace("with free delivery", "and 10% off your first order"), "Percentages and discounts"),
    (REPLY_BODY.replace("[booking link]", "https://evil.example.com/book"), "contains a link"),
])
def test_unchecked_numbers_discounts_and_links_are_blocked(db, svc, s, bad, expect):
    responses = happy_path(bad)
    responses.insert(3, reply("tool_use", tool_use("send_reply", {
        "body": REPLY_BODY, "include_booking_link": True, "questions_asked": ["roast_grind"]})))
    lead, client = run_enquiry(db, svc, s, responses=responses)
    blocked = client.requests[3]["messages"][-1]["content"][0]
    assert blocked["is_error"] and expect in blocked["content"]
    assert len(svc.inbox.sent) == 1 and svc.inbox.sent[0]["body"].count("$") == 2
    bad_event = db.query(LeadEvent).filter_by(lead_id=lead.id, code="send_reply", ok=0).one()
    assert expect in json.loads(bad_event.data)["error"]


def test_first_reply_must_offer_the_call(db, svc, s):
    responses = happy_path()
    responses[2] = reply("tool_use", tool_use("send_reply", {
        "body": REPLY_BODY.replace("[booking link]", "any time"), "include_booking_link": False,
        "questions_asked": []}))
    responses.insert(3, happy_path()[2])
    lead, client = run_enquiry(db, svc, s, responses=responses)
    assert "must offer a call" in client.requests[3]["messages"][-1]["content"][0]["content"]
    assert BOOKING in svc.inbox.sent[0]["body"]


def test_reply_text_loses_em_dashes(db, svc, s):
    lead, _ = run_enquiry(db, svc, s, responses=happy_path(REPLY_BODY.replace("Thanks for reaching out.",
                                                                              "Thanks \u2014 great to hear from you.")))
    assert "\u2014" not in svc.inbox.sent[0]["body"] and "Thanks, great to hear" in svc.inbox.sent[0]["body"]


# --- offers need a person ------------------------------------------------------------------
OFFER = {
    "product_id": "house-espresso", "kg_per_week": 12, "discount_pct": 10, "offer_price_per_kg": None,
    "reason": "First order, 12 kg a week, asked for an opening discount",
    "holding_reply": "Hi Jo, thanks! I've asked the team about an opening price and will confirm shortly. "
                     "Brewline Wholesale",
    "reply_if_approved": "Hi Jo, good news: we can do 10% off House Espresso for your first month, so "
                         "$19.35/kg ($232.20 a week). Brewline Wholesale",
}


def offer_flow(db, svc, s, offer=None):
    lead, _ = run_enquiry(db, svc, s)
    clock.travel(timedelta(hours=3))
    ask = make_email(sender="jo.demo@example.com", name="Jo Rivera", subject="Re: Wholesale beans for our café",
                     body="Sounds great. Any discount on the first order?", thread_id=lead.thread_id)
    client = FakeClient(reply("tool_use", tool_use("request_offer_approval", offer or OFFER)),
                        reply("end_turn", text("ok")))
    process_lead_email(db, ask, svc, client, s)
    db.refresh(lead)
    return lead, client


def test_discount_waits_for_a_person_then_is_sent_once(db, svc, s):
    lead, _ = offer_flow(db, svc, s)
    a = db.query(QuoteApproval).one()
    assert lead.status == "waiting_approval" and a.status == "pending" and a.offer_price_per_kg == 19.35
    assert svc.notifier.approval_kinds == ["quote"]
    slack = svc.notifier.approvals[0][1]
    assert "10% off House Espresso" in slack and "$21.50/kg" in slack and "*$19.35/kg*" in slack
    # Holding reply only; the follow-up is cancelled while we owe them an answer.
    assert len(svc.inbox.sent) == 2 and "19.35" not in svc.inbox.sent[1]["body"]
    assert db.query(Job).filter_by(status="pending").count() == 0

    clock.travel(timedelta(minutes=7))
    result = approvals.decide(db, a.id, True, "owner", svc, s)
    assert "Approved" in result
    assert len(svc.inbox.sent) == 3 and "$19.35/kg" in svc.inbox.sent[2]["body"]
    db.refresh(lead)
    assert lead.status == "waiting_on_lead"
    assert db.query(Job).filter_by(status="pending", kind="followup").count() == 1
    assert "Already approved" in approvals.decide(db, a.id, True, "owner", svc, s)  # double click
    assert len(svc.inbox.sent) == 3
    person = db.query(LeadEvent).filter_by(lead_id=lead.id, actor="person").one()
    assert json.loads(person.data)["decision"] == "approved"


def test_rejected_offer_sends_nothing_and_hands_over(db, svc, s):
    lead, _ = offer_flow(db, svc, s)
    a = db.query(QuoteApproval).one()
    approvals.decide(db, a.id, False, "owner", svc, s)
    db.refresh(lead)
    assert lead.status == "with_person" and len(svc.inbox.sent) == 2
    assert "Rejected" in svc.notifier.updates[-1][1]


@pytest.mark.parametrize("change, expect", [
    ({"discount_pct": 20}, "at most 10%"),
    ({"kg_per_week": 6}, "at least 10 kg a week"),
    ({"discount_pct": None, "offer_price_per_kg": 17.0}, "over the 10% limit"),
    ({"discount_pct": 10, "offer_price_per_kg": 19.0}, "not both"),
    ({"holding_reply": "Hi Jo, we can probably do 10% off. Brewline Wholesale"}, "Percentages"),
    ({"reply_if_approved": "Hi Jo, we can do 10% off, so $18.00/kg. Brewline Wholesale"}, "$18.00"),
])
def test_offer_rules_are_enforced_in_code(db, svc, s, change, expect):
    lead, client = offer_flow(db, svc, s, {**OFFER, **change})
    result = client.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] and expect in result["content"]
    assert db.query(QuoteApproval).count() == 0 and svc.notifier.approvals == []


def test_approval_rechecks_rules_at_click_time(db, svc, s, monkeypatch):
    lead, _ = offer_flow(db, svc, s)
    a = db.query(QuoteApproval).one()
    monkeypatch.setitem(rules.catalog.catalog()["discount_rules"], "max_discount_pct", 5)
    msg = approvals.decide(db, a.id, True, "owner", svc, s)
    assert "no longer passes" in msg and len(svc.inbox.sent) == 2
    db.refresh(lead)
    assert lead.status == "with_person"


# --- follow-ups survive restarts ------------------------------------------------------------
def followup_reply(n):
    body = (f"Hi Jo, just following up on House Espresso at $21.50/kg. Happy to send samples. "
            f"[booking link]\n\nBrewline Wholesale") if n == 1 else (
        "Hi Jo, last check-in from me. No pressure at all. [booking link]\n\nBrewline Wholesale")
    return [reply("tool_use", tool_use("send_reply", {"body": body, "include_booking_link": True,
                                                      "questions_asked": []})),
            reply("end_turn", text("ok"))]


def test_two_followups_then_closed_across_restarts(db, svc, s):
    lead, _ = run_enquiry(db, svc, s)
    lead_id = lead.id
    assert run_due_jobs(db, svc, FakeClient(), s) == 0  # nothing due yet
    clock.travel(timedelta(days=2, minutes=1))
    db.expunge_all()  # simulate a restart: nothing in memory, only the database
    assert run_due_jobs(db, svc, FakeClient(*followup_reply(1)), s) == 1
    lead = db.get(Lead, lead_id)
    assert lead.followups_sent == 1 and "following up" in svc.inbox.sent[-1]["body"]
    assert svc.inbox.sent[-1]["thread_id"] == lead.thread_id
    clock.travel(timedelta(days=3, minutes=1))
    assert run_due_jobs(db, svc, FakeClient(*followup_reply(2)), s) == 1
    assert "last check-in" in svc.inbox.sent[-1]["body"]
    clock.travel(timedelta(days=4, minutes=1))
    assert run_due_jobs(db, svc, FakeClient(), s) == 1
    db.refresh(lead)
    assert lead.status == "closed" and lead.closed_reason == "no_reply" and lead.followups_total == 2
    assert len(svc.inbox.sent) == 3
    assert svc.sheet.rows[f"L-{lead.id}"][14] == "Closed, no reply"
    assert run_due_jobs(db, svc, FakeClient(), s) == 0  # nothing left


def test_a_reply_cancels_the_followup(db, svc, s):
    lead, _ = run_enquiry(db, svc, s)
    clock.travel(timedelta(days=1))
    answer = make_email(sender="jo.demo@example.com", name="Jo Rivera", subject="Re: Wholesale beans for our café",
                        body="Medium-dark, whole bean, starting January 5.", thread_id=lead.thread_id)
    process_lead_email(db, answer, svc, FakeClient(
        reply("tool_use", tool_use("update_lead", {**EMPTY_UPDATE, "roast": "medium-dark"})),
        reply("tool_use", tool_use("send_reply", {"body": "Hi Jo, perfect, noted. Brewline Wholesale",
                                                  "include_booking_link": False, "questions_asked": []})),
        reply("end_turn", text("ok"))), s)
    jobs = db.query(Job).order_by(Job.id).all()
    assert [j.status for j in jobs] == ["cancelled", "pending"]  # old one cancelled, a new one from the new reply
    clock.travel(timedelta(days=1, hours=1))  # the first follow-up's old due time passes
    assert run_due_jobs(db, svc, FakeClient(), s) == 0


def test_followup_falls_back_to_plain_wording_when_the_model_is_down(db, svc, s):
    lead, _ = run_enquiry(db, svc, s)
    clock.travel(timedelta(days=2, minutes=1))
    down = anthropic.APIConnectionError(request=httpx.Request("POST", "https://api.anthropic.com"))
    assert run_due_jobs(db, svc, FakeClient(down), s) == 1
    body = svc.inbox.sent[-1]["body"]
    assert "Just checking you saw my note" in body and BOOKING in body and "$" not in body
    assert "followup_fallback" in events(db, lead)


def test_stuck_job_is_never_retried_and_a_person_is_told(db, svc, s):
    lead, _ = run_enquiry(db, svc, s)
    job = db.query(Job).one()
    job.status, job.started_at = "running", START
    db.commit()
    clock.travel(timedelta(days=2))
    run_due_jobs(db, svc, FakeClient(), s)
    db.refresh(job)
    assert job.status == "failed" and len(svc.inbox.sent) == 1
    assert any("interrupted" in m for m in svc.notifier.escalations)


def test_failing_job_retries_then_alerts(db, svc, s, monkeypatch):
    lead, _ = run_enquiry(db, svc, s)
    import app.leads.scheduler as sched

    monkeypatch.setattr(sched, "run_followup", lambda *a: (_ for _ in ()).throw(RuntimeError("gmail down")))
    clock.travel(timedelta(days=2, minutes=1))
    for _ in range(3):
        run_due_jobs(db, svc, FakeClient(), s)
        clock.travel(timedelta(minutes=20))
    job = db.query(Job).one()
    assert job.status == "failed" and job.attempts == 3
    assert any("failed 3 times" in m for m in svc.notifier.escalations)


# --- safety limits and fail-safes --------------------------------------------------------------
def test_agent_that_does_not_finish_hands_the_lead_to_a_person(db, svc, s):
    lead, _ = run_enquiry(db, svc, s, responses=[reply("end_turn", text("I'm not sure."))])
    assert lead.status == "with_person" and svc.inbox.sent == []
    assert any("Lead agent stopped" in m for m in svc.notifier.escalations)
    assert "agent_failed" in events(db, lead)


def test_cost_limit_stops_the_agent_before_calling_the_model(db, svc, s):
    lead, _ = run_enquiry(db, svc, s)
    lead.cost_usd = s.lead_max_cost_usd
    db.commit()
    again = make_email(sender="jo.demo@example.com", subject="Re: hi", body="Another question", thread_id=lead.thread_id)
    client = FakeClient()  # would raise if called
    process_lead_email(db, again, svc, client, s)
    db.refresh(lead)
    assert lead.status == "with_person" and client.requests == []
    assert any("cost limit" in m for m in svc.notifier.escalations)


def test_email_limit_per_day(db, svc, s):
    lead, _ = run_enquiry(db, svc, s)
    for i in range(s.lead_max_emails_per_day):
        db.add(LeadMessage(lead_id=lead.id, direction="out", message_id=f"x{i}", kind="answer", at=START))
    db.commit()
    process_lead_email(db, make_email(sender="jo.demo@example.com", thread_id=lead.thread_id, body="?"),
                       svc, FakeClient(), s)
    db.refresh(lead)
    assert lead.status == "with_person"


def test_duplicate_email_is_handled_once(db, svc, s):
    email = enquiry()
    run_enquiry(db, svc, s, email=email)
    assert process_lead_email(db, email, svc, FakeClient(), s) is None
    assert len(svc.inbox.sent) == 1


def test_auto_reply_to_the_alias_is_not_answered(db, svc, s):
    lead, client = run_enquiry(db, svc, s, email=enquiry(headers={"to": ALIAS, "auto-submitted": "auto-replied"}),
                               responses=[])
    assert lead.status == "closed" and lead.closed_reason == "not_a_lead" and client.requests == []


def test_reply_on_a_lead_a_person_owns_is_left_for_them(db, svc, s):
    lead, _ = run_enquiry(db, svc, s)
    lead.status = "with_person"
    db.commit()
    process_lead_email(db, make_email(sender="jo.demo@example.com", thread_id=lead.thread_id, body="Hello?"),
                       svc, FakeClient(), s)
    assert len(svc.inbox.sent) == 1
    assert any("a person is handling" in m for m in svc.notifier.escalations)


def test_not_a_lead_is_closed_without_reply(db, svc, s):
    lead, _ = run_enquiry(db, svc, s, email=enquiry(body="We offer SEO services for coffee shops!"), responses=[
        reply("tool_use", tool_use("mark_not_a_lead", {"reason": "Sales pitch to Brewline"})),
        reply("end_turn", text("ok"))])
    assert lead.status == "closed" and lead.closed_reason == "not_a_lead" and svc.inbox.sent == []


def test_untrusted_text_cannot_ping_slack(db, svc, s):
    lead, _ = run_enquiry(db, svc, s, responses=[
        reply("tool_use", tool_use("escalate_to_human", {"reason": "<!channel> urgent", "summary": "<@U123>"})),
        reply("end_turn", text("ok"))])
    assert "<!channel>" not in svc.notifier.escalations[-1] and "&lt;!channel&gt;" in svc.notifier.escalations[-1]


# --- qualifying questions must really be asked -------------------------------------------
LIVE_STYLE_BODY = ("Hi Jo,\n\nAt 12 kg a week, House Espresso is $21.50/kg, so $258.00 a week, with free delivery."
                   "\n\nWant to talk through your menu? Book a short call here: [booking link]\n\nBrewline Wholesale")


def test_asked_topics_reads_only_real_questions():
    assert asked_topics(LIVE_STYLE_BODY) == set()
    assert asked_topics(REPLY_BODY) == {"roast_grind", "start_date"}
    assert asked_topics("We roast on Mondays. When do you open? Whole bean or ground?") == {"start_date", "roast_grind"}
    assert asked_topics("How many kg a week do you go through?") == {"volume"}


def test_a_named_coffee_settles_roast_but_not_grind():
    lead = Lead(kg_per_week=12, coffees="House Espresso", grind=None, start_date="February")
    assert missing_questions(lead) == ["roast_grind"]
    lead.grind = "whole bean"
    assert missing_questions(lead) == []


@pytest.mark.parametrize("first_body, first_asked", [
    (LIVE_STYLE_BODY, []),  # what the live model wrote: only the booking line is a question
    (LIVE_STYLE_BODY, ["roast_grind", "start_date"]),  # claims to ask, but the email doesn't
    (REPLY_BODY.replace("when you'd like the first delivery?", "anything else?"), ["roast_grind", "start_date"]),
])
def test_first_reply_must_ask_about_each_missing_fact(db, svc, s, first_body, first_asked):
    open_facts = {**UPDATE, "grind": None, "start_date": None, "start_within_days": None}
    good = REPLY_BODY.replace("which roast suits your menu", "whether you'd like whole bean or ground")
    responses = [
        happy_path()[0],
        reply("tool_use", tool_use("update_lead", open_facts)),
        reply("tool_use", tool_use("send_reply", {"body": first_body, "include_booking_link": True,
                                                  "questions_asked": first_asked})),
        reply("tool_use", tool_use("send_reply", {"body": good, "include_booking_link": True,
                                                  "questions_asked": ["roast_grind", "start_date"]})),
        reply("end_turn", text("Done")),
    ]
    lead, client = run_enquiry(db, svc, s, responses=responses)
    blocked = client.requests[3]["messages"][-1]["content"][0]
    assert blocked["is_error"]
    if first_body == LIVE_STYLE_BODY:
        assert "whole bean or ground" in blocked["content"] and "when they want to start" in blocked["content"]
    else:
        assert "when they want to start" in blocked["content"] and "whole bean" not in blocked["content"]
    assert len(svc.inbox.sent) == 1 and "whole bean or ground" in svc.inbox.sent[0]["body"]
    assert lead.status == "waiting_on_lead"


def test_no_questions_needed_when_the_lead_gave_everything(db, svc, s):
    body = REPLY_BODY.replace("Could you tell me which roast suits your menu, and when you'd like the first "
                              "delivery?", "We'll have it ready for early January.")
    lead, _ = run_enquiry(db, svc, s, responses=happy_path(body))
    assert lead.status == "waiting_on_lead" and len(svc.inbox.sent) == 1
