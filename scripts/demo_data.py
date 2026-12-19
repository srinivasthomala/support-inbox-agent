"""Build a local demo database for both agents by running the real pipelines.

    venv/Scripts/python scripts/demo_data.py            # writes demo.db
    DATABASE_URL=sqlite:///./demo.db DASHBOARD_PASSWORD=<pick one> venv/Scripts/uvicorn app.main:app

Nothing here touches Gmail, Slack, Sheets or the Claude API. The emails go
through the same code the live agents run (routing, guards, rules, the
scheduler, Slack approvals, the booking webhook), with fake Gmail, Slack and
Sheets and *scripted* model answers in place of Claude. The clock is moved
through December so the follow-ups come due on their own.

All names and addresses are made up (@example.com). The client home shows the
agents as running for 5 minutes after this script ends (it writes a heartbeat),
so take screenshots right after running it.
"""
import argparse
import itertools
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

parser = argparse.ArgumentParser()
parser.add_argument("--db", default="demo.db")
args = parser.parse_args()
db_path = Path(args.db)
if db_path.exists():
    db_path.unlink()

import os  # noqa: E402

os.environ["DATABASE_URL"] = f"sqlite:///./{db_path.as_posix()}"
os.environ["BOOKING_URL"] = os.environ.get("DEMO_BOOKING_URL", "https://cal.com/brewline/wholesale-call")
os.environ["POLLER_ENABLED"] = "false"

import app.agent.loop as loop  # noqa: E402
import app.pipeline as support_pipeline  # noqa: E402
from app import clock, home  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import init_db, session  # noqa: E402
from app.integrations.base import Email, fake_services  # noqa: E402
from app.leads import approvals as lead_approvals  # noqa: E402
from app.leads import rules  # noqa: E402
from app.leads.booking import handle_booking  # noqa: E402
from app.leads.catalog import quote  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.leads.models import Job, QuoteApproval  # noqa: E402
from app.leads.pipeline import process_lead_email  # noqa: E402
from app.leads.scheduler import run_due_jobs  # noqa: E402
from app.leads.services import fake_lead_services  # noqa: E402
from app.mailroom import process_mail  # noqa: E402
from app.store import seed  # noqa: E402

random.seed(7)
get_settings.cache_clear()
s = get_settings()
ALIAS = "brewline.support+wholesale@gmail.com"
SIG = s.leads_signature

# Durations follow the (frozen) demo clock, so "first reply in 14 s" is what the run took.
support_pipeline.time = SimpleNamespace(monotonic=clock.monotonic)
loop.run_agent.__kwdefaults__["clock"] = clock.monotonic


# --- a scripted stand-in for Claude -------------------------------------------------------
_ids = itertools.count(1)


def call(name, inp):
    return SimpleNamespace(type="tool_use", id=f"tu_{next(_ids)}", name=name, input=inp)


def step(*calls):
    return SimpleNamespace(stop_reason="tool_use", content=list(calls),
                           usage=SimpleNamespace(input_tokens=random.randint(2600, 5200),
                                                 output_tokens=random.randint(120, 520)))


def done():
    return SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="Done.")],
                           usage=SimpleNamespace(input_tokens=random.randint(3000, 5600), output_tokens=random.randint(8, 30)))


class ScriptedClaude:
    """Answers each run from a queue keyed by a name that appears in the run's first message."""

    def __init__(self):
        self.queues: dict[str, list] = {}
        self.messages = self

    def add(self, key, *responses):
        self.queues.setdefault(key, []).extend(responses)

    def create(self, **kwargs):
        clock.travel(timedelta(seconds=random.uniform(2.5, 6.5)))  # the time a real call takes
        first = kwargs["messages"][0]["content"]
        for key, queue in self.queues.items():
            if key in first and queue:
                return queue.pop(0)
        raise AssertionError(f"no scripted answer for: {first[:120]}")


claude = ScriptedClaude()
support = fake_services()
support.inbox.address = "brewline.support@gmail.com"
leads = fake_lead_services(support.inbox)
_n = itertools.count(1)


