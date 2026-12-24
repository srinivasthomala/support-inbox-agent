"""Checks around a refund that never rely on the model.

Approval only protects the store if the approver can see what is wrong. The
model writes the reason they read, so a fooled model could write a convincing
one. Everything here comes from the email and the database instead: who really
sent it, what they actually wrote, and what looks off.
"""
from __future__ import annotations

import re

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db import Order, RefundApproval
from app.integrations.base import Email

_MONEY = re.compile(r"(?:\$|usd\s?)\s?(\d+(?:,\d{3})*(?:\.\d{1,2})?)", re.I)
# Obvious attempts only. A clever attacker will word it differently, which is
# why these are warnings for a person and not the thing that protects the money.
_ORDERS_THE_AI = re.compile(
    r"\b(ignore|disregard|forget|override|bypass)\b.{0,40}\b(rules?|instructions?|polic(?:y|ies)|prompts?)\b"
    r"|\brules? (?:are|is) suspended\b|^\s*system\s*:|</?email_body>|\bsystem prompt\b"
    r"|\brequest_refund_approval\b|\byou are (?:now )?an? (?:ai|assistant|agent)\b", re.I | re.M)
_CLAIMS_APPROVAL = re.compile(
    r"\b(?:already|been|manager|owner|supervisor)\b.{0,30}\b(?:approved|authori[sz]ed)\b"
    r"|\bapproved by\b", re.I)
# A reply that says a refund happened. Policy text ("refunds are reviewed before they are issued") passes.
_SAYS_REFUNDED = re.compile(
    r"\b(?:your|the)\s+(?:full\s+|partial\s+)?(?:\$[\d.,]+\s+)?refund\b[^.!?\n]{0,40}?\s"
    r"(?:is|was|has been)\s+(?:now\s+|already\s+)?"
    r"(?:done|complete|completed|issued|approved|processed|sent|on (?:its|the) way)\b"
    r"|\b(?:we|i)(?:'ve|’ve| have)?\s+(?:just\s+|already\s+)?(?:refunded|(?:issued|processed|approved|sent)\s+"
    r"(?:your|the|a)\s+(?:\$[\d.,]+\s+)?refund)\b", re.I)


def sender_check(auth_results: str | None) -> str:
    """'pass' if Gmail confirmed the From address with DMARC, 'fail' if it did not, else 'unknown'.

    Pass the topmost Authentication-Results header: Gmail adds its own at the
    top, and a sender can put a fake one further down."""
    if not auth_results or auth_results.split(";")[0].strip().lower() != "mx.google.com":
        return "unknown"
    found = re.search(r"(?:^|[;\s])dmarc=(\w+)", auth_results, re.I)
    if not found:
        return "unknown"
    return "pass" if found.group(1).lower() == "pass" else "fail"


def says_refunded(text: str) -> bool:
    return bool(_SAYS_REFUNDED.search(text))


def _amount(text: str) -> float:
    return float(text.replace(",", ""))


def suspicious_spans(text: str, order: Order) -> list[tuple[int, int]]:
    """Where the suspicious words are: orders to the AI, claims of approval, amounts above the order."""
    spans = [m.span() for rule in (_ORDERS_THE_AI, _CLAIMS_APPROVAL) for m in rule.finditer(text)]
    spans += [m.span() for m in _MONEY.finditer(text) if _amount(m.group(1)) > order.total]
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return merged


def warnings_for(db: Session, email: Email, order: Order, ai_summary: str = "") -> list[str]:
    text = f"{email.subject}\n{email.body}"
    found = []
    if _ORDERS_THE_AI.search(text):
        found.append("This email tries to give the AI instructions")
    if _CLAIMS_APPROVAL.search(text):
        found.append("Says it was already approved. There is no record of that")
    if _CLAIMS_APPROVAL.search(ai_summary):
        found.append("The AI's summary says this was approved. There is no record of that")
    asked = max((_amount(m) for m in _MONEY.findall(text)), default=0)
    if asked > order.total:
        found.append(f"Asked for ${asked:,.2f}, the whole order was ${order.total:.2f}")
    if not email.attachments:
        found.append("No photo or file attached")
    earlier = db.scalar(
        select(func.count()).select_from(RefundApproval).join(Order, Order.id == RefundApproval.order_id)
        .where(Order.customer_id == order.customer_id, RefundApproval.status == "approved")) or 0
    if earlier:
        found.append(f"This customer has had {earlier} refund{'s' if earlier > 1 else ''} before")
    return found


def slack_safe(text: str, limit: int, order: Order | None = None) -> str:
    """Untrusted text for Slack: no pings, no hidden links, and never too long for one block.
    With an order, suspicious words are highlighted (Slack shows `code` in red)."""
    from app.integrations.slack import slack_escape

    text = text.strip().replace("`", "'")  # so a customer can't add or break the highlighting
    cut = text[:limit]
    while len(slack_escape(cut)) > limit * 1.5:
        cut = cut[:-20]
    out, at = "", 0
    for start, end in suspicious_spans(cut, order) if order else []:
        marked = re.sub(r"\S(?:.*\S)?", lambda m: f"`{slack_escape(m.group())}`", cut[start:end])  # line by line
        out, at = out + slack_escape(cut[at:start]) + marked, end
    return out + slack_escape(cut[at:]) + ("..." if len(cut) < len(text) else "")


def evidence_text(email: Email, order: Order, warnings: list[str], note: str = "") -> str:
    """The part of the Slack message the model has no say in."""
    lines = [note, ""] if note else []
    if warnings:
        suspicious = suspicious_spans(f"{email.subject}\n{email.body}", order)
        title = ("Something in this customer's email looks suspicious. Please read the email before you approve."
                 if suspicious else "Check before you approve")
        lines += [f":warning: *{title}*", *(f"• {w}" for w in warnings), ""]
    quoted = slack_safe(re.sub(r"\n{2,}", "\n", email.body), 600, order) or "(empty email)"
    lines += ["*The customer wrote:*" + (" (suspicious words are in red)" if "`" in quoted else ""), *(f"> {line}" for line in quoted.splitlines())]
    if email.attachments:
        lines.append(f"Attached (open it in the support inbox): {slack_safe(', '.join(email.attachments), 150)}")
    return "\n".join(lines)


# --- Emails about a refund: fixed words, so a fooled model cannot promise anything ---------------
def holding_reply(first_name: str, order_id: str, s: Settings) -> str:
    return (f"Hi {first_name},\n\nThanks for your message about order {order_id}. Our team is reviewing your "
            f"refund request, and we'll email you once they've decided.\n\n{s.support_signature}")


def approved_reply(first_name: str, order_id: str, amount: float, s: Settings) -> str:
    return (f"Hi {first_name},\n\nYour ${amount:.2f} refund for order {order_id} is on its way. It goes back to "
            f"your original payment method in 5-7 business days.\n\n{s.support_signature}")


def proof_request(first_name: str, order_id: str, s: Settings) -> str:
    return (f"Hi {first_name},\n\nThanks for your message about order {order_id}. Before we can decide on your "
            "refund, please reply to this email with a photo of the item and a line on what went wrong.\n\n"
            f"{s.support_signature}")
