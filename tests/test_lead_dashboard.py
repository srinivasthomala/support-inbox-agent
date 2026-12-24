"""Agent 2's dashboard, the client home covering both agents, the request form and the booking webhook."""
import hashlib
import hmac
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

import app.dashboard as dash
import app.home as home
import app.main as main
from app import clock
from app.config import Settings
from app.db import ProcessedEmail, RefundApproval, session, utcnow
from app.leads.models import Job, Lead, LeadEvent, QuoteApproval
from app.leads.services import add_event, fake_lead_services

PASSWORD = "correct horse battery staple"
CAL_SECRET = "cal-secret"


@pytest.fixture
def client(monkeypatch, tmp_path):
    import app.db as dbmod

    s = Settings(dashboard_password=PASSWORD, cal_webhook_secret=CAL_SECRET, booking_url="https://cal.com/x",
                 database_url=f"sqlite:///{tmp_path}/t.db", _env_file=None)
    for mod in (main, dbmod, dash, home):
        monkeypatch.setattr(mod, "get_settings", lambda: s)
    monkeypatch.setattr(dbmod, "_engine", None)
    dash._failures.clear()
    sent = []
    monkeypatch.setattr(home, "request_channels",
                        lambda _s: [("slack", lambda subject, text: sent.append((subject, text)))])
    lead_svc = fake_lead_services()
    monkeypatch.setattr(main, "build_lead_services", lambda inbox=None: lead_svc)
    with TestClient(main.app) as c:
        c.sent, c.lead_svc = sent, lead_svc
        _populate()
        yield c


def _login(c):
    return c.post("/dashboard/login", content=f"password={PASSWORD.replace(' ', '+')}",
                  headers={"Content-Type": "application/x-www-form-urlencoded"}, follow_redirects=False)


def _populate():
    db = session()
    now = utcnow()
    # Agent 1: one routine email and one refund waiting.
    db.add(ProcessedEmail(id=1, message_id="m1", thread_id="t1", sender="john.demo@example.com",
                          subject="Where is my order?", category="order_status", outcome="replied", steps=3,
                          latency_ms=9000, created_at=now - timedelta(hours=2)))
    db.add(ProcessedEmail(id=2, message_id="m2", thread_id="t2", sender="leo.demo@example.com",
                          subject="Cracked dripper", category="refund_request", outcome="approval_requested",
                          steps=3, latency_ms=12000, created_at=now - timedelta(hours=1)))
    db.add(RefundApproval(email_id=2, order_id="BRW-1038", amount=28.0, reason="Cracked", reply_if_approved="ok",
                          status="pending", created_at=now - timedelta(hours=1)))
    # Agent 2: a hot lead with an offer waiting, and a booked one.
    hot = Lead(id=1, thread_id="lt1", email="jo.demo@example.com", contact_name="Jo Rivera",
               subject="Wholesale beans", headline="Wholesale beans for Corner Café <b>", business_name="Corner Café",
               business_type="cafe", kg_per_week=12, score="hot", score_reasons='["About 12 kg a week"]',
               status="waiting_approval", first_reply_seconds=95, runs=2, cost_usd=0.05,
               created_at=now - timedelta(days=1))
    booked = Lead(id=2, thread_id="lt2", email="sam.demo@example.com", contact_name="Sam Lee",
                  subject="Office coffee", headline="Beans for a design studio", score="warm", status="booked",
                  first_reply_seconds=70, runs=1, cost_usd=0.03, created_at=now - timedelta(hours=5))
    db.add_all([hot, booked])
    db.commit()
    add_event(db, 1, "inbound", actor="lead", kind="enquiry", excerpt="We need 12 kg a week <script>x</script>")
    add_event(db, 1, "quote_price", product="House Espresso", kg_per_week=12, price_per_kg=21.5, weekly_total=258.0)
    add_event(db, 1, "send_reply", ok=False, error="The reply quotes $240.00, which is not on the price list")
    add_event(db, 1, "send_reply", body="Hi Jo, $21.50/kg.", booking_link=True, questions=["start_date"], mode="enquiry")
    add_event(db, 1, "request_offer_approval", product="House Espresso", discount_pct=10, offer_price_per_kg=19.35,
              kg_per_week=12, holding_reply="Checking with the team.", reason="Opening order")
    db.add(QuoteApproval(lead_id=1, kind="discount", product_id="house-espresso", kg_per_week=12,
                         list_price_per_kg=21.5, offer_price_per_kg=19.35, discount_pct=10, reason="Opening order",
                         reply_if_approved="10% off", status="pending", created_at=now - timedelta(hours=3)))
    add_event(db, 2, "booked", actor="lead", start=(now + timedelta(days=2)).isoformat())
    # Approved earlier, with an approver name that must never be shown.
    add_event(db, 2, "person_decision", actor="person", decision="approved", body="Offer text")
    db.add(QuoteApproval(lead_id=2, kind="discount", product_id="colombia-huila", kg_per_week=10,
                         list_price_per_kg=25.5, offer_price_per_kg=24.23, discount_pct=5, reason="Loyal",
                         reply_if_approved="5% off", status="approved", decided_by="secret.approver",
                         created_at=now - timedelta(hours=4), decided_at=now - timedelta(hours=3)))
    db.commit()
    home.heartbeat(db, "inbox", ok=True)
    home.heartbeat(db, "scheduler", ok=True)
    db.close()