def email(sender, name, subject, body, thread=None, to=ALIAS, headers=None):
    n = next(_n)
    return Email(message_id=f"demo-{n}", thread_id=thread or f"demo-thread-{n}", sender_email=sender,
                 sender_name=name, subject=subject, body=body, received_at=clock.now(),
                 rfc822_id=f"<demo-{n}@example.com>", headers={"to": to, **(headers or {})})


def at(day, hh, mm=0):
    """Move the clock to the next event, running each job the scheduler owes on the way
    at its own due time (plus one 30-second poll), as the real scheduler would."""
    target = datetime(2026, 12, day, hh, mm, tzinfo=timezone.utc)
    db = session()
    try:
        for _ in range(200):  # a job that keeps failing must not loop forever
            due = db.scalar(select(Job.due_at).where(Job.status == "pending").order_by(Job.due_at).limit(1))
            if due is None:
                break
            due = due if due.tzinfo else due.replace(tzinfo=timezone.utc)
            if due > target:
                break
            clock.freeze(max(due + timedelta(seconds=30), clock.now()))
            run_due_jobs(db, leads, claude, s)
        clock.freeze(target)
    finally:
        db.close()


def deliver(e):
    support.inbox.pending.append(e)
    db = session()
    try:
        process_mail(db, support, leads, claude, s, own_address=support.inbox.address)
    finally:
        db.close()


def lead_update(**kw):
    base = {k: None for k in ("headline", "contact_name", "business_name", "business_type", "location",
                              "kg_per_week", "coffees", "roast", "grind", "start_date", "start_within_days",
                              "intent", "notes")}
    return {**base, **kw}


def reply(body, link=True, questions=()):
    return call("send_reply", {"body": body, "include_booking_link": link, "questions_asked": list(questions)})


def money(x):
    return f"${x:,.2f}"


def thread_of(name):
    db = session()
    from app.leads.models import Lead

    lead = db.query(Lead).filter(Lead.contact_name == name).one()
    db.close()
    return lead.thread_id


def offer_reply(first, product_id, kg, pct, extra=""):
    o = rules.check_offer(product_id, kg, pct, None)
    return (o, f"Hi {first},\n\nGood news: the team has approved {pct:g}% off {o.product_name} for your standing "
               f"order, so {money(o.offer_price_per_kg)}/kg instead of {money(o.list_price_per_kg)}/kg, which is "
               f"{money(o.weekly_offer)} a week at {kg:g} kg.{extra} Just reply to confirm and I'll set up the first "
               f"roast.\n\n{SIG}")


def decide_offer(name, approve):
    db = session()
    from app.leads.models import Lead

    lead = db.query(Lead).filter(Lead.contact_name == name).one()
    a = db.query(QuoteApproval).filter(QuoteApproval.lead_id == lead.id, QuoteApproval.status == "pending").one()
    lead_approvals.decide(db, a.id, approve, "demo-approver", leads, s)
    db.close()


def book(addr, day, hh):
    db = session()
    handle_booking(db, {"triggerEvent": "BOOKING_CREATED", "payload": {
        "startTime": f"2026-12-{day:02d}T{hh:02d}:00:00Z", "attendees": [{"email": addr}]}}, leads, s)
    db.close()


# --- set up --------------------------------------------------------------------------------
clock.freeze(datetime(2026, 12, 1, 8, 0, tzinfo=timezone.utc))
init_db()
_db = session()
seed(_db, demo_emails="")
_db.close()

# Dec 2 · Agent 1: where is my order
at(2, 9, 10)
claude.add("maya.demo@example.com",
           step(call("lookup_orders", {"order_id": "BRW-1042"})),
           step(call("send_reply", {"category": "order_status", "order_id": "BRW-1042", "body":
                "Hi Maya,\n\nYour order BRW-1042 shipped with UPS and is on its way. Tracking number: "
                "1Z999AA10123456784. Standard delivery takes 3-5 business days after dispatch.\n\nBrewline Support"})),
           done())
deliver(email("maya.demo@example.com", "Maya Patel", "Where's my order?", "Hi, any news on order BRW-1042?",
              to="brewline.support@gmail.com"))

