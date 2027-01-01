"""Deadlines and the lateness judgement, with the instant as an input (#749, #817, ADR-046).

Nothing here reads a clock: the caller passes ``now`` (the participant's clock reading)
or the instant an event was recorded. ``docs/reference/time-axes.md`` explains the two
time axes.
"""

from __future__ import annotations

from datetime import datetime, timedelta


def is_late(
    event_time: datetime, recorded_at: datetime, event_due_at: datetime, due_at: datetime
) -> bool:
    """True if an event concluded at *event_time* and recorded at *recorded_at* is late.

    Late when it concluded at or after the deadline *event_due_at* (the same answer
    everywhere: both times travel with the events), or was recorded at or after *due_at*,
    the deadline plus the allowed lateness (on the clock of the participant that recorded
    it). Ties count as late: decisions compare instants, not delivery order.
    """
    return event_time >= event_due_at or recorded_at >= due_at


def processing_due(now: datetime, seconds: float) -> datetime:
    """When a *seconds* processing-time deadline falls, recorded at *now* on the owner's clock."""
    return now + timedelta(seconds=seconds)


def event_due(
    first_created_at: datetime, seconds: float, allowed_lateness: timedelta
) -> tuple[datetime, datetime]:
    """``(due_at, event_due_at)`` of a *seconds* event-time deadline.

    *event_due_at* runs from the first event's ``created_at``; *due_at*, when the owner
    compensates, adds the *allowed_lateness*.
    """
    event_due_at = first_created_at + timedelta(seconds=seconds)
    return event_due_at + allowed_lateness, event_due_at