def test_every_page_needs_login(client):
    for path in ("/dashboard", "/dashboard/leads", "/dashboard/leads/list", "/dashboard/leads/1",
                 "/dashboard/leads/approvals"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/dashboard/login", path
    r = client.post("/dashboard/request-agent", content="description=x", follow_redirects=False,
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303 and r.headers["location"] == "/dashboard/login"


def test_client_home_covers_both_agents_in_order(client):
    _login(client)
    html = client.get("/dashboard").text
    order = ["<em>2</em> agents are running.", "Support inbox", "Open Agent 1", "Lead follow-up", "Open Agent 2",
             "Waiting on you · 2", "Need something?"]
    pos = html.index("<main>")
    for x in order:  # each one appears after the one before
        pos = html.index(x, pos)
    assert "$28.00 refund on BRW-1038" in html and "10% off House Espresso for Corner Café" in html
    assert "Agent 1 · Support inbox" in html and "Agent 2 · Lead follow-up" in html
    assert "with no one stepping in" in html and ("new lead" in html or "new leads" in html) and "booked" in html
    assert "value='fix'" in html and "<details class='ask' id='request'>" in html  # small until opened


def test_home_says_when_an_agent_is_not_running(client):
    db = session()
    home.heartbeat(db, "scheduler", ok=False, error="boom")
    db.close()
    _login(client)
    html = client.get("/dashboard").text
    assert "<em>1</em> of 2 agents is running." in html and "needs attention" in html


def test_lead_detail_shows_steps_person_step_and_no_names(client):
    _login(client)
    html = client.get("/dashboard/leads/1").text
    assert "Wholesale beans for Corner Café &lt;b&gt;" in html  # escaped
    assert "&lt;script&gt;x&lt;/script&gt;" in html and "<script>x" not in html
    assert "Worked out the price: 12 kg a week of House Espresso at $21.50/kg, $258.00 a week" in html
    assert "safety checks stopped it" in html and "$240.00" in html
    assert "Replied in the same thread with wholesale prices, questions about start date and a booking link" in html
    assert "Waiting for a person to click Approve or Reject in Slack. No discount is offered until then." in html
    assert ">Person<" in html and "waiting for your approval" in html and "first reply in 2 min" in html
    other = client.get("/dashboard/leads/2").text
    assert "A person clicked Approve in Slack" in other
    for page in ("/dashboard/leads/2", "/dashboard/leads/approvals", "/dashboard"):
        assert "secret.approver" not in client.get(page).text
    assert client.get("/dashboard/leads/999").status_code == 404


def test_leads_overview_and_list(client):
    _login(client)
    html = client.get("/dashboard/leads").text
    assert "<em>2</em> new leads this month." in html and "1 booked a call" in html
    assert "$0.04" in html  # average AI cost per lead
    listing = client.get("/dashboard/leads/list?status=booked").text
    assert "Beans for a design studio" in listing and "Corner Café &lt;b&gt;" not in listing
    approvals_page = client.get("/dashboard/leads/approvals").text
    assert "1 offer sent, approved by a person." in approvals_page


def test_request_a_new_agent_saves_and_notifies(client):
    _login(client)
    r = client.post("/dashboard/request-agent", follow_redirects=False,
                    content="description=Chase+unpaid+wholesale+invoices+after+14+days+<!channel>&contact=ops%40example.com",
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 303 and "sent=1" in r.headers["location"]
    assert len(client.sent) == 1
    subject, text = client.sent[0]
    assert "New agent request" in subject and "Chase unpaid wholesale invoices" in text
    assert "<!channel>" not in text and "ops@example.com" in text
    db = session()
    req = db.query(home.AgentRequest).one()
    assert req.notified_at is not None and req.channels == "slack"
    assert db.query(Job).filter_by(kind="notify_request").one().status == "done"
    db.close()
    assert "Request sent." in client.get("/dashboard?sent=1").text
    r = client.post("/dashboard/request-agent", content="kind=fix&description=Spanish+emails+go+unanswered",
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    subject, text = client.sent[-1]
    assert subject.startswith("Fix request") and text.startswith("Something isn")


def test_request_is_retried_when_notification_fails(client, monkeypatch):
    monkeypatch.setattr(home, "request_channels", lambda _s: [("slack", lambda *a: (_ for _ in ()).throw(OSError()))])
    _login(client)
    client.post("/dashboard/request-agent", content="description=" + "x" * 30,
                headers={"Content-Type": "application/x-www-form-urlencoded"})
    db = session()
    job = db.query(Job).filter_by(kind="notify_request").one()
    assert job.status == "pending" and job.attempts == 1  # the scheduler will try again
    assert db.query(home.AgentRequest).one().notified_at is None
    db.close()


def test_request_form_rejects_cross_site_posts_and_bad_input(client):
    _login(client)
    r = client.post("/dashboard/request-agent", content="description=" + "x" * 30,
                    headers={"Content-Type": "application/x-www-form-urlencoded", "Origin": "https://evil.example"})
    assert r.status_code == 403
    r = client.post("/dashboard/request-agent", content="description=short", follow_redirects=False,
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert "error=" in r.headers["location"] and client.sent == []


def _cal(body: dict, secret=CAL_SECRET):
    raw = json.dumps(body).encode()
    sig = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return raw, {"x-cal-signature-256": sig, "Content-Type": "application/json"}


def test_booking_webhook_marks_the_lead_booked(client):
    db = session()
    db.add(Job(key="followup:1:x", kind="followup", ref_id=1, n=1, due_at=utcnow() + timedelta(days=1),
               status="pending", created_at=utcnow()))
    lead = db.get(Lead, 1)
    lead.status = "waiting_on_lead"
    db.commit()
    db.close()
    body = {"triggerEvent": "BOOKING_CREATED",
            "payload": {"startTime": "2026-12-22T15:00:00Z", "attendees": [{"email": "Jo.Demo@example.com"}]}}
    raw, headers = _cal(body)
    r = client.post("/leads/booking", content=raw, headers=headers)
    assert r.status_code == 200 and r.json()["result"] == "booked"
    db = session()
    assert db.get(Lead, 1).status == "booked"
    assert db.query(Job).filter_by(ref_id=1).one().status == "cancelled"
    assert db.query(LeadEvent).filter_by(lead_id=1, code="booked").count() == 1
    db.close()
    assert any("Call booked" in m for m in client.lead_svc.notifier.escalations)
    _login(client)
    assert "so the planned follow-ups were cancelled" in client.get("/dashboard/leads/1").text
    # Cal.com's "Ping test" button: signed, no attendees, answered 200 and ignored.
    raw, headers = _cal({"triggerEvent": "PING", "payload": {}})
    r = client.post("/leads/booking", content=raw, headers=headers)
    assert r.status_code == 200 and r.json()["result"] == "no attendee"
    raw, headers = _cal(body, secret="wrong")
    assert client.post("/leads/booking", content=raw, headers=headers).status_code == 401


def test_quote_buttons_reach_the_lead_agent(client, monkeypatch):
    import time as _time
    from urllib.parse import urlencode

    clicks = []
    monkeypatch.setattr(main, "_handle_quote_click", lambda *a: clicks.append(a))
    secret = "slack-secret"
    s = main.get_settings()
    monkeypatch.setattr(s, "slack_signing_secret", secret)
    body = urlencode({"payload": json.dumps({"user": {"name": "owner"},
                                             "actions": [{"action_id": "approve_quote", "value": "4"}]})})
    ts = str(int(_time.time()))
    sig = "v0=" + hmac.new(secret.encode(), f"v0:{ts}:{body}".encode(), hashlib.sha256).hexdigest()
    client.post("/slack/actions", content=body, headers={
        "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig,
        "Content-Type": "application/x-www-form-urlencoded"})
    assert clicks == [(4, True, "owner")]
    _ = clock


def test_a_cancelled_call_is_not_counted_as_booked(client):
    from datetime import datetime, timezone

    from app.leads.dashboard import booked_lead_ids

    db = session()
    t = datetime.now(timezone.utc) + timedelta(days=1)  # after the sample bookings, whatever today is
    db.add_all([LeadEvent(lead_id=1, code="booked", actor="lead", ok=1, data="{}", at=t),
                LeadEvent(lead_id=1, code="booking_cancelled", actor="lead", ok=1, data="{}",
                          at=t + timedelta(minutes=3)),
                LeadEvent(lead_id=2, code="booked", actor="lead", ok=1, data="{}", at=t)])
    db.commit()
    assert booked_lead_ids(db) == {2}
    assert booked_lead_ids(db, since=t + timedelta(days=1)) == set()
    db.add(LeadEvent(lead_id=1, code="booked", actor="lead", ok=1, data="{}", at=t + timedelta(minutes=9)))
    db.commit()
    assert booked_lead_ids(db) == {1, 2}  # booked again after cancelling: counts once
    db.close()