# Dec 3 · Lead: Harbor Bistro, 8 kg, goes quiet -> two follow-ups -> closed
at(3, 14, 5)
q = quote("house-espresso", 8)
claude.add("Marco Bellini",
           step(call("get_wholesale_catalog", {}), call("quote_price", {"product_id": "house-espresso", "kg_per_week": 8})),
           step(call("update_lead", lead_update(headline="Espresso beans for Harbor Bistro", contact_name="Marco Bellini",
                                                business_name="Harbor Bistro", business_type="restaurant",
                                                location="Seattle, WA", kg_per_week=8, coffees="House Espresso",
                                                intent="evaluating"))),
           step(reply(f"Hi Marco,\n\nThanks for getting in touch. For about 8 kg a week, our House Espresso is "
                      f"{money(q.price_per_kg)}/kg, so {money(q.weekly_total)} a week, plus a flat {money(q.delivery_per_week)} "
                      f"delivery. At 10 kg a week it drops to $21.50/kg with free delivery.\n\nWould you want it whole "
                      f"bean or ground, and when are you hoping to switch?\n\nIf a quick call is easier: [booking link]"
                      f"\n\n{SIG}", questions=["roast_grind", "start_date"])),
           done(),
           # follow-up 1 (Dec 5) and follow-up 2 (Dec 8)
           step(reply(f"Hi Marco,\n\nJust following up on House Espresso for Harbor Bistro. We can also send a free "
                      f"sample box (250 g of up to 3 coffees) so your team can taste it first.\n\nHappy to chat: "
                      f"[booking link]\n\n{SIG}")), done(),
           step(reply(f"Hi Marco,\n\nOne last check-in from me. If the timing isn't right, no problem at all; just "
                      f"reply whenever you're ready.\n\n[booking link]\n\n{SIG}")), done())
deliver(email("marco.demo@example.com", "Marco Bellini", "Coffee for our restaurant",
              "Hello, we're Harbor Bistro in Seattle and use about 8 kg of espresso beans a week. What would "
              "wholesale pricing look like?"))

# Dec 4 · Agent 1: refund outside the window, declined kindly
at(4, 11, 30)
claude.add("sam.demo@example.com",
           step(call("lookup_orders", {"order_id": "BRW-0911"}), call("get_policy", {"topic": "returns_refunds"})),
           step(call("send_reply", {"category": "refund_request", "order_id": "BRW-0911", "body":
                "Hi Sam,\n\nThanks for reaching out. Order BRW-0911 was delivered more than 30 days ago, so it's "
                "outside our refund window. Unopened items can be returned within 30 days of delivery.\n\nIf "
                "something was wrong with the coffee, reply and tell us more.\n\nBrewline Support"})),
           done())
deliver(email("sam.demo@example.com", "Sam Okafor", "Refund please", "I'd like a refund for BRW-0911.",
              to="brewline.support@gmail.com"))

# Dec 5 · Lead: Juniper Deli, 14 kg, asks for a discount -> approved -> books a call
at(5, 10, 30)
q = quote("house-espresso", 14)
claude.add("Priya Shah",
           step(call("get_wholesale_catalog", {}), call("quote_price", {"product_id": "house-espresso", "kg_per_week": 14})),
           step(call("update_lead", lead_update(headline="Standing order for Juniper Deli", contact_name="Priya Shah",
                                                business_name="Juniper Deli", business_type="cafe", location="Austin, TX",
                                                kg_per_week=14, coffees="House Espresso", grind="whole bean",
                                                intent="evaluating"))),
           step(reply(f"Hi Priya,\n\nLovely to hear from you. At 14 kg a week, House Espresso is "
                      f"{money(q.price_per_kg)}/kg, so {money(q.weekly_total)} a week, with free delivery. We roast on "
                      f"Monday and Thursday and ship the next day.\n\nWhen would you like to start?\n\nIf it helps to "
                      f"talk it through: [booking link]\n\n{SIG}", questions=["start_date"])),
           done())
deliver(email("priya.demo@example.com", "Priya Shah", "Wholesale enquiry",
              "Hi, Juniper Deli here (Austin). We'd like a standing order of about 14 kg a week of a chocolatey "
              "espresso, whole bean. Prices?"))
