"""The stops of a transaction, as the tracker folds them (#906, ADR-045 section 4).

A ``choreography.stopped`` notice opens a stop; the fact that answers it closes it. While
one is open the transaction waits for a person, even if another branch completed it.
"""

from __future__ import annotations

from typing import Any, Protocol

from sagaz.choreography.events import STOPPED, Event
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


def open_stops(status: Stopped) -> list[dict[str, Any]]:
    """The notices of the stops nothing answered yet, in the order they were seen."""
    return [stop for stop_id, stop in status.stops.items() if stop_id not in status.answers]


def error(stop: dict[str, Any]) -> str:
    """The error of the handler that stopped, ``Type: message``."""
    kind, message = stop.get("error_type") or "", stop.get("error_message") or ""
    return f"{kind}: {message}" if kind and message else kind or message or "stopped"
