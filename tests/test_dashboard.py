"""The client dashboard: login, the numbers it shows, and that it stays read-only and escaped."""
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

import app.dashboard as dash
import app.main as main
from app.config import Settings
from app.db import ProcessedEmail, RefundApproval, session, utcnow

PASSWORD = "correct horse battery staple"
API_KEY = "test-api-key-123"

REFUND_TRACE = [
    {"type": "model", "step": 1, "stop_reason": "tool_use", "input_tokens": 2000, "output_tokens": 100, "ms": 2400},
    {"type": "tool", "step": 1, "name": "lookup_orders", "input": {"order_id": "BRW-1038"}, "ok": True, "ms": 40},
    {"type": "tool", "step": 1, "name": "get_policy", "input": {"topic": "returns_refunds"}, "ok": True, "ms": 0},
    {"type": "model", "step": 2, "stop_reason": "tool_use", "input_tokens": 2500, "output_tokens": 500, "ms": 4800},
    {"type": "tool", "step": 2, "name": "request_refund_approval", "ok": True, "ms": 700,
     "input": {"order_id": "BRW-1038", "amount": 28.0, "reason": "Dripper arrived cracked",
               "holding_reply": "Hi Leo, a team member is reviewing your refund.", "reply_if_approved": "Done."}},
    {"type": "model", "step": 3, "stop_reason": "end_turn", "input_tokens": 3000, "output_tokens": 200, "ms": 3000},
]


def _settings(tmp_path, password=PASSWORD, api_key=API_KEY):
    return Settings(dashboard_password=password, dashboard_api_key=api_key,
                    database_url=f"sqlite:///{tmp_path}/t.db", _env_file=None)


@pytest.fixture
def make_client(monkeypatch, tmp_path):
    import app.db as dbmod

    def build(password=PASSWORD, api_key=API_KEY):
        s = _settings(tmp_path, password, api_key)
        for mod in (main, dbmod, dash):
            monkeypatch.setattr(mod, "get_settings", lambda: s)
        monkeypatch.setattr(dbmod, "_engine", None)
        dash._failures.clear()
        return TestClient(main.app)

    return build


@pytest.fixture
def client(make_client):
    with make_client() as c:
        _populate()
        yield c


def _login(c, password=PASSWORD):
    return c.post("/dashboard/login", content=f"password={password.replace(' ', '+')}",
                  headers={"Content-Type": "application/x-www-form-urlencoded"}, follow_redirects=False)


def _email(db, n, outcome, category, subject, steps=3, latency_ms=10000, trace=None, days_ago=0, **kw):
    e = ProcessedEmail(message_id=f"m{n}", thread_id=f"t{n}", sender=f"c{n}@example.com", subject=subject,
                       category=category, outcome=outcome, steps=steps, latency_ms=latency_ms,
                       trace=json.dumps(trace or []), created_at=utcnow() - timedelta(days=days_ago), **kw)
    db.add(e)
    db.flush()
    return e


def _populate():
    db = session()
    try:
        _email(db, 1, "replied", "order_status", "Where is my order?", latency_ms=8000)
        _email(db, 2, "skipped", "spam_or_automated", "Newsletter", steps=0, latency_ms=0,
               summary="Skipped: no-reply sender")
        refund = _email(db, 3, "approval_requested", "refund_request", "Cracked dripper", latency_ms=12000,
                        trace=REFUND_TRACE, order_id="BRW-1038", input_tokens=7500, output_tokens=800)
        _email(db, 4, "escalated", "complaint", "<script>alert(1)</script> I want a lawyer", latency_ms=10000)
        old = _email(db, 5, "approval_requested", "refund_request", "Old refund", days_ago=40)
        db.add_all([
            RefundApproval(email_id=refund.id, order_id="BRW-1038", amount=28.0, reason="Dripper arrived cracked",
                           reply_if_approved="Done.", status="pending"),
            RefundApproval(email_id=old.id, order_id="BRW-0999", amount=17.5, reason="Wrong grind",
                           reply_if_approved="Done.", status="approved", decided_by="store.owner",
                           created_at=utcnow() - timedelta(days=40), decided_at=utcnow() - timedelta(days=39)),
        ])
        db.commit()
    finally:
        db.close()


# --- access -------------------------------------------------------------------------
def test_dashboard_is_off_without_a_password(make_client):
    with make_client(password="") as c:
        assert c.get("/dashboard", follow_redirects=False).status_code == 404
        assert c.get("/dashboard/login").status_code == 404
        assert c.post("/dashboard/login", content="password=").status_code == 404


