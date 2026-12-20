"""The stops of a transaction, as the tracker folds them (#906, ADR-045 section 4).

A ``choreography.stopped`` notice opens a stop; the fact that answers it closes it. While
one is open the transaction waits for a person, even if another branch completed it.
"""

from __future__ import annotations

from typing import Any, Protocol

from sagaz.choreography.events import RESOLVED, RESUMED, STOPPED, Event
from sagaz.core._choreography_status import FORWARD_RECOVERY, PARTIALLY_COMMITTED
from sagaz.core.events import RESOLUTIONS
from sagaz.core.storage.saga_log._model import RECOVERY_EVENTS

#: A choreography's forward recovery events: no participant's business events.
RECOVERY = RECOVERY_EVENTS


class Stopped(Protocol):
    """What the fold reads and writes of a ``TransactionStatus`` (no import: no cycle)."""

    stops: dict[str, dict[str, Any]]
    answers: dict[str, dict[str, Any]]


def fold(status: Stopped, event: Event) -> None:
    """Fold the recovery *event* into *status*, once per stop."""
    stop_id = str(event.data.get("stop_id") or event.event_id)
    if event.event_type == STOPPED:
        status.stops.setdefault(stop_id, dict(event.data))
    elif event.event_type in (RESUMED, RESOLVED):
        status.answers.setdefault(stop_id, dict(event.data))


def resolution(status: Stopped) -> str | None:
    """The status a person ended the transaction in, if one did (#907).

    Two racing resolutions can win a stop each. If they differ, some work was declared
    left undone: ``partially_committed``.
    """
    found = {a["resolution"] for a in status.answers.values() if a.get("resolution")}
    found &= set(RESOLUTIONS)
    if len(found) > 1:
        return PARTIALLY_COMMITTED
    return found.pop() if found else None


def open_stops(status: Stopped) -> list[dict[str, Any]]:
    """The notices of the stops nothing answered yet, in the order they were seen."""
    return [stop for stop_id, stop in status.stops.items() if stop_id not in status.answers]


def error(stop: dict[str, Any]) -> str:
    """The error of the handler that stopped, ``Type: message``."""
    kind, message = stop.get("error_type") or "", stop.get("error_message") or ""
    return f"{kind}: {message}" if kind and message else kind or message or "stopped"


def derived(status: Stopped) -> str | None:
    """The status the stops and their answers give, before any completion (ADR-045 §4)."""
    return resolution(status) or (FORWARD_RECOVERY if open_stops(status) else None)


def waited(status: Stopped) -> str | None:
    """Why a person is, or was, needed: the open stop, or how they resolved it (#907)."""
    if (ended := resolution(status)) is not None:
        last = [a for a in status.answers.values() if a.get("resolution")][-1]
        note = f": {last['note']}" if last.get("note") else ""
        return f"resolved as {ended} by {last.get('resolved_by') or 'a person'}{note}"
    if not (stops := open_stops(status)):
        return None
    stopped = f"{stops[-1].get('participant')} stopped on {stops[-1].get('failed_event_type')}"
    return f"{stopped} for forward recovery: {error(stops[-1])}"
