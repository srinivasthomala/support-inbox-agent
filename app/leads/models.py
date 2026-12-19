"""The lead follow-up agent's records. Same database as the support agent, so the
client home can read both.

- ``Lead``: one per email thread, with what the agent learned and its score.
- ``LeadMessage``: every email in and out. The unique Gmail message id on
  inbound mail is what stops an email being handled twice, across restarts.
- ``LeadRun``: one per model run (an enquiry, a reply, a follow-up), with its
  trace, tokens and cost. Cost per lead is the sum of its runs.
- ``LeadEvent``: the lead's steps in order, written as they happen. The
  dashboard turns these into plain words.
- ``QuoteApproval``: a discount or custom price the agent wants to offer.
  Nothing is offered until a person clicks Approve in Slack.
- ``Job``: scheduled work (follow-ups, closing quiet leads, notifications).
  Stored in the database, so a restart loses nothing.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

# Lead statuses
NEW = "new"
WAITING_ON_LEAD = "waiting_on_lead"  # we replied; follow-ups are scheduled
WAITING_APPROVAL = "waiting_approval"  # an offer is waiting for a person in Slack
WITH_PERSON = "with_person"  # escalated: the agent stays out of it
BOOKED = "booked"  # the lead booked a call
CLOSED = "closed"  # see Lead.closed_reason

OPEN_STATUSES = (NEW, WAITING_ON_LEAD, WAITING_APPROVAL)


class Lead(Base):
    __tablename__ = "leads"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    thread_id: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(255), index=True)
    contact_name: Mapped[str] = mapped_column(String(255), default="")
    subject: Mapped[str] = mapped_column(Text, default="")
    headline: Mapped[str] = mapped_column(String(200), default="")  # e.g. "Wholesale beans for Corner Café"
    last_rfc822_id: Mapped[str] = mapped_column(String(512), default="")  # for In-Reply-To

    # What the agent learned (all optional)
    business_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    business_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    location: Mapped[str | None] = mapped_column(String(255), nullable=True)
    kg_per_week: Mapped[float | None] = mapped_column(Float, nullable=True)
    coffees: Mapped[str | None] = mapped_column(String(255), nullable=True)
    roast: Mapped[str | None] = mapped_column(String(100), nullable=True)
    grind: Mapped[str | None] = mapped_column(String(100), nullable=True)
    start_date: Mapped[str | None] = mapped_column(String(100), nullable=True)
    start_within_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    intent: Mapped[str | None] = mapped_column(String(32), nullable=True)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)

    score: Mapped[str] = mapped_column(String(8), default="cold")  # hot | warm | cold
    score_reasons: Mapped[str] = mapped_column(Text, default="[]")  # JSON list
    hot_alert_sent: Mapped[int] = mapped_column(Integer, default=0)

    status: Mapped[str] = mapped_column(String(24), default=NEW, index=True)
    closed_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)  # no_reply | not_a_lead
    followups_sent: Mapped[int] = mapped_column(Integer, default=0)  # in the current quiet spell
    followups_total: Mapped[int] = mapped_column(Integer, default=0)
    booking_link_sent: Mapped[int] = mapped_column(Integer, default=0)
    booked_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    first_reply_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    runs: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_outbound_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def title(self) -> str:
        return self.headline or self.subject or "(no subject)"

    @property
    def first_name(self) -> str:
        return (self.contact_name or "").split(" ")[0] or "there"


class LeadMessage(Base):
    __tablename__ = "lead_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    direction: Mapped[str] = mapped_column(String(4))  # in | out
    # Inbound: the Gmail message id, unique, claimed before any work.
    # Outbound: Gmail's id for the sent message (or a local one).
    message_id: Mapped[str] = mapped_column(String(255), unique=True)
    kind: Mapped[str] = mapped_column(String(24))  # enquiry | reply | answer | followup | holding | offer
    body: Mapped[str] = mapped_column(Text, default="")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class LeadRun(Base):
    __tablename__ = "lead_runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    trigger: Mapped[str] = mapped_column(String(24))  # enquiry | reply | followup
    status: Mapped[str] = mapped_column(String(16))  # ok | limit | truncated | refusal | error
    final_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    steps: Mapped[int] = mapped_column(Integer, default=0)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0)
    trace: Mapped[str] = mapped_column(Text, default="[]")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class LeadEvent(Base):
    """One step on the lead's timeline. ``actor`` is who did it: the agent, the
    lead, a person (a Slack decision) or the system (scheduler, safety limits)."""

    __tablename__ = "lead_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    actor: Mapped[str] = mapped_column(String(8))  # agent | lead | person | system
    code: Mapped[str] = mapped_column(String(32))
    ok: Mapped[int] = mapped_column(Integer, default=1)
    data: Mapped[str] = mapped_column(Text, default="{}")  # JSON
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class QuoteApproval(Base):
    __tablename__ = "quote_approvals"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lead_id: Mapped[int] = mapped_column(ForeignKey("leads.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # discount | custom_price
    product_id: Mapped[str] = mapped_column(String(64))
    kg_per_week: Mapped[float] = mapped_column(Float)
    list_price_per_kg: Mapped[float] = mapped_column(Float)
    offer_price_per_kg: Mapped[float] = mapped_column(Float)
    discount_pct: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(Text)
    reply_if_approved: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|approved|rejected|expired
    decided_by: Mapped[str | None] = mapped_column(String(255), nullable=True)  # audit only, never shown
    slack_ts: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Job(Base):
    """Durable scheduled work. ``key`` is unique, so the same follow-up can never
    be queued twice; a job is claimed atomically (pending -> running) before it runs."""

    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("key", name="uq_jobs_key"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    key: Mapped[str] = mapped_column(String(128))  # e.g. "followup:12:3:1"
    kind: Mapped[str] = mapped_column(String(24))  # followup | close | notify_request
    ref_id: Mapped[int] = mapped_column(Integer)  # lead id or request id
    n: Mapped[int] = mapped_column(Integer, default=0)  # follow-up number
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    # pending | running | done | cancelled | failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