@pytest.mark.parametrize("path", ["/dashboard", "/dashboard/activity", "/dashboard/activity/1", "/dashboard/approvals"])
def test_pages_need_login(client, path):
    r = client.get(path, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/dashboard/login"


def test_wrong_password_is_refused(client):
    r = _login(client, "guess")
    assert r.status_code == 401 and dash.COOKIE not in r.cookies
    assert client.get("/dashboard", follow_redirects=False).status_code == 303


def test_login_sets_an_httponly_session(client):
    r = _login(client)
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"
    cookie = r.headers["set-cookie"]
    assert "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    assert client.get("/dashboard").status_code == 200


def test_logout_ends_the_session(client):
    _login(client)
    client.post("/dashboard/logout")
    assert client.get("/dashboard", follow_redirects=False).status_code == 303


def test_too_many_wrong_passwords_lock_out(client):
    for _ in range(dash.MAX_FAILURES):
        assert _login(client, "nope").status_code == 401
    assert _login(client).status_code == 429  # even the right one, until the window passes


def test_session_tokens():
    token = dash.make_session(PASSWORD, now=1000)
    assert dash.session_ok(token, PASSWORD, now=1001)
    assert not dash.session_ok(token, "a new password", now=1001)  # password change signs everyone out
    assert not dash.session_ok(token, PASSWORD, now=1000 + dash.SESSION_SECONDS + 1)  # expired
    expires, sig = token.split(".")
    assert not dash.session_ok(f"{int(expires) + 999999}.{sig}", PASSWORD, now=1001)  # tampered
    assert not dash.session_ok("garbage", PASSWORD) and not dash.session_ok(None, PASSWORD)


# --- numbers --------------------------------------------------------------------------
def test_summary_this_week(client):
    db = session()
    try:
        s = dash.summarize(db, "7d")
    finally:
        db.close()
    assert s.total == 4  # the 40-day-old email is outside the week
    assert s.automatic == 2 and s.automatic_share == 0.5  # replied + ignored
    assert s.escalated == 1
    assert s.pending_approvals == 1
    assert s.avg_seconds == pytest.approx(10.0)  # ignored mail (0 s, no model call) is left out


def test_overview_page_shows_the_numbers(client):
    _login(client)
    html = client.get("/dashboard").text
    assert "<em>4</em> emails handled this week" in html
    assert "50%" in html and "$28.00" in html and "10.0 s" in html
    assert "<em>5</em> emails handled since launch" in client.get("/dashboard?range=all").text


# --- activity ---------------------------------------------------------------------------
def test_activity_lists_every_email_escaped(client):
    _login(client)
    html = client.get("/dashboard/activity").text
    for subject in ("Where is my order?", "Newsletter", "Cracked dripper", "Old refund"):
        assert subject in html
    assert "<script>alert(1)</script>" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "Asked for approval" in html and "Ignored" in html and "instant" in html


def test_activity_filter(client):
    _login(client)
    html = client.get("/dashboard/activity?action=escalated").text
    assert "I want a lawyer" in html and "Where is my order?" not in html
    html = client.get("/dashboard/activity?action=customers").text
    assert "Where is my order?" in html and "Newsletter" not in html


def test_email_steps_in_plain_words(client):
    _login(client)
    db = session()
    try:
        email_id = db.query(ProcessedEmail).filter_by(message_id="m3").one().id
    finally:
        db.close()
    html = client.get(f"/dashboard/activity/{email_id}").text
    assert "Looked up order BRW-1038" in html
    assert "Read the store policy on returns and refunds" in html
    assert "Asked a person to approve a $28.00 refund on BRW-1038" in html
    assert "Hi Leo, a team member is reviewing your refund." in html
    assert "Waiting for a decision" in html


def test_blocked_tool_call_is_explained():
    steps = dash.plain_steps([{"type": "tool", "name": "send_reply", "ok": False, "ms": 1,
                               "input": {"body": "x"}, "error": "This refund may be eligible"}])
    assert steps[0]["text"].startswith("Tried this, and the safety checks stopped it")
    assert steps[0]["detail"] == "This refund may be eligible"


def test_unknown_email_is_404(client):
    _login(client)
    assert client.get("/dashboard/activity/9999").status_code == 404


# --- approvals ----------------------------------------------------------------------------
def test_approvals_page(client):
    _login(client)
    html = client.get("/dashboard/approvals").text
    assert "$17.50 refunded" in html
    assert "Waiting for a decision" in html and "BRW-1038" in html
    assert "store.owner" in html and "Wrong grind" in html


def test_dashboard_never_writes(client):
    _login(client)
    db = session()
    try:
        before = [(e.id, e.outcome) for e in db.query(ProcessedEmail)] + \
                 [(a.id, a.status) for a in db.query(RefundApproval)]
    finally:
        db.close()
    for path in ("/dashboard", "/dashboard/activity", "/dashboard/approvals", "/dashboard?range=30d"):
        client.get(path)
    db = session()
    try:
        after = [(e.id, e.outcome) for e in db.query(ProcessedEmail)] + \
                [(a.id, a.status) for a in db.query(RefundApproval)]
    finally:
        db.close()
    assert before == after


# --- JSON summary for a client-level view --------------------------------------------------
def _api(c, key=API_KEY, query=""):
    return c.get(f"/dashboard/api/summary{query}", headers={"Authorization": f"Bearer {key}"} if key else {})


def test_api_is_off_without_a_key(make_client):
    with make_client(api_key="") as c:
        assert _api(c).status_code == 404


def test_api_needs_the_key(client):
    assert _api(client, key=None).status_code == 401
    assert _api(client, key="wrong").status_code == 401
    _login(client)  # a dashboard session is not enough
    assert _api(client, key=None).status_code == 401


def test_api_summary_numbers(client):
    r = _api(client, query="?range=7d")
    assert r.status_code == 200
    d = r.json()
    assert d["emails_handled"] == 4 and d["escalated"] == 1
    assert d["by_action"] == {"replied": 1, "approval_requested": 1, "escalated": 1, "skipped": 1, "failed": 0}
    assert d["customers_answered"] == 2 and d["handled_automatically_share"] == 0.5
    assert d["waiting_on_you"] == {"refund_approvals": 1}
    assert d["average_seconds_to_handle"] == 10.0
    assert d["refunds"]["pending"] == {"count": 1, "amount": 28.0}
    assert d["refunds"]["approved"] == {"count": 0, "amount": 0}  # the approved one is 40 days old
    assert _api(client, query="?range=all").json()["refunds"]["approved"] == {"count": 1, "amount": 17.5}


def test_api_shares_counts_only(client):
    body = _api(client, query="?range=all").text
    for private in ("Where is my order?", "lawyer", "@example.com", "Dripper arrived cracked"):
        assert private not in body
