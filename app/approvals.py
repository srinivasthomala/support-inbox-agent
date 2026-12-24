"""Human decisions on refund requests (the Slack Approve / Ask for proof / Reject buttons).

Idempotent: Slack can deliver the same click twice, and two people can click
at once. Only the first decision on a pending approval has any effect.
Eligibility is re-checked at approval time, because the order may have
changed since the agent asked (for example, a refund issued by hand).
"""
from __future__ import annotations

import json
import logging

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Customer, Order, ProcessedEmail, RefundApproval, RefundEvidence, utcnow
from app.integrations.base import Email, Services
from app.refund_checks import evidence_text, holding_reply, proof_request, slack_safe, warnings_for

logger = logging.getLogger(__name__)


def request_text(order: Order, amount: float, reason: str, sender: str, subject: str, evidence: str = "") -> str:
    """The Slack approval message: the order's items, with the one being refunded marked,
    so the approver (and anyone watching) can see where the amount comes from. What the
    customer wrote and what the AI says about it are kept apart and labelled."""
    lines = [f"*Refund request: ${amount:.2f}* of ${order.total:.2f} on order {order.id}",
             f"From: {slack_safe(' '.join(sender.split()), 200)}",
             f"Subject: {slack_safe(' '.join(subject.split()), 150, order)}", ""]
    if evidence:
        lines += [evidence, ""]
    delivered = f" (delivered {order.delivered_at:%b %d})" if order.delivered_at else ""
    lines.append(f"*Order {order.id}*{delivered}")
    items = json.loads(order.items)
    for it in items:
        line_total = it["qty"] * it["price"]
        qty = f"{it['qty']} x " if it["qty"] != 1 else ""
        mark = "   :arrow_left: *refund*" if abs(line_total - amount) < 0.005 or abs(amount - order.total) < 0.005 else ""
        lines.append(f"• {qty}{it['name']}: ${line_total:.2f}{mark}")
    if order.refunded_amount:
        lines.append(f"Already refunded: ${order.refunded_amount:.2f}")
    lines += ["", f"*The AI's summary (not checked):* {slack_safe(' '.join(reason.split()), 300)}"]
    return "\n".join(lines)


def _first_name(db: Session, order: Order) -> str:
    customer = db.get(Customer, order.customer_id)
    return (customer.name.split() or ["there"])[0] if customer else "there"


def open_request(db: Session, *, email: Email, record: ProcessedEmail, order: Order, amount: float, reason: str,
                 reply_if_approved: str, services: Services, settings: Settings, note: str = "") -> RefundApproval:
    """Post a refund to Slack for a person to decide, and tell the customer it is being looked at."""
    evidence = evidence_text(email, order, warnings_for(db, email, order, reason), note)
    approval = RefundApproval(email_id=record.id, order_id=order.id, amount=amount, reason=reason,
                              reply_if_approved=reply_if_approved, status="pending", created_at=utcnow())
    db.add(approval)
    db.flush()
    db.add(RefundEvidence(approval_id=approval.id, text=evidence))
    db.commit()
    approval.slack_ts = services.notifier.post_approval(
        approval.id, request_text(order, amount, reason, f"{email.sender_name} <{email.sender_email}>",
                                  email.subject, evidence))
    db.commit()
    services.inbox.send_reply(
        to=email.sender_email, subject=_reply_subject(email.subject),
        body=holding_reply(_first_name(db, order), order.id, settings),
        thread_id=email.thread_id, in_reply_to=email.rfc822_id)
    return approval


def _reply_subject(subject: str) -> str:
    return subject if subject.lower().startswith("re:") else f"Re: {subject}"


def _details(db: Session, approval: RefundApproval, order: Order, email: ProcessedEmail) -> str:
    evidence = db.get(RefundEvidence, approval.id)
    return request_text(order, approval.amount, approval.reason, email.sender, email.subject,
                        evidence.text if evidence else "")