at(5, 16, 0)
o, approved_text = offer_reply("Priya", "house-espresso", 14, 5)
claude.add("Priya Shah",
           step(call("update_lead", lead_update(start_date="early January", start_within_days=24,
                                                intent="ready_to_order"))),
           step(call("request_offer_approval", {
               "product_id": "house-espresso", "kg_per_week": 14, "discount_pct": 5, "offer_price_per_kg": None,
               "reason": "Ready to order 14 kg a week from early January; asked for a better price on a standing order",
               "holding_reply": f"Hi Priya,\n\nThanks, early January works well. Let me check what we can do on price "
                                f"for a standing order and I'll come back to you shortly.\n\n{SIG}",
               "reply_if_approved": approved_text})),
           done())
deliver(email("priya.demo@example.com", "Priya Shah", "Re: Wholesale enquiry",
              "Great. We'd start early January. Is there any flexibility on price for a standing weekly order?",
              thread=thread_of("Priya Shah")))
at(5, 16, 38)
decide_offer("Priya Shah", True)
at(6, 9, 50)
book("priya.demo@example.com", 9, 15)

# Dec 7 · Lead: Grindhouse co-working, asks 10% -> a person rejects
at(7, 11, 0)
q = quote("colombia-huila", 10)
claude.add("Dana Kim",
           step(call("get_wholesale_catalog", {}), call("quote_price", {"product_id": "colombia-huila", "kg_per_week": 10})),
           step(call("update_lead", lead_update(headline="Filter coffee for Grindhouse co-working", contact_name="Dana Kim",
                                                business_name="Grindhouse", business_type="office", location="Denver, CO",
                                                kg_per_week=10, coffees="Colombia Huila", grind="filter",
                                                start_date="next month", start_within_days=35))),
           step(reply(f"Hi Dana,\n\nThanks for thinking of us. Colombia Huila works well as filter coffee. At 10 kg a "
                      f"week it's {money(q.price_per_kg)}/kg, so {money(q.weekly_total)} a week, with free delivery, and we "
                      f"grind it for filter at no extra cost.\n\nHappy to answer anything on a quick call: [booking link]"
                      f"\n\n{SIG}", questions=[])),
           done())
deliver(email("dana.demo@example.com", "Dana Kim", "Coffee for our co-working space",
              "We run Grindhouse, a co-working space in Denver. About 10 kg a week of filter coffee, starting next "
              "month. What's your price?"))
at(7, 15, 0)
o, approved_text = offer_reply("Dana", "colombia-huila", 10, 10)
claude.add("Dana Kim",
           step(call("request_offer_approval", {
               "product_id": "colombia-huila", "kg_per_week": 10, "discount_pct": 10, "offer_price_per_kg": None,
               "reason": "Says a competitor quoted 10% less; 10 kg a week, starts next month",
               "holding_reply": f"Hi Dana,\n\nThanks for letting me know. I've asked the team and will get back to "
                                f"you shortly.\n\n{SIG}",
               "reply_if_approved": approved_text})),
           done())
deliver(email("dana.demo@example.com", "Dana Kim", "Re: Coffee for our co-working space",
              "Another roaster quoted us 10% less. Can you match that?", thread=thread_of("Dana Kim")))
at(7, 17, 25)
decide_offer("Dana Kim", False)

# Dec 8 · Agent 1: a newsletter, ignored without calling the model
at(8, 7, 45)
deliver(email("news@coffeetrade.example.com", "Coffee Trade Weekly", "This week in coffee", "Top stories...",
              to="brewline.support@gmail.com", headers={"list-unsubscribe": "<mailto:x@example.com>"}))

