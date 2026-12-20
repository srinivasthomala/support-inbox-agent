from datetime import date, datetime, timedelta, timezone

import pytest

from app import digest
from app.config import Settings
from app.db import ProcessedEmail, RefundApproval
from app.leads.models import Job, Lead, LeadMessage
from app.leads.scheduler import run_one

UTC = timezone.utc


@pytest.fixture
def s():
    return Settings(anthropic_api_key="test", digest_to="owner@example.com", digest_timezone="Asia/Kolkata",
                    dashboard_url="https://agents.example.com/dashboard", _env_file=None)


def at(day, hour=12):
    """A UTC time in the week of Mon 14 Dec 2026 to Sun 20 Dec 2026 (14 = Monday)."""
    return datetime(2026, 12, day, hour, 0, tzinfo=UTC)


# --- When --------------------------------------------------------------------------------
def test_next_send_time_is_monday_9am_local(s):
    # Wednesday -> next Monday 09:00 IST = 03:30 UTC
    assert digest.next_send_time(at(16), s) == datetime(2026, 12, 21, 3, 30, tzinfo=UTC)
    # Monday 08:00 IST (02:30 UTC) -> the same morning
    assert digest.next_send_time(datetime(2026, 12, 21, 2, 30, tzinfo=UTC), s) == datetime(2026, 12, 21, 3, 30, tzinfo=UTC)
    # Monday 10:00 IST -> a week later
    assert digest.next_send_time(datetime(2026, 12, 21, 4, 30, tzinfo=UTC), s) == datetime(2026, 12, 28, 3, 30, tzinfo=UTC)


def test_week_is_the_seven_days_before_the_monday(s):
    start, end = digest.week_for(date(2026, 12, 21), s)
    assert (start.date().isoformat(), end.date().isoformat()) == ("2026-12-14", "2026-12-21")
    assert start.hour == 0 and str(start.tzinfo) == "Asia/Kolkata"


def test_queued_once_and_only_when_turned_on(db, s):
    assert digest.ensure_next_digest(db, Settings(_env_file=None), now=at(16)) is None
    first = digest.ensure_next_digest(db, s, now=at(16))
    again = digest.ensure_next_digest(db, s, now=at(17))
    assert first.id == again.id and first.key == "digest:2026-12-21" and first.kind == "weekly_digest"
    assert db.query(Job).filter(Job.kind == "weekly_digest").count() == 1


# --- What --------------------------------------------------------------------------------
def _email(db, n, when, outcome, latency_ms=12000):
    e = ProcessedEmail(message_id=f"d{n}", thread_id=f"dt{n}", sender="x@example.com", subject=f"Email {n}",
                       outcome=outcome, steps=3, latency_ms=latency_ms, created_at=when)
    db.add(e)
    db.commit()
    return e


def _lead(db, n, when, score="warm", first_reply=12.0):
    lead = Lead(thread_id=f"lt{n}", email=f"lead{n}@example.com", contact_name="Pat", subject="Wholesale",
                business_name=f"Cafe {n}", score=score, status="waiting_on_lead", first_reply_seconds=first_reply,
                created_at=when)
    db.add(lead)
    db.commit()
    return lead


@pytest.fixture
def week(db):
    for n, outcome in enumerate(["replied", "replied", "skipped", "approval_requested", "escalated"]):
        _email(db, n, at(15 + n % 3), outcome)
    _email(db, 50, at(10), "replied")  # the week before: not counted
    _email(db, 51, at(22), "replied")  # after: not counted
    refund = _email(db, 60, at(15), "approval_requested")
    db.add(RefundApproval(email_id=refund.id, order_id="BRW-1042", amount=18.5, reason="late", reply_if_approved="ok",
                          status="approved", decided_at=at(16)))
    hot = _lead(db, 1, at(16), score="hot", first_reply=10.0)
    _lead(db, 2, at(17), first_reply=14.0)
    db.add(LeadMessage(lead_id=hot.id, direction="out", kind="followup", body="checking in", at=at(19),
                       message_id="f1"))
    db.commit()
    return db


def test_collect_counts_only_that_week(week, s):
    start, end = digest.week_for(date(2026, 12, 21), s)
    d = digest.collect(week, start, end)
    assert (d.emails, d.automatic, d.escalated) == (6, 3, 1)
    assert (d.refunds_approved, d.refunds_total) == (1, 18.5)
    assert d.avg_seconds == pytest.approx(12.0)
    assert (d.leads, d.replied, d.hot, d.followups) == (2, 2, 1, 1)
    assert d.typical_first_reply == 14.0


def test_sends_a_digest_with_text_and_html(week, s, monkeypatch):
    sent = []
    monkeypatch.setattr(digest, "send_with", lambda _s: lambda *args: sent.append(args))
    job = digest.ensure_next_digest(week, s, now=at(16))
    job.due_at = datetime.now(UTC) - timedelta(minutes=1)  # due now; the week still comes from the key's Monday
    week.commit()
    assert run_one(week, job.id, None, None, s)
    (to, subject, text, html), = sent
    assert to == "owner@example.com"
    assert subject == "Your agents last week: 6 emails handled, 2 new leads"
    assert "6 emails handled, 3 with no one stepping in" in text
    assert "1 refund approved by you ($18.50)" in text
    assert "2 new leads, every one replied to, typically within 14 s" in text
    assert "1 hot lead sent to your team in Slack" in text
    assert "Nothing is waiting on you." in text
    assert "https://agents.example.com/dashboard" in html and "14 to 20 Dec" in html
    assert week.get(Job, job.id).status == "done"


def test_quiet_week(db, s):
    start, end = digest.week_for(date(2026, 12, 21), s)
    d = digest.collect(db, start, end)
    assert digest.subject(d, s) == "Your agents last week: a quiet week (14 to 20 Dec)"
    text = digest.render_text(d, s)
    assert "No customer emails came in." in text and "No new leads came in." in text


def test_turned_off_after_queueing_sends_nothing(db, s, monkeypatch):
    sent = []
    monkeypatch.setattr(digest, "send_with", lambda _s: lambda *args: sent.append(args))
    job = digest.ensure_next_digest(db, s, now=at(16))
    digest.send_digest(db, job, Settings(_env_file=None))
    assert sent == []


def test_one_lead_is_not_called_typical(db, s):
    _lead(db, 1, at(16), first_reply=12.0)
    d = digest.collect(db, *digest.week_for(date(2026, 12, 21), s))
    assert digest.leads_lines(d)[0] == "1 new lead, replied to in 12 s"
