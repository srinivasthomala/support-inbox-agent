"""FastAPI app for both Brewline agents.

- A Gmail poller fetches new mail and routes it: wholesale enquiries to the
  lead follow-up agent, everything else to the support inbox agent.
- A scheduler runs due follow-ups and notifications (stored in the database).
- POST /slack/actions receives Approve / Reject clicks for refunds and offers.
- POST /leads/booking receives Cal.com bookings.
- /dashboard is the client home, with a page set per agent.
"""
from __future__ import annotations

import json
import logging
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import parse_qs

import anthropic
from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from slack_sdk.signature import SignatureVerifier

from app import dashboard, digest, home, pages
from app.approvals import ask_for_proof, decide
from app.config import get_settings
from app.db import init_db, session
from app.integrations.base import Services
from app.leads import approvals as lead_approvals
from app.leads import dashboard as lead_dashboard
from app.leads.booking import handle_booking, signature_ok
from app.leads.scheduler import run_due_jobs
from app.leads.services import LeadServices
from app.mailroom import process_mail
from app.store import seed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
logger = logging.getLogger("support-agent")

state = {"last_poll_ok": None, "last_poll_error": None, "handled_total": 0, "leads_total": 0,
         "last_schedule_ok": None, "last_schedule_error": None}


def build_services() -> Services:
    from app.integrations.google import GmailInbox, SheetsLedger
    from app.integrations.slack import SlackNotifier

    s = get_settings()
    return Services(inbox=GmailInbox(s), ledger=SheetsLedger(s), notifier=SlackNotifier(s))


def build_lead_services(inbox=None) -> LeadServices:
    from app.integrations.google import GmailInbox
    from app.integrations.slack import SlackNotifier
    from app.leads.sheet import GoogleLeadSheet

    s = get_settings()
    return LeadServices(inbox=inbox or GmailInbox(s), notifier=SlackNotifier(s, channel=s.slack_leads_channel_id),
                        sheet=GoogleLeadSheet(s))


def anthropic_client() -> anthropic.Anthropic:
    return anthropic.Anthropic(api_key=get_settings().anthropic_api_key, timeout=30.0, max_retries=2)


class Poller(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="gmail-poller")
        self.stop = threading.Event()

    def run(self):
        s = get_settings()
        services = leads = None
        client = anthropic_client()
        while not self.stop.is_set():
            try:
                services = services or build_services()
                leads = leads or build_lead_services(inbox=services.inbox)
                db = session()
                try:
                    handled = process_mail(db, services, leads, client, s, own_address=services.inbox.address)
                    home.heartbeat(db, "inbox", ok=True)
                finally:
                    db.close()
                state["handled_total"] += handled["support"]
                state["leads_total"] += handled["leads"]
                state["last_poll_ok"] = datetime.now(timezone.utc).isoformat()
                state["last_poll_error"] = None
            except Exception as e:  # keep polling; rebuild clients next time
                logger.exception("poll failed")
                state["last_poll_error"] = f"{type(e).__name__}: {e}"[:300]
                _heartbeat_error("inbox", state["last_poll_error"])
                services = leads = None
            self.stop.wait(s.gmail_poll_seconds)


class Scheduler(threading.Thread):
    """Runs due follow-ups, closings and notifications. Jobs are stored in the
    database, so nothing is lost across restarts."""

    def __init__(self):
        super().__init__(daemon=True, name="scheduler")
        self.stop = threading.Event()

    def run(self):
        s = get_settings()
        leads = None
        client = anthropic_client()
        while not self.stop.is_set():
            try:
                leads = leads or build_lead_services()
                db = session()
                try:
                    digest.ensure_next_digest(db, s)
                    run_due_jobs(db, leads, client, s)
                    home.heartbeat(db, "scheduler", ok=True)
                finally:
                    db.close()
                state["last_schedule_ok"] = datetime.now(timezone.utc).isoformat()
                state["last_schedule_error"] = None
            except Exception as e:
                logger.exception("scheduler tick failed")
                state["last_schedule_error"] = f"{type(e).__name__}: {e}"[:300]
                _heartbeat_error("scheduler", state["last_schedule_error"])
                leads = None
            self.stop.wait(s.scheduler_poll_seconds)


