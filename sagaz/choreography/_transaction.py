"""What the tracker knows of one choreographed transaction, and how it is read back.

:class:`TransactionStatus` is the fold of a transaction's events (ADR-029); the functions
read it from a saga storage (:func:`load_status`) or project it from the unified saga
log (:func:`status_from_log`), and tell a stalled one (:func:`stalled_view`). Moved out of
:mod:`sagaz.choreography.tracker`, which re-exports them: import them from there.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import sagaz.core._checks as _checks
from sagaz.choreography._causal import causal_order, end_at, start_at
from sagaz.choreography._causal import entry as event_entry
from sagaz.choreography._fold import extend, fold_log, started_at
from sagaz.choreography._status import (
    COMPENSATING,
    COMPLETED,
    ENDED,
    EXECUTING,
    FAILED,
    FORWARD_RECOVERY,
    PARTIALLY_COMMITTED,
    RECORD_NAME,
    ROLLED_BACK,
    transaction_status,
)
from sagaz.choreography._stops_fold import RECOVERY, fold, open_stops
from sagaz.choreography.events import COMPENSATE, COMPENSATED, PIVOTED, Event
from sagaz.core.storage.saga_log._model import Transaction, ended_at

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces import SagaStorage
    from sagaz.core.storage.saga_log import SagaLogStore


#: Reported (never stored) for an executing transaction with no recent event (#449).
STALLED = "stalled"


@dataclass
class TransactionStatus:
    """What is known about one choreographed transaction.

    ``events`` are in causal order (#748): an event after its cause, unrelated events
    in the order they were recorded. One that arrived before its cause carries
    ``"cause_pending": True`` until the cause arrives. ``started_at`` and
    ``ended_at`` are the event times (ISO 8601) of the events that started and
    ended the transaction in causal terms; ``ended_at`` is ``None`` until it ends.
    ``event_count`` is how many events were folded: a saga storage keeps only some of
    them (#738, ``_fold.stored_events``).
    """

    correlation_id: str
    tenant_id: str = "default"
    status: str = EXECUTING
    events: list[dict[str, Any]] = field(default_factory=list)
    participants: list[str] = field(default_factory=list)
    failure: dict[str, Any] | None = None
    compensated_by: dict[str, dict[str, Any]] = field(default_factory=dict)
    completion_seen: bool = False
    #: The pivots that completed, as their participants announced them (#571).
    pivots: list[dict[str, Any]] = field(default_factory=list)
    #: Stops for forward recovery by ``stop_id``, as their notices say, and the fact that
    #: answered each (#665).
    stops: dict[str, dict[str, Any]] = field(default_factory=dict)
    answers: dict[str, dict[str, Any]] = field(default_factory=dict)
    started_at: str | None = None
    ended_at: str | None = None
    event_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TransactionStatus:
        status = cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        status.status = transaction_status(status.status)  # stored before 2.6.0
        if "event_count" not in data:  # stored before #738, or #748: in arrival order
            status.events = causal_order(status.events)
            status.event_count = len(status.events)
        status.started_at = status.started_at or start_at(status.events)
        status.ended_at = status.ended_at or end_at(status.events, status.status, ())
        return status

    def apply(
        self, event: Event, completion_events: frozenset[str], recorded_at: datetime | None = None
    ) -> None:
        """Fold one event, recorded at *recorded_at* unless a store recorded it (#750)."""
        dropped = self.event_count > len(self.events)  # a record keeps some (#738)
        self.events = extend(self.events, event_entry(event, recorded_at), dropped)
        self.event_count = max(self.event_count, len(self.events) - 1) + 1
        self._note_participant(event)
        if event.event_type == COMPENSATE:
            self.failure = self.failure or dict(event.data)
        elif event.event_type == COMPENSATED:
            participant = event.data.get("participant") or event.source or "?"
            self.compensated_by[participant] = merged(self.compensated_by.get(participant), event)
        elif event.event_type == PIVOTED:
            if dict(event.data) not in self.pivots:
                self.pivots.append(dict(event.data))
        elif event.event_type in RECOVERY:
            fold(self, event)
        elif event.event_type in completion_events:
            self.completion_seen = True
        self.status = self._derive()
        self.started_at = started_at(self.events, self.started_at, dropped)
        self.ended_at = end_at(self.events, self.status, completion_events)

    def initiators(self) -> list[str]:
        """The participants that started the transaction: sources of uncaused events."""
        found: list[str] = []
        for seen in self.events:
            source = seen.get("source")
            first = seen.get("causation_id") is None and seen["event_type"] != COMPENSATE
            if first and source and source not in found:
                found.append(source)
        return found

    def _note_participant(self, event: Event) -> None:
        """Participants are the sources of business events (not of control events)."""
        control = event.event_type in (COMPENSATE, COMPENSATED, PIVOTED)
        business = not control and event.event_type not in RECOVERY
        if business and event.source and event.source not in self.participants:
            self.participants.append(event.source)

    def _derive(self) -> str:
        """Status from the facts gathered so far, whatever order events arrived in."""
        if self.failure is None:
            if open_stops(self):  # before a completion: a person decides first (#665)
                return FORWARD_RECOVERY
            return COMPLETED if self.completion_seen else EXECUTING
        failed_participant = self.failure.get("participant")
        expected = {p for p in self.participants if p != failed_participant}
        if not expected <= set(self.compensated_by):
            return COMPENSATING
        if any(report.get("failed") for report in self.compensated_by.values()):
            return FAILED
        # A pivot stays done: the transaction was undone only up to it (#571, ADR-023).
        return PARTIALLY_COMMITTED if self.pivots else ROLLED_BACK


#: The lists of a ``choreography.compensated`` report: the event types of the actions.
_REPORTED = ("undone", "failed", "kept")


def merged(before: dict[str, Any] | None, report: Event) -> dict[str, Any]:
    """A participant's compensation *report* merged into the one it sent *before*, if any.

    A participant sends a second report when it undid an action late (#676): its handler
    completed after the participant compensated. Its actions add up, in either order;
    the report says ``late`` if one of them does.
    """
    data = dict(report.data)
    if before is None:
        return data
    out = {**before, **data}
    for key in _REPORTED:
        out[key] = list(dict.fromkeys([*before.get(key, ()), *data.get(key, ())]))
    if before.get("late") or data.get("late"):
        out["late"] = True
    return out


def _row_ended_at(current: Transaction, status: TransactionStatus, event: Event) -> datetime | None:
    """When the transaction row ended: the event time of the event that ended it
    causally (#748), never before it started (#653: services have different clocks)."""
    if status.status not in ENDED:
        return None
    observed = datetime.fromisoformat(status.ended_at) if status.ended_at else event.created_at
    return ended_at(current.started_at, observed)


def _transition(current: Any, status: TransactionStatus, event: Event) -> Any:
    """The lifecycle event recording *current*'s move to *status*.

    It is caused by the causally last log event the projection folded: on an
    in-process bus, handlers may have logged later events before *event* is
    observed. A move to an end happened when the transaction ended (#748).
    """
    from sagaz.core.storage.saga_log import status_changed

    last = status.events[-1] if status.events else {"event_id": event.event_id}
    at = status.ended_at or last.get("at")
    return status_changed(
        current.transaction_id,
        status.status,
        current.status,
        source=current.initiator,  # the row's owner, who may update it
        causation_id=last["event_id"],
        occurred_at=datetime.fromisoformat(at) if at else event.created_at,
    )


def _as_timedelta(value: timedelta | float | None) -> timedelta | None:
    """*stall_after* as a ``timedelta``; refused if it is negative (#731)."""
    if value is None:
        return None
    seconds = value.total_seconds() if isinstance(value, timedelta) else value
    _checks.number("stall_after", seconds, inclusive=True)  # 0: anything executing
    return value if isinstance(value, timedelta) else timedelta(seconds=value)


def stalled_view(
    status: TransactionStatus | None,
    stall_after: timedelta | float | None,
    now: datetime | None = None,
) -> TransactionStatus | None:
    """*status*, reported as ``"stalled"`` if it is executing with no event for *stall_after*."""
    limit = _as_timedelta(stall_after)
    if status is None or limit is None or status.status != EXECUTING or not status.events:
        return status
    last = max(datetime.fromisoformat(e["at"]) for e in status.events)
    if (now or datetime.now(UTC)) - last <= limit:
        return status
    return replace(status, status=STALLED)


async def status_from_log(
    log: SagaLogStore, correlation_id: str, completion_events: frozenset[str] | tuple[str, ...] = ()
) -> TransactionStatus | None:
    """A transaction's status projected from the unified saga log (ADR-041).

    Folds the transaction's log entries like the tracker folds bus events. If no
    completion event is configured here, a transaction whose row a tracker
    already marked ``completed`` is reported as completed.
    """
    fold = await fold_log(log, correlation_id, frozenset(completion_events), _blank)
    if fold is None:
        return None
    return _completed_view(fold.status, await log.get_transaction(correlation_id))


def _blank(correlation_id: str, tenant_id: str) -> TransactionStatus:
    return TransactionStatus(correlation_id, tenant_id=tenant_id)


def _completed_view(status: TransactionStatus, row: Transaction | None) -> TransactionStatus:
    """*status*, completed if a tracker already marked the *row* so and it is executing."""
    if row is None or row.status != COMPLETED or status.status != EXECUTING:
        return status
    ended = row.ended_at.isoformat() if row.ended_at is not None else None
    return replace(status, status=COMPLETED, ended_at=ended)


async def load_status(storage: SagaStorage, correlation_id: str) -> TransactionStatus | None:
    """Read a transaction's status from *storage* (current tenant scope)."""
    record = await storage.load_saga_state(correlation_id)
    if not record or record.get("saga_name") != RECORD_NAME:
        return None
    return TransactionStatus.from_dict(record.get("context") or {})