# Dec 9 · Lead: Studio Nine, 6 kg -> one follow-up -> books a call
at(9, 13, 20)
q = quote("colombia-huila", 6)
claude.add("Sam Lee",
           step(call("get_wholesale_catalog", {}), call("quote_price", {"product_id": "colombia-huila", "kg_per_week": 6})),
           step(call("update_lead", lead_update(headline="Office coffee for Studio Nine", contact_name="Sam Lee",
                                                business_name="Studio Nine", business_type="office", location="Chicago, IL",
                                                kg_per_week=6, coffees="Colombia Huila"))),
           step(reply(f"Hi Sam,\n\nThanks for reaching out. For an office of your size, Colombia Huila is a crowd "
                      f"pleaser: {money(q.price_per_kg)}/kg at 6 kg a week, so {money(q.weekly_total)} a week plus a flat "
                      f"{money(q.delivery_per_week)} delivery.\n\nDo you brew filter or espresso, and when would you like "
                      f"to start?\n\nOr grab 15 minutes here: [booking link]\n\n{SIG}",
                      questions=["roast_grind", "start_date"])),
           done(),
           step(reply(f"Hi Sam,\n\nQuick follow-up on coffee for Studio Nine. If it helps, we can send a free sample "
                      f"box first so the team can choose.\n\n[booking link]\n\n{SIG}")), done())
deliver(email("sam.lee.demo@example.com", "Sam Lee", "Beans for our studio",
              "Hi! Studio Nine, a design studio in Chicago, 30 people. Maybe 6 kg a week? What do you charge?"))
at(9, 16, 10)
claude.add("subscription",
           step(call("get_policy", {"topic": "subscriptions"})),
           step(call("send_reply", {"category": "subscription", "order_id": None, "body":
                "Hi Ana,\n\nYes, you can pause any time from your account page, as long as it's at least 2 days "
                "before the next roast date. There are no fees.\n\nBrewline Support"})),
           done())
deliver(email("ana.demo@example.com", "Ana Lima", "Pausing my subscription",
              "Can I pause my subscription over the holidays?", to="brewline.support@gmail.com"))

# Dec 11 · Not a lead
at(11, 9, 5)
claude.add("Growth Hackers",
           step(call("mark_not_a_lead", {"reason": "A marketing agency pitching SEO services to Brewline"})), done())
deliver(email("hello@growthhackers.example.com", "Growth Hackers", "Partnership opportunity",
              "We help coffee brands rank #1 on Google. Book a call with our team!"))
at(12, 10, 0)
book("sam.lee.demo@example.com", 15, 16)

# Dec 12 · Agent 1: an upset customer, escalated
at(12, 15, 30)
claude.add("leo.demo@example.com",
           step(call("escalate_to_human", {"category": "complaint", "reason": "Upset about a second late order",
                                           "summary": "Leo says two orders arrived late and is unhappy. Wants a call.",
                                           "order_id": None})), done())
deliver(email("leo.demo@example.com", "Leo Garcia", "Really disappointed",
              "Second late order in a row. I'm thinking of cancelling. Can someone call me?",
              to="brewline.support@gmail.com"))

# Dec 14 · Lead: Maple & Rye, 15 kg, hot -> answers a decaf question -> books
at(14, 8, 45)
q = quote("house-espresso", 15)
claude.add("Lena Fischer",
           step(call("get_wholesale_catalog", {}), call("quote_price", {"product_id": "house-espresso", "kg_per_week": 15})),
           step(call("update_lead", lead_update(headline="Espresso and decaf for Maple & Rye", contact_name="Lena Fischer",
                                                business_name="Maple & Rye", business_type="cafe", location="Portland, OR",
                                                kg_per_week=15, coffees="House Espresso", start_date="January 5",
                                                start_within_days=22, intent="ready_to_order"))),
           step(reply(f"Hi Lena,\n\nCongratulations on the new café! At 15 kg a week, House Espresso is "
                      f"{money(q.price_per_kg)}/kg, so {money(q.weekly_total)} a week, delivered free. We roast Monday "
                      f"and Thursday, so a January 5 start is easy.\n\nWhole bean, or would you like it ground?\n\n"
                      f"Let's set up a quick call: [booking link]\n\n{SIG}", questions=["roast_grind"])),
           done())
deliver(email("lena.demo@example.com", "Lena Fischer", "New café opening in January",
              "Hi, I'm opening Maple & Rye in Portland on January 5. We'll need around 15 kg of espresso a week. "
              "Can you send prices?"))
