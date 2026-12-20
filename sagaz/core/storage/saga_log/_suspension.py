"""A deadline suspended while a stop for forward recovery waits for a person (#665).

ADR-045, section 5: a stop suspends its transaction's deadline, so the deadline does not
compensate around the person asked to decide. When the last open stop is resumed, the
deadline resumes with the budget it had left: its due times move later by how long it
was suspended. Also the error of a claim another write won (:func:`claimed`).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

from sagaz.core.storage.saga_log._model import Activity, ConcurrencyError, Deadline


def claimed(activity: Activity) -> ConcurrencyError:
    """Another write stored *activity* first: ``LogWrite.claims`` writes nothing (#906)."""
    return ConcurrencyError(f"activity {activity.activity_id!r} is claimed already")


def resumed_deadline(deadline: Deadline, at: datetime) -> Deadline:
    """*deadline*, suspended, resumed at *at* with the budget it had left.

    Its due times move later by how long it was suspended, never earlier, whatever the
    clock did. A deadline that is not suspended is returned as it is.
    """
    if deadline.suspended_at is None:
        return deadline
    held = max(at - deadline.suspended_at, timedelta(0))
    event_due = None if deadline.event_due_at is None else deadline.event_due_at + held
    return replace(
        deadline, due_at=deadline.due_at + held, event_due_at=event_due, suspended_at=None
    )
