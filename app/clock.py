"""One place to read the time, so tests and the demo-data script can move it.

Production code never sets anything here: ``now()`` is the real UTC time.
Tests and ``scripts/demo_data.py`` call ``travel(...)`` to jump ahead (for
example, two days, to make a follow-up come due) and ``reset()`` afterwards.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone

_offset = timedelta(0)
_frozen: datetime | None = None


def now() -> datetime:
    if _frozen is not None:
        return _frozen
    return datetime.now(timezone.utc) + _offset


def monotonic() -> float:
    """Seconds, for measuring durations. Follows ``travel`` when the clock is frozen."""
    if _frozen is not None:
        return _frozen.timestamp()
    return time.monotonic() + _offset.total_seconds()


def freeze(at: datetime) -> None:
    global _frozen
    _frozen = at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def travel(delta: timedelta) -> None:
    """Move the clock forward (frozen or not)."""
    global _offset, _frozen
    if _frozen is not None:
        _frozen = _frozen + delta
    else:
        _offset += delta


def reset() -> None:
    global _offset, _frozen
    _offset, _frozen = timedelta(0), None