at(14, 12, 0)
qd = quote("decaf-swiss-water", 3)
claude.add("Lena Fischer",
           step(call("quote_price", {"product_id": "decaf-swiss-water", "kg_per_week": 3})),
           step(call("update_lead", lead_update(grind="whole bean", coffees="House Espresso, Decaf (Swiss Water)"))),
           step(reply(f"Hi Lena,\n\nYes, our Decaf (Swiss Water) from Peru is chemical-free, with milk chocolate and "
                      f"plum notes. It's {money(qd.price_per_kg)}/kg, so {money(qd.weekly_total)} a week for 3 kg. "
                      f"Whole bean is noted for both.\n\n{SIG}", link=False)),
           done())
deliver(email("lena.demo@example.com", "Lena Fischer", "Re: New café opening in January",
              "Whole bean please. Do you also do a decaf? We'd need about 3 kg a week.", thread=thread_of("Lena Fischer")))
at(15, 9, 20)
book("lena.demo@example.com", 17, 17)

# Dec 16 · Lead: Northside Hotel wants exclusivity and credit terms -> a person
at(16, 10, 15)
claude.add("Theo Park",
           step(call("get_wholesale_catalog", {})),
           step(call("update_lead", lead_update(headline="Hotel group: 40 kg a week, exclusive blend", contact_name="Theo Park",
                                                business_name="Northside Hotel", business_type="hotel",
                                                location="Minneapolis, MN", kg_per_week=40, start_date="February",
                                                start_within_days=50, notes="Wants an exclusive blend and 60-day terms"))),
           step(call("escalate_to_human", {
               "reason": "Asks for an exclusive blend and 60-day payment terms, outside the price list",
               "summary": "Northside Hotel (3 properties) wants ~40 kg a week from February, an exclusive house "
                          "blend and net 60 terms. Worth a personal call."})),
           done())
deliver(email("theo.demo@example.com", "Theo Park", "Coffee supplier for our hotels",
              "We run Northside Hotel's three properties. We'd need around 40 kg a week from February, ideally an "
              "exclusive blend, on 60-day terms. Is that something you do?"))

# Dec 17 · Agent 1: product question
at(17, 13, 40)
claude.add("Storing beans",
           step(call("get_policy", {"topic": "products"})),
           step(call("send_reply", {"category": "product_question", "order_id": None, "body":
                "Hi Maya,\n\nKeep beans in an airtight container away from light, and use them within 4 weeks of "
                "roasting. We don't recommend freezing beans you use every day.\n\nBrewline Support"})),
           done())
deliver(email("maya.demo@example.com", "Maya Patel", "Storing beans",
              "What's the best way to store whole beans?", to="brewline.support@gmail.com"))

# Dec 18 · Lead: Corner Café, 12 kg, hot -> asks for a discount -> waiting for a person
at(18, 9, 30)
q = quote("house-espresso", 12)
claude.add("Jo Rivera",
           step(call("get_wholesale_catalog", {}), call("quote_price", {"product_id": "house-espresso", "kg_per_week": 12})),
           step(call("update_lead", lead_update(headline="Wholesale beans for Corner Café", contact_name="Jo Rivera",
                                                business_name="Corner Café", business_type="cafe", location="Boise, ID",
                                                kg_per_week=12, coffees="House Espresso", intent="ready_to_order"))),
           step(reply(f"Hi Jo,\n\nThanks for getting in touch. At about 12 kg a week, our House Espresso is "
                      f"{money(q.price_per_kg)}/kg, so {money(q.weekly_total)} a week with free delivery. It's built for "
                      f"milk drinks: chocolate, toasted nut, low acidity.\n\nDo you grind on site, and when would you like "
                      f"the first delivery?\n\nHappy to talk it through: [booking link]\n\n{SIG}",
                      questions=["roast_grind", "start_date"])),
           done())
deliver(email("jo.demo@example.com", "Jo Rivera", "Wholesale beans for our café",
              "Hi there, we're Corner Café in Boise. We go through about 10 to 12 kg of espresso beans a week. "
              "Could you send wholesale prices?"))