def _heartbeat_error(name: str, error: str) -> None:
    try:
        db = session()
        try:
            home.heartbeat(db, name, ok=False, error=error)
        finally:
            db.close()
    except Exception:
        logger.exception("could not record heartbeat")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    db = session()
    try:
        seed(db)
    finally:
        db.close()
    workers = []
    if get_settings().poller_enabled:
        workers = [Poller(), Scheduler()]
        for w in workers:
            w.start()
        logger.info("gmail poller and scheduler started")
    yield
    for w in workers:
        w.stop.set()


app = FastAPI(title="Brewline agents", lifespan=lifespan)
app.include_router(pages.router)
app.include_router(home.router)
app.include_router(lead_dashboard.router)
app.include_router(dashboard.router)
app.add_exception_handler(dashboard._LoginRequired, dashboard.login_redirect)


@app.get("/health")
def health():
    # Monitors can alert if last_poll_ok goes stale or last_poll_error is set.
    return {"status": "ok", **state}


def _handle_click(approval_id: int, approve: bool, user: str):
    db = session()
    try:
        result = decide(db, approval_id, approve, user, build_services())
        logger.info("approval %s by %s: %s", approval_id, user, result)
    except Exception:
        logger.exception("approval %s failed", approval_id)
    finally:
        db.close()


def _handle_ask_proof(approval_id: int, _approve: bool, user: str):
    db = session()
    try:
        result = ask_for_proof(db, approval_id, user, build_services(), get_settings())
        logger.info("approval %s by %s: %s", approval_id, user, result)
    except Exception:
        logger.exception("approval %s failed", approval_id)
    finally:
        db.close()


def _handle_quote_click(approval_id: int, approve: bool, user: str):
    db = session()
    try:
        result = lead_approvals.decide(db, approval_id, approve, user, build_lead_services(), get_settings())
        logger.info("offer %s by %s: %s", approval_id, user, result)
    except Exception:
        logger.exception("offer %s failed", approval_id)
    finally:
        db.close()


ACTIONS = {  # action id: (handler name, approve)
    "approve_refund": ("_handle_click", True), "reject_refund": ("_handle_click", False),
    "ask_refund_proof": ("_handle_ask_proof", False),
    "approve_quote": ("_handle_quote_click", True), "reject_quote": ("_handle_quote_click", False),
}


@app.post("/slack/actions")
async def slack_actions(request: Request, background: BackgroundTasks):
    body = await request.body()
    verifier = SignatureVerifier(get_settings().slack_signing_secret)
    # Rejects forged requests and replays older than 5 minutes.
    if not get_settings().slack_signing_secret or not verifier.is_valid_request(body, dict(request.headers)):
        raise HTTPException(status_code=401, detail="invalid signature")

    payload = json.loads(parse_qs(body.decode())["payload"][0])
    action = (payload.get("actions") or [{}])[0]
    if action.get("action_id") not in ACTIONS:
        return {}
    handler_name, approve = ACTIONS[action["action_id"]]
    handler = globals()[handler_name]
    user = payload.get("user", {}).get("name") or payload.get("user", {}).get("id", "unknown")
    # Slack wants a reply within 3 seconds; sending the email can take longer.
    background.add_task(handler, int(action["value"]), approve, user)
    return {}


@app.post("/leads/booking")
async def cal_booking(request: Request):
    """Cal.com webhook (Booking created / rescheduled / cancelled)."""
    secret = get_settings().cal_webhook_secret
    if not secret:
        raise HTTPException(status_code=404)
    body = await request.body()
    if not signature_ok(body, request.headers.get("x-cal-signature-256", ""), secret):
        raise HTTPException(status_code=401, detail="invalid signature")
    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="invalid json") from None
    db = session()
    try:
        result = handle_booking(db, payload, build_lead_services(), get_settings())
    finally:
        db.close()
    return {"result": result}
