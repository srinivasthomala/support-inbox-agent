"""Live tests against the real Google Sheet, Slack workspace, Gmail inbox and Claude.

Skipped unless LIVE=1, so the normal test run never touches real accounts:

    $env:LIVE = "1"; venv/Scripts/python -m pytest tests/test_live.py -v -s   # PowerShell
    LIVE=1 venv/Scripts/python -m pytest tests/test_live.py -v -s            # Git Bash, macOS, Linux

They read the same .env as the app. Each test skips itself if the keys it needs
are not set. What they do, so nothing is a surprise:

- Sheets: writes one test row to a new "Leads (live test)" tab, updates it,
  reads it back, then deletes that tab.
- Slack: posts one offer approval marked LIVE TEST, then edits it to say it was
  a test. Nothing is offered to anyone, and the buttons only act on approvals
  that exist in the database.
- Gmail: sends one email from the inbox to its own +wholesale alias and checks
  it would be routed to the lead agent and skipped as our own mail. It is
  labelled processed at the end, so the running agent ignores it.
- Claude: runs one made-up enquiry through the lead agent with fake Gmail,
  Slack and Sheets, so nothing is sent. Costs about $0.11 a run.
"""
import os
import time
import uuid
from datetime import datetime, timezone
from email.utils import parseaddr

import pytest

from app.config import get_settings
from app.integrations.base import Email

pytestmark = pytest.mark.skipif(os.environ.get("LIVE") != "1", reason="live tests run only with LIVE=1")


def need(*names):
    s = get_settings()
    missing = [n for n in names if not getattr(s, n)]
    if missing:
        pytest.skip("not set: " + ", ".join(m.upper() for m in missing))
    return s


def test_live_sheets_upsert_and_read_back(db):
    from app.leads.models import Lead
    from app.leads.sheet import COLUMNS, GoogleLeadSheet

    s = need("google_refresh_token", "sheet_id").model_copy(update={"leads_sheet_tab": "Leads (live test)"})
    sheet = GoogleLeadSheet(s)
    try:
        lead = Lead(thread_id="live-" + uuid.uuid4().hex[:8], email="live.test@example.com",
                    contact_name="Live Test", business_name="Live Test Café", kg_per_week=12.0,
                    score="hot", status="waiting_on_lead", created_at=datetime.now(timezone.utc))
        db.add(lead)
        db.commit()
        sheet.upsert(lead)
        lead.status = "booked"
        sheet.upsert(lead)  # same row, updated in place
        rows = sheet.svc.spreadsheets().values().get(
            spreadsheetId=s.sheet_id, range=sheet._range("A:Q")).execute()["values"]
        assert rows[0] == [name for name, _ in COLUMNS]
        mine = [r for r in rows[1:] if r and r[0] == f"L-{lead.id}"]
        assert len(mine) == 1
        status_col = [name for name, _ in COLUMNS].index("Status")
        assert mine[0][status_col] == "Call booked"
    finally:
        meta = sheet.svc.spreadsheets().get(spreadsheetId=s.sheet_id, fields="sheets.properties").execute()
        for tab in meta["sheets"]:
            if tab["properties"]["title"] == "Leads (live test)":
                sheet.svc.spreadsheets().batchUpdate(spreadsheetId=s.sheet_id, body={"requests": [
                    {"deleteSheet": {"sheetId": tab["properties"]["sheetId"]}}]}).execute()


def test_live_slack_offer_approval_posts_and_updates():
    from app.integrations.slack import SlackNotifier

    s = need("slack_bot_token")
    channel = s.slack_leads_channel_id or s.slack_channel_id
    if not channel:
        pytest.skip("not set: SLACK_LEADS_CHANNEL_ID or SLACK_CHANNEL_ID")
    notifier = SlackNotifier(s, channel=channel)
    ts = notifier.post_approval(999999, "*LIVE TEST, please ignore.* 5% off House Espresso for Live Test Café, "
                                        "12 kg a week. List $21.50/kg, offer $20.43/kg.", kind="quote")
    assert ts
    notifier.update_approval(ts, "LIVE TEST finished. This was a test message and nothing was offered.")