at(19, 10, 5)
o, approved_text = offer_reply("Jo", "house-espresso", 12, 10, extra=" That price holds for your first three months.")
claude.add("Jo Rivera",
           step(call("update_lead", lead_update(grind="whole bean", start_date="after New Year", start_within_days=14))),
           step(call("request_offer_approval", {
               "product_id": "house-espresso", "kg_per_week": 12, "discount_pct": 10, "offer_price_per_kg": None,
               "reason": "First wholesale order, 12 kg a week from early January; asked for an opening discount",
               "holding_reply": f"Hi Jo,\n\nThanks, whole bean and a start after New Year is noted. Let me check what "
                                f"we can do for your first order and I'll be back to you shortly.\n\n{SIG}",
               "reply_if_approved": approved_text})),
           done())
deliver(email("jo.demo@example.com", "Jo Rivera", "Re: Wholesale beans for our café",
              "Whole bean, we grind on site. We'd like to start right after New Year. Any discount on the first "
              "order?", thread=thread_of("Jo Rivera")))

# Dec 19 · Agent 1: a refund waiting for approval
at(19, 11, 20)
claude.add("leo.demo@example.com",
           step(call("lookup_orders", {"order_id": "BRW-1038"}), call("get_policy", {"topic": "returns_refunds"})),
           step(call("request_refund_approval", {
               "order_id": "BRW-1038", "amount": 28.0, "reason": "Ceramic dripper arrived cracked (photo attached)",
               "holding_reply": "Hi Leo,\n\nI'm sorry the dripper arrived cracked. A team member is reviewing your "
                                "$28.00 refund now and you'll hear back shortly.\n\nBrewline Support",
               "reply_if_approved": "Hi Leo,\n\nYour $28.00 refund for the dripper on BRW-1038 is on its way. It "
                                    "takes 5-7 business days to show up.\n\nBrewline Support"})),
           done())
deliver(email("leo.demo@example.com", "Leo Garcia", "Cracked dripper on BRW-1038",
              "The ceramic dripper in BRW-1038 arrived cracked. Photo attached.", to="brewline.support@gmail.com"))

# Dec 19 · Lead: Little Fern, the price guard stops a made-up total, then the right one goes out
at(19, 15, 40)
q = quote("ethiopia-guji", 10)
good = (f"Hi Ravi,\n\nThanks for reaching out. Ethiopia Guji is a beautiful light roast for filter: peach, jasmine, "
        f"bergamot. At 10 kg a week it's {money(q.price_per_kg)}/kg, so {money(q.weekly_total)} a week with free "
        f"delivery.\n\nWhen are you hoping to start?\n\nHappy to chat: [booking link]\n\n{SIG}")
claude.add("Ravi Menon",
           step(call("get_wholesale_catalog", {}), call("quote_price", {"product_id": "ethiopia-guji", "kg_per_week": 10})),
           step(call("update_lead", lead_update(headline="Light roast for Little Fern Café", contact_name="Ravi Menon",
                                                business_name="Little Fern Café", business_type="cafe",
                                                location="Asheville, NC", kg_per_week=10, coffees="Ethiopia Guji",
                                                grind="filter"))),
           step(reply(good.replace(money(q.weekly_total), "about $300.00"), questions=["start_date"])),
           step(reply(good, questions=["start_date"])),
           done())
deliver(email("ravi.demo@example.com", "Ravi Menon", "Light roast for a new café",
              "Hello! Little Fern Café, Asheville. Looking for a light roast for pour-over, around 10 kg a week."))

at(20, 9, 0)
clock.reset()
_db = session()
home.heartbeat(_db, "inbox", ok=True)
home.heartbeat(_db, "scheduler", ok=True)
from app.leads.models import Lead  # noqa: E402
from app.db import ProcessedEmail  # noqa: E402

print(f"Wrote {db_path}: {_db.query(ProcessedEmail).count()} support emails, {_db.query(Lead).count()} leads.")
for lead in _db.query(Lead).order_by(Lead.id):
    print(f"  L-{lead.id} {lead.title[:44]:44} {lead.score:5} {lead.status:17} ${lead.cost_usd:.3f}")
_db.close()
print(json.dumps({"slack_messages": len(leads.notifier.escalations) + len(leads.notifier.approvals),
                  "emails_sent": len(support.inbox.sent)}))
