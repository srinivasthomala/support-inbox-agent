"""Copy the live agent's records into a local SQLite file for the dashboard demo.

    python scripts/snapshot_live.py                     # -> dashboard_demo.db
    python scripts/snapshot_live.py --out other.db

Reads FLY_DATABASE_URL (from the environment or .env) in a read-only
transaction: nothing on the live database is changed. Copies processed emails
and refund approvals as they are, except for personal addresses: the real
inboxes used to play the demo customers are swapped back to the demo ones
(maya.demo@example.com, ...), and any other personal address is masked. So the
local dashboard shows the agent's real runs and is safe to screenshot.

Then run the app on the copy:

    DATABASE_URL=sqlite:///./dashboard_demo.db DASHBOARD_PASSWORD=... uvicorn app.main:app
"""
import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import create_engine, delete, select  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from app.db import Base, Customer, ProcessedEmail, RefundApproval  # noqa: E402

DEMO_EMAILS = {1: "maya.demo@example.com", 2: "leo.demo@example.com",
               3: "sam.demo@example.com", 4: "ana.demo@example.com"}
STORE_ADDRESS = "brewline.support@gmail.com"  # public, on the store's home page
PERSONAL_DOMAINS = ("gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com",
                    "me.com", "proton.me", "protonmail.com")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def source_url() -> str:
    url = os.environ.get("FLY_DATABASE_URL", "")
    env = Path(__file__).resolve().parents[1] / ".env"
    if not url and env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("FLY_DATABASE_URL="):
                url = line.split("=", 1)[1].strip()
    if not url:
        sys.exit("Set FLY_DATABASE_URL (in the environment or .env) to the live database.")
    for old in ("postgres://", "postgresql://"):
        if url.startswith(old):
            url = "postgresql+psycopg2://" + url[len(old):]
    return url


def make_scrubber(mapping: dict[str, str]):
    def scrub(text: str | None) -> str | None:
        if not text:
            return text
        def swap(m: re.Match) -> str:
            addr = m.group(0)
            low = addr.lower()
            if low in mapping:
                return mapping[low]
            if low == STORE_ADDRESS or not low.endswith(PERSONAL_DOMAINS):
                return addr  # store mailbox and automated senders (no-reply@slack.com) stay
            return "customer@example.com"
        return EMAIL_RE.sub(swap, text)
    return scrub


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default="dashboard_demo.db")
    args = parser.parse_args()

    src = create_engine(source_url(), connect_args={"options": "-c default_transaction_read_only=on"})
    dst = create_engine(f"sqlite:///{args.out}")
    Base.metadata.create_all(dst)

    with Session(src) as live, Session(dst) as local:
        mapping = {c.email.lower(): DEMO_EMAILS.get(c.id, "customer@example.com")
                   for c in live.scalars(select(Customer))}
        scrub = make_scrubber(mapping)
        emails = live.scalars(select(ProcessedEmail).order_by(ProcessedEmail.id)).all()
        approvals = live.scalars(select(RefundApproval).order_by(RefundApproval.id)).all()

        local.execute(delete(RefundApproval))
        local.execute(delete(ProcessedEmail))
        for e in emails:
            local.add(ProcessedEmail(
                id=e.id, message_id=f"snapshot-{e.id}", thread_id=f"snapshot-{e.id}", rfc822_id="",
                sender=scrub(e.sender), subject=scrub(e.subject), category=e.category, outcome=e.outcome,
                summary=scrub(e.summary), order_id=e.order_id, input_tokens=e.input_tokens,
                output_tokens=e.output_tokens, steps=e.steps, latency_ms=e.latency_ms, trace=scrub(e.trace),
                created_at=e.created_at,
            ))
        local.flush()
        for a in approvals:
            local.add(RefundApproval(
                id=a.id, email_id=a.email_id, order_id=a.order_id, amount=a.amount, reason=scrub(a.reason),
                reply_if_approved=scrub(a.reply_if_approved), status=a.status, decided_by=scrub(a.decided_by),
                slack_ts=None, created_at=a.created_at, decided_at=a.decided_at,
            ))
        local.commit()
    print(f"Copied {len(emails)} emails and {len(approvals)} refund approvals to {args.out}.")


if __name__ == "__main__":
    main()
