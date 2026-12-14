"""Status of choreographed transactions, projected from their events (ADR-029, #56).

A :class:`ChoreographyTracker` listens to every event on the bus and keeps, per
correlation id, what happened: the events seen, the participants that emitted
them, a failure and the compensations reported. Because it only reads the event
stream, it needs no cooperation from the participants and there is a single
writer: run one tracker (for example next to ``sagaz choreography status``).

With a saga storage, each transaction is saved as a saga record named
``choreography`` in its tenant's scope, so any process can read it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sagaz.choreography import _lateness
from sagaz.choreography._causal import causal_order, end_at, start_at
from sagaz.choreography._causal import entry as event_entry
from sagaz.choreography._fold import LogFolds, extend, fold_log, started_at, stored_events
from sagaz.choreography._fold import change as _change
from sagaz.choreography._listener_dispatch import INLINE, ListenerDispatch
from sagaz.choreography._observe import DEFAULT_LISTENER_TIMEOUT, Listeners
from sagaz.choreography._transaction_hooks import Change
from sagaz.choreography.events import COMPENSATE, COMPENSATED, PIVOTED, AbstractEventBus, Event
from sagaz.core import _checks
from sagaz.core.storage.saga_log._model import LogWrite, Transaction, ended_at
from sagaz.core.tenant import tenant_scope
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.listeners import SagaListener
    from sagaz.core.storage.interfaces import SagaStorage
    from sagaz.core.storage.saga_log import SagaLogStore

from sagaz.choreography._status import (  # re-exported: their public home stays here
    COMPENSATING,
    COMPLETED,
    ENDED,
    EXECUTING,
    FAILED,
    PARTIALLY_COMMITTED,
    RECORD_NAME,
    ROLLED_BACK,
    transaction_status,
)
from sagaz.choreography._status import OLD_ROLLED_BACK as OLD_ROLLED_BACK

#: Reported (never stored) for an executing transaction with no recent event (#449).
STALLED = "stalled"
_SAGA_STATUS = {
    EXECUTING: SagaStatus.EXECUTING,
    COMPLETED: SagaStatus.COMPLETED,
    COMPENSATING: SagaStatus.COMPENSATING,
    ROLLED_BACK: SagaStatus.ROLLED_BACK,
    PARTIALLY_COMMITTED: SagaStatus.PARTIALLY_COMMITTED,
    FAILED: SagaStatus.FAILED,
}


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
            self.compensated_by[participant] = dict(event.data)
        elif event.event_type == PIVOTED:
            if dict(event.data) not in self.pivots:
                self.pivots.append(dict(event.data))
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
        """Participants are the sources of business events (not compensation reports)."""
        business = event.event_type not in (COMPENSATE, COMPENSATED, PIVOTED)
        if business and event.source and event.source not in self.participants:
            self.participants.append(event.source)

    def _derive(self) -> str:
        """Status from the facts gathered so far, whatever order events arrived in."""
        if self.failure is None:
            return COMPLETED if self.completion_seen else EXECUTING
        failed_participant = self.failure.get("participant")
        expected = {p for p in self.participants if p != failed_participant}
        if not expected <= set(self.compensated_by):
            return COMPENSATING
        if any(report.get("failed") for report in self.compensated_by.values()):
            return FAILED
        # A pivot stays done: the transaction was undone only up to it (#571, ADR-023).
        return PARTIALLY_COMMITTED if self.pivots else ROLLED_BACK


class ChoreographyTracker:
    """Projects every event on *bus* into per-transaction status.

    Parameters
    ----------
    bus:
        The bus to observe (subscribes to ``"*"`` on :meth:`start`).
    storage:
        Optional saga storage; without it the status is kept in memory.
    completion_events:
        Event types that complete a transaction successfully.
    stall_after:
        Report an executing transaction as ``"stalled"`` when its last event is
        older than this (a ``timedelta`` or seconds). The tracker only reports
        it; deadlines (``begin(..., deadline=...)``) compensate.
    listeners:
        ``SagaListener`` instances told about whole transactions, once each (#563):
        ``on_saga_start`` when the tracker first records a transaction,
        ``on_saga_complete`` when it becomes ``completed``, ``on_saga_failed`` when
        it becomes ``rolled_back`` or ``failed``. The saga name is ``"choreography"``;
        ``ctx`` holds the correlation id, tenant, ``initiators``, ``participants``
        and ``status``. The participants' own steps are the engine's listeners.
        Run one tracker: two would each tell their listeners.
    listener_timeout:
        Seconds an async listener call may take (default 5) before it is
        cancelled, logged and skipped; ``None`` waits as long as it takes.
    listener_dispatch, listener_queue_size, listener_drain_timeout:
        ``"queued"`` calls them off :meth:`observe`, via a bounded queue (#740); default inline.
    """

    def __init__(
        self,
        bus: AbstractEventBus,
        storage: SagaStorage | None = None,
        completion_events: tuple[str, ...] | frozenset[str] = (),
        stall_after: timedelta | float | None = None,
        saga_log: SagaLogStore | None = None,
        listeners: Iterable[SagaListener] = (),
        listener_timeout: float | None = DEFAULT_LISTENER_TIMEOUT,
        listener_dispatch: str = INLINE,
        listener_queue_size: int = 1000,
        listener_drain_timeout: float | None = 10.0,
    ) -> None:
        self._completion_events = frozenset(_checks.texts("completion_events", completion_events))
        self._stall_after = _as_timedelta(stall_after)
        self._bus = bus
        self._listeners = Listeners(listeners, listener_timeout)  # checks it (#731)
        self.listeners: list[SagaListener] = self._listeners.items
        # Observations in flight per transaction: its lock is dropped when none is.
        self._in_flight: dict[str, int] = {}
        self._dispatch = ListenerDispatch(
            self._listeners, listener_dispatch, listener_queue_size, listener_drain_timeout
        )
        self._log = saga_log
        self._folds = LogFolds(_blank)  # per transaction: its fold of the log so far (#738)
        self._storage = storage
        self._memory: dict[str, TransactionStatus] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def start(self) -> None:
        self._bus.subscribe("*", self.observe)

    async def stop(self) -> None:
        self._bus.unsubscribe("*", self.observe)
        await self._dispatch.stop()  # queued announcements are made, or logged

    async def _observe_log(self, event: Event) -> Change | None:
        """Unified log (ADR-041): the status is a projection of the log; keep the
        transaction row's status in step with it, and record each change as a
        ``TransactionStatusChanged`` lifecycle event, so that the log alone
        tells a choreographed transaction's status (ADR-013 exports it)."""
        from sagaz.core.storage.saga_log import ConcurrencyError, StatusChange

        log = self._log
        assert log is not None
        current = await log.get_transaction(event.saga_id or "")
        if current is None:
            return None
        folded = await self._folds.status(log, current, self._completion_events)
        if folded is None:
            return None
        status = _completed_view(folded, current)
        started = bool(status.events) and status.events[0]["event_id"] == event.event_id
        if current.status == status.status:
            return _change(started, status.status, status)
        change = StatusChange(
            current.transaction_id,
            status.status,
            current.version,
            ended_at=_row_ended_at(current, status, event),
        )
        try:
            await log.write(LogWrite(status=change, events=[_transition(current, status, event)]))
        except ConcurrencyError:  # another tracker moved it (and tells its listeners)
            return _change(started, status.status, status)
        return _change(started, current.status, status)

    async def observe(self, event: Event) -> None:
        """Record *event* in its transaction (events without a correlation id are ignored)."""
        if not event.saga_id:
            return
        key = event.saga_id
        lock = self._locks.setdefault(key, asyncio.Lock())
        self._in_flight[key] = self._in_flight.get(key, 0) + 1
        try:
            async with lock:
                with tenant_scope(event.tenant_id):
                    if self._log is not None:
                        change = await self._observe_log(event)
                    else:
                        change = await self._observe_stored(event)
        finally:
            self._in_flight[key] -= 1
            if not self._in_flight[key]:  # nobody else waits: the lock is not needed
                del self._in_flight[key]
                self._locks.pop(key, None)
        if change is not None and self.listeners:
            await self._dispatch.submit(change)

    async def _observe_stored(self, event: Event) -> Change | None:
        stored = await self._stored(event.saga_id or "")
        status = stored or TransactionStatus(event.saga_id or "", tenant_id=event.tenant_id)
        before = status.status if stored is not None else None
        status.apply(event, self._completion_events, _lateness.utcnow())  # the tracker's clock
        await self._save(status)
        return _change(stored is None, before, status)

    async def status(self, correlation_id: str) -> TransactionStatus | None:
        """The status of *correlation_id* in the current tenant scope, if known."""
        if self._log is not None:
            status = await status_from_log(self._log, correlation_id, self._completion_events)
            return stalled_view(status, self._stall_after)
        if self._storage is None:
            status = self._memory.get(correlation_id)
        else:
            status = await load_status(self._storage, correlation_id)
        return stalled_view(status, self._stall_after)

    async def _stored(self, correlation_id: str) -> TransactionStatus | None:
        if self._storage is None:
            return self._memory.get(correlation_id)
        return await load_status(self._storage, correlation_id)

    async def _save(self, status: TransactionStatus) -> None:
        if self._storage is None:
            self._memory[status.correlation_id] = status
            return
        await self._storage.save_saga_state(
            status.correlation_id,
            RECORD_NAME,
            _SAGA_STATUS[status.status],
            [],
            {**status.to_dict(), "events": stored_events(status.events, self._completion_events)},
        )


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
