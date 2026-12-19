"""What the lead agent talks to, plus the shared helpers for its records."""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.db import utcnow
from app.integrations.base import FakeInbox, FakeNotifier, Inbox, Notifier
from app.leads.models import LeadEvent
from app.leads.sheet import FakeLeadSheet, LeadSheet

# One lead at a time. The Gmail poller, the scheduler and Slack clicks run on
# different threads; this stops a follow-up firing while the lead's reply is
# being handled, or two clicks racing. Volume is low, so one lock is enough.
LEAD_LOCK = threading.RLock()


@dataclass
class LeadServices:
    inbox: Inbox
    notifier: Notifier
    sheet: LeadSheet


def fake_lead_services(inbox: FakeInbox | None = None) -> LeadServices:
    return LeadServices(inbox=inbox or FakeInbox(), notifier=FakeNotifier(), sheet=FakeLeadSheet())


def add_event(db: Session, lead_id: int, code: str, actor: str = "agent", ok: bool = True,
              run_id: int | None = None, commit: bool = True, **data) -> LeadEvent:
    event = LeadEvent(lead_id=lead_id, code=code, actor=actor, ok=int(ok), run_id=run_id,
                      data=json.dumps(data, default=str), at=utcnow())
    db.add(event)
    if commit:
        db.commit()
    return event


def alias_address(own_address: str, tag: str) -> str:
    """brewline.support@gmail.com + wholesale -> brewline.support+wholesale@gmail.com"""
    if not own_address or "@" not in own_address or not tag:
        return ""
    local, domain = own_address.split("@", 1)
    return f"{local.split('+')[0]}+{tag}@{domain}"


def cost_usd(input_tokens: int, output_tokens: int, s) -> float:
    return round(input_tokens * s.price_input_per_mtok / 1e6 + output_tokens * s.price_output_per_mtok / 1e6, 5)
