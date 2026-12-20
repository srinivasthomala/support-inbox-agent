"""Copy the live agents' records into a local SQLite file for the dashboard demo.

    python scripts/snapshot_live.py                     # -> dashboard_demo.db
    python scripts/snapshot_live.py --out other.db

Reads FLY_DATABASE_URL (from the environment or .env) in a read-only
transaction: nothing on the live database is changed. Copies Agent 1's
processed emails and refund approvals, and Agent 2's leads with their
messages, runs, steps, offers and jobs, plus the workers' heartbeats, as they
are, except for personal details: the real inboxes used to play the demo
customers are swapped back to the demo ones (maya.demo@example.com, ...), each
lead's real address and name become a demo one (sam.demo@example.com, Sam
Rivera) everywhere they appear, and any other personal address is masked. So
the local dashboard shows the agents' real runs and is safe to screenshot.
Requests from the "Request a new agent" form are not copied.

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
from app.home import AgentHeartbeat  # noqa: E402
from app.leads.models import Job, Lead, LeadEvent, LeadMessage, LeadRun, QuoteApproval  # noqa: E402

DEMO_EMAILS = {1: "maya.demo@example.com", 2: "leo.demo@example.com",
               3: "sam.demo@example.com", 4: "ana.demo@example.com"}
STORE_ADDRESS = "brewline.support@gmail.com"  # public, on the store's home page
PERSONAL_DOMAINS = ("gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "yahoo.com", "icloud.com",
                    "me.com", "proton.me", "protonmail.com")
DEMO_LEADS = [("Sam Rivera", "sam.demo@example.com"), ("Priya Shah", "priya.demo@example.com"),
              ("Marco Bellini", "marco.demo@example.com"), ("Jo Park", "jo.demo@example.com")]
LEAD_TABLES = [Lead, LeadMessage, LeadRun, LeadEvent, QuoteApproval, Job, AgentHeartbeat]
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
            if low == STORE_ADDRESS or (low.startswith(STORE_ADDRESS.split("@")[0] + "+")
                                        and low.endswith("@" + STORE_ADDRESS.split("@")[1])):
                return addr  # the store's own address and its +wholesale alias are public
            if not low.endswith(PERSONAL_DOMAINS):
                return addr  # store mailbox and automated senders (no-reply@slack.com) stay
            return "customer@example.com"
        return EMAIL_RE.sub(swap, text)
    return scrub


def name_swapper(names: dict[str, str]):
    """Replace each real name (full name first, then each part) with its demo one, as whole words."""
    pairs = []
    for real, demo in names.items():
        pairs.append((real, demo))
        for r, d in zip(real.split(), demo.split()):
            if len(r) > 1:
                pairs.append((r, d))
    pairs.sort(key=lambda p: -len(p[0]))
    patterns = [(re.compile(rf"\b{re.escape(r)}\b", re.I), d) for r, d in pairs]

    def swap(text: str | None) -> str | None:
        if not text:
            return text
        for pattern, demo in patterns:
            text = pattern.sub(demo, text)
        return text
    return swap


def copy_rows(live: Session, local: Session, model, clean) -> int:
    """Copy every row of a table, passing each text column through clean()."""
    cols = [c.key for c in model.__mapper__.column_attrs]
    rows = live.scalars(select(model)).all()
    local.execute(delete(model))
    for row in rows:
        data = {k: getattr(row, k) for k in cols}
        local.add(model(**{k: clean(v) if isinstance(v, str) else v for k, v in data.items()}))
    local.flush()
    return len(rows)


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
        # Agent 2: each lead's own address and name become a demo pair, everywhere they appear.
        leads = live.scalars(select(Lead).order_by(Lead.id)).all()
        lead_mapping, names = dict(mapping), {}
        for i, lead in enumerate(leads):
            demo_name, demo_email = DEMO_LEADS[i % len(DEMO_LEADS)]
            if lead.email:
                lead_mapping[lead.email.lower()] = demo_email
            if lead.contact_name and lead.contact_name.strip():
                names[lead.contact_name.strip()] = demo_name
        lead_scrub, swap_names = make_scrubber(lead_mapping), name_swapper(names)
        # The booking link carries the operator's own Cal.com username: show a neutral one.
        cal_user = re.compile(r"cal\.com/[A-Za-z0-9_.-]+/")

        def clean(v: str) -> str:
            return cal_user.sub("cal.com/brewline/", swap_names(lead_scrub(v)))
        counts = {}
        for model in reversed(LEAD_TABLES):  # children first, for the deletes
            local.execute(delete(model))
        for model in LEAD_TABLES:
            counts[model.__tablename__] = copy_rows(live, local, model, clean)
        local.commit()
    print(f"Copied {len(emails)} emails and {len(approvals)} refund approvals to {args.out}.")
    print("Agent 2: " + ", ".join(f"{n} {t}" for t, n in counts.items()))


if __name__ == "__main__":
    main()
