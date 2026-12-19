"""Process the inbox once, locally, with real Gmail, Sheets and Claude.

    python scripts/run_once.py            # both agents, then any due follow-ups
    python scripts/run_once.py --no-jobs  # skip the follow-up scheduler

Emails to the +wholesale alias (or in a known lead's thread) go to the lead
agent; everything else goes to the support agent, as on the server.

Slack is used if SLACK_BOT_TOKEN is set; otherwise Slack messages are printed
here instead, so you can test before the Slack app exists.
"""
import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import anthropic  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.db import ProcessedEmail, init_db, session  # noqa: E402
from app.integrations.base import Services  # noqa: E402
from app.integrations.google import GmailInbox, SheetsLedger  # noqa: E402
from app.leads.models import Lead  # noqa: E402
from app.leads.scheduler import run_due_jobs  # noqa: E402
from app.leads.services import LeadServices  # noqa: E402
from app.leads.sheet import GoogleLeadSheet  # noqa: E402
from app.mailroom import process_mail  # noqa: E402
from app.store import seed  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")


class ConsoleNotifier:
    def post_approval(self, approval_id, text, kind="refund"):
        print(f"\n[SLACK {kind} approval #{approval_id}]\n{text}\n  (buttons: Approve / Reject)\n")
        return None

    def post_escalation(self, text):
        print(f"\n[SLACK escalation]\n{text}\n")

    def update_approval(self, ts, text):
        print(f"\n[SLACK update] {text}\n")


s = get_settings()
init_db()
db = session()
seed(db)

if s.slack_bot_token:
    from app.integrations.slack import SlackNotifier

    notifier = SlackNotifier(s)
    lead_notifier = SlackNotifier(s, channel=s.slack_leads_channel_id)
else:
    notifier = lead_notifier = ConsoleNotifier()

inbox = GmailInbox(s)
services = Services(inbox=inbox, ledger=SheetsLedger(s), notifier=notifier)
leads = LeadServices(inbox=inbox, notifier=lead_notifier, sheet=GoogleLeadSheet(s))
client = anthropic.Anthropic(api_key=s.anthropic_api_key, timeout=30.0, max_retries=2)

handled = process_mail(db, services, leads, client, s, own_address=inbox.address)
jobs = 0 if "--no-jobs" in sys.argv else run_due_jobs(db, leads, client, s)
n = handled["support"]
print(f"\nSupport agent handled {n} email(s); lead agent handled {handled['leads']}; ran {jobs} due job(s).")
for lead in db.query(Lead).order_by(Lead.id.desc()).limit(handled["leads"]):
    print(f"- L-{lead.id} {lead.title[:50]} -> {lead.status}, {lead.score}, ${lead.cost_usd:.3f} so far")
for r in db.query(ProcessedEmail).order_by(ProcessedEmail.id.desc()).limit(n):
    print(f"- {r.sender} | {r.subject[:50]} -> {r.outcome} ({r.category}) "
          f"{r.steps} steps, {r.input_tokens + r.output_tokens} tokens, {r.latency_ms / 1000:.1f}s")
    if r.summary:
        print(f"    {r.summary[:200]}")
db.close()