def _fetch_by_subject(inbox, marker: str) -> Email | None:
    listed = inbox.svc.users().messages().list(userId="me", q=f'subject:"{marker}" newer_than:1d').execute()
    for m in listed.get("messages", []):
        full = inbox.svc.users().messages().get(userId="me", id=m["id"], format="full").execute()
        headers = {h["name"].lower(): h["value"] for h in full["payload"].get("headers", [])}
        if "SENT" in full.get("labelIds", []) and "INBOX" not in full.get("labelIds", []):
            continue  # the sent copy; wait for the delivered one
        name, addr = parseaddr(headers.get("from", ""))
        return Email(message_id=full["id"], thread_id=full["threadId"], sender_email=addr.lower(),
                     sender_name=name or addr, subject=headers.get("subject", ""), body="",
                     received_at=datetime.now(timezone.utc), rfc822_id=headers.get("message-id", ""),
                     headers=headers)
    return None


def test_live_gmail_alias_routes_to_lead_agent_and_own_mail_is_skipped(db):
    from app.integrations.google import GmailInbox
    from app.leads.pipeline import is_lead_email
    from app.pipeline import should_skip

    s = need("google_refresh_token")
    inbox = GmailInbox(s)
    user, domain = inbox.address.split("@")
    alias = f"{user}+{s.leads_inbox_tag}@{domain}"
    marker = "LIVE TEST " + uuid.uuid4().hex[:8]
    inbox.send_new(alias, marker, "Live test of the wholesale alias. Safe to delete.")
    email = None
    for _ in range(20):
        time.sleep(3)
        email = _fetch_by_subject(inbox, marker)
        if email:
            break
    assert email, "the test email did not arrive within a minute"
    try:
        assert is_lead_email(db, email, s)
        assert should_skip(email, inbox.address) == "sent by this mailbox"
    finally:
        inbox.mark_processed(email.message_id)


def test_live_claude_answers_one_enquiry_with_fake_transports(db):
    import anthropic

    from app.leads.models import Lead, LeadEvent
    from app.leads.pipeline import process_lead_email
    from app.leads.services import fake_lead_services

    s = need("anthropic_api_key")
    if not s.booking_url:
        s = s.model_copy(update={"booking_url": "https://cal.com/brewline/wholesale-call"})
    client = anthropic.Anthropic(api_key=s.anthropic_api_key, timeout=60.0, max_retries=2)
    svc = fake_lead_services()
    email = Email(message_id="live-m1", thread_id="live-t1", sender_email="sam.demo@example.com",
                  sender_name="Sam Rivera", subject="Wholesale coffee for our café",
                  body="Hi, we're opening a café in Denver in February and expect to use about 12 kg of "
                       "espresso beans a week. What are your wholesale prices?",
                  received_at=datetime.now(timezone.utc), rfc822_id="<live-m1@example.com>",
                  headers={"to": f"brewline.support+{s.leads_inbox_tag}@gmail.com"})
    lead = process_lead_email(db, email, svc, client, s, own_address="brewline.support@gmail.com")
    assert lead is not None
    db.refresh(lead)
    codes = [e.code for e in db.query(LeadEvent).filter_by(lead_id=lead.id)]
    print("\nstatus:", lead.status, "| score:", lead.score, "| cost: $%.4f" % lead.cost_usd)
    print("steps:", codes)
    for m in svc.inbox.sent:
        print("---\n" + m["body"])
    assert "model_error" not in codes, "the Claude call failed: check ANTHROPIC_API_KEY (run with --log-cli-level=ERROR)"
    assert lead.status == "waiting_on_lead", "the agent handed the lead to a person instead of replying"
    reply = svc.inbox.sent[0]["body"]
    assert s.booking_url in reply and "?" in reply and "\u2014" not in reply
    assert lead.score in ("hot", "warm") and svc.sheet.rows
    # 12 kg and February are given; roast/grind is not, so the reply must really ask about it.
    from app.leads.tools import asked_topics
    print("asked about:", sorted(asked_topics(reply)))
    assert "roast_grind" in asked_topics(reply)
    assert lead.cost_usd < s.lead_max_cost_usd
    assert isinstance(db.get(Lead, lead.id), Lead)
