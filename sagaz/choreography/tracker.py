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
from datetime import timedelta
from typing import TYPE_CHECKING

from sagaz.choreography import _lateness
from sagaz.choreography._fold import LogFolds, stored_events
from sagaz.choreography._fold import change as _change
from sagaz.choreography._listener_dispatch import INLINE, ListenerDispatch
from sagaz.choreography._observe import DEFAULT_LISTENER_TIMEOUT, Listeners
from sagaz.choreography._transaction import (  # re-exported: their public home stays here
    TransactionStatus,
    _as_timedelta,
    _blank,
    _completed_view,
    _row_ended_at,
    _transition,
    load_status,
    stalled_view,
    status_from_log,
)
from sagaz.choreography._transaction_hooks import Change
from sagaz.choreography.events import AbstractEventBus, Event
from sagaz.core import _checks
from sagaz.core.storage.saga_log._model import LogWrite
from sagaz.core.tenant import tenant_scope
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.listeners import SagaListener
    from sagaz.core.storage.interfaces import SagaStorage
    from sagaz.core.storage.saga_log import SagaLogStore

from sagaz.choreography._status import (  # re-exported: their public home stays here
    COMPENSATING,
    COMPLETED,
    EXECUTING,
    FAILED,
    PARTIALLY_COMMITTED,
    RECORD_NAME,
    ROLLED_BACK,
)
from sagaz.choreography._status import ENDED as ENDED
from sagaz.choreography._status import OLD_ROLLED_BACK as OLD_ROLLED_BACK
from sagaz.choreography._status import transaction_status as transaction_status
from sagaz.choreography._transaction import STALLED as STALLED

_SAGA_STATUS = {
    EXECUTING: SagaStatus.EXECUTING,
    COMPLETED: SagaStatus.COMPLETED,
    COMPENSATING: SagaStatus.COMPENSATING,
    ROLLED_BACK: SagaStatus.ROLLED_BACK,
    PARTIALLY_COMMITTED: SagaStatus.PARTIALLY_COMMITTED,
    FAILED: SagaStatus.FAILED,
}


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