def ask_for_proof(db: Session, approval_id: int, asked_by: str, services: Services, settings: Settings) -> str:
    """The approver can't tell yet: email the customer for a photo. Nothing is refunded. Their
    answer comes back as a new request with the same amount (see ``answer_to_proof_request``)."""
    claimed = db.execute(
        update(RefundApproval)
        .where(RefundApproval.id == approval_id, RefundApproval.status == "pending")
        .values(status="asked", decided_by=asked_by, decided_at=utcnow())
    ).rowcount
    db.commit()
    approval = db.get(RefundApproval, approval_id)
    if approval is None:
        return "That refund request no longer exists."
    if not claimed:
        return f"Already {approval.status} by {approval.decided_by}."
    email = db.get(ProcessedEmail, approval.email_id)
    order = db.get(Order, approval.order_id)
    services.inbox.send_reply(
        to=email.sender, subject=_reply_subject(email.subject),
        body=proof_request(_first_name(db, order), order.id, settings),
        thread_id=email.thread_id, in_reply_to=email.rfc822_id)
    text = (f":mag: {asked_by} asked the customer for proof. Nothing refunded. "
            "A new request appears here when they reply.")
    services.notifier.update_approval(approval.slack_ts, f"{_details(db, approval, order, email)}\n\n{text}")
    return text


def waiting_for_proof(db: Session, email: Email) -> RefundApproval | None:
    return db.scalar(
        select(RefundApproval).join(ProcessedEmail, ProcessedEmail.id == RefundApproval.email_id)
        .where(RefundApproval.status == "asked", ProcessedEmail.thread_id == email.thread_id,
               ProcessedEmail.sender == email.sender_email)
        .order_by(RefundApproval.id.desc()).limit(1))


def answer_to_proof_request(db: Session, asked: RefundApproval, email: Email, record: ProcessedEmail,
                            services: Services, settings: Settings) -> RefundApproval:
    """The customer replied. No model involved: a person asked, so a person reads the answer."""
    asked.status = "answered"
    return open_request(
        db, email=email, record=record, order=db.get(Order, asked.order_id), amount=asked.amount,
        reason=asked.reason, reply_if_approved=asked.reply_if_approved, services=services, settings=settings,
        note=f":mag: *The customer replied* after {asked.decided_by} asked for proof")


def decide(db: Session, approval_id: int, approve: bool, decided_by: str, services: Services) -> str:
    """Apply a decision. Returns a short status message for the person who clicked."""
    new_status = "approved" if approve else "rejected"
    # Atomic claim: only flips a *pending* row, so a double click changes nothing.
    # Not committed yet: the claim and the refund are saved together below, so a
    # crash can never leave "approved" in the database with no refund applied.
    claimed = db.execute(
        update(RefundApproval)
        .where(RefundApproval.id == approval_id, RefundApproval.status == "pending")
        .values(status=new_status, decided_by=decided_by, decided_at=utcnow())
    ).rowcount
    if not claimed:
        db.commit()
    approval = db.get(RefundApproval, approval_id)
    if approval is None:
        return "That refund request no longer exists."
    if not claimed:
        return f"Already {approval.status} by {approval.decided_by}."

    email = db.get(ProcessedEmail, approval.email_id)
    # Locked, so two different requests on one order can't both count the same money as still refundable.
    order = db.get(Order, approval.order_id, with_for_update=True, populate_existing=True)
    # Keep the request details in the Slack message; only the buttons are replaced.
    details = _details(db, approval, order, email)

    if approve:
        remaining = round(order.total - order.refunded_amount, 2)
        if approval.amount > remaining:
            approval.status = "rejected"
            db.commit()
            msg = f"Not applied: only ${remaining:.2f} is still refundable on {order.id}."
            services.notifier.update_approval(approval.slack_ts, f"{details}\n\n:warning: {msg}")
            return msg
        order.refunded_amount = round(order.refunded_amount + approval.amount, 2)
        if order.refunded_amount >= order.total:
            order.status = "refunded"
        db.commit()
        services.inbox.send_reply(
            to=email.sender,
            subject=_reply_subject(email.subject),
            body=approval.reply_if_approved,
            thread_id=email.thread_id,
            in_reply_to=email.rfc822_id,
        )
        text = f":white_check_mark: Refunded ${approval.amount:.2f} on {order.id}, approved by {decided_by}. Customer notified."
    else:
        db.commit()
        text = f":x: Refund on {order.id} rejected by {decided_by}. No email sent; please follow up with the customer."

    services.notifier.update_approval(approval.slack_ts, f"{details}\n\n{text}")
    try:
        services.ledger.append_row({
            "received": utcnow().isoformat(), "from": email.sender, "subject": email.subject,
            "category": "refund_request", "action": f"refund_{new_status}", "order": order.id,
            "summary": f"${approval.amount:.2f} {new_status} by {decided_by}", "tokens": 0, "seconds": 0,
        })
    except Exception:
        logger.exception("ledger append failed for approval %s", approval_id)
    return text
