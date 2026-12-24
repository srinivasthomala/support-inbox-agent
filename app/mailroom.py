"""One Gmail inbox, two agents.

The poller fetches new mail once and hands each email to the right agent:
anything in a thread the lead agent owns, or sent to the wholesale alias
(brewline.support+wholesale@gmail.com), goes to the lead follow-up agent;
everything else goes to the support inbox agent, exactly as before.
"""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from app.config import Settings
from app.integrations.base import Services
from app.leads.pipeline import is_lead_email, process_lead_email
from app.leads.services import LeadServices
from app.pipeline import mark_failed, process_email, recover_interrupted

logger = logging.getLogger(__name__)


def process_mail(db: Session, support: Services, leads: LeadServices, client, s: Settings,
                 own_address: str = "") -> dict[str, int]:
    handled = {"support": 0, "leads": 0}
    try:
        recover_interrupted(db, support)
    except Exception:  # Slack or Gmail is down: new mail still gets handled, and the next poll tries again
        logger.exception("could not recover interrupted emails")
        db.rollback()
    for email in support.inbox.fetch_new():
        try:
            if is_lead_email(db, email, s):
                if process_lead_email(db, email, leads, client, s, own_address) is not None:
                    handled["leads"] += 1
                continue
        except Exception:  # routing itself failed: fall through to the support agent's error path
            logger.exception("routing failed for %s", email.message_id)
            db.rollback()
        try:
            if process_email(db, email, support, client, s, own_address) is not None:
                handled["support"] += 1
        except Exception:
            # Same as the support agent's own loop: stays claimed, a person is told.
            logger.exception("failed to process %s", email.message_id)
            db.rollback()
            try:
                support.notifier.post_escalation(
                    f"*Processing error* for {email.sender_email} / {email.subject}. Please handle manually.")
                support.inbox.mark_processed(email.message_id)
                mark_failed(db, email.message_id)
            except Exception:
                logger.exception("could not alert about %s", email.message_id)
    return handled
