"""The ``SagaLogStore`` interface (ADR-041)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Collection
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from sagaz.core.storage._error_metrics import InstrumentedStorage
from sagaz.core.storage.saga_log._model import (
    Activity,
    Deadline,
    ExportBatch,
    LogEvent,
    LogWrite,
    Participant,
    Snapshot,
    SnapshotKind,
    Transaction,
)
from sagaz.core.storage.saga_log._summary import attention_summary, idle_summary

if TYPE_CHECKING:
    from sagaz.core.storage._saga_attention import SagaAttentionRow
    from sagaz.core.storage._saga_idle import SagaIdleRow
    from sagaz.core.storage.interfaces import OutboxStorage


class SagaLogStore(InstrumentedStorage, ABC, store="saga_log"):
    """Storage of the unified saga log, for orchestrated and choreographed sagas.

    Every operation acts in the current tenant scope (ADR-020); reads in the
    system scope span all tenants.
    """

    # -- writes ------------------------------------------------------------------

    @abstractmethod
    async def write(self, batch: LogWrite) -> list[LogEvent]:
        """Apply *batch* atomically; return its events with their sequences.

        Raises ``ConcurrencyError`` if ``batch.status`` expects another version.
        """

    @abstractmethod
    async def register_participant(self, participant: Participant) -> None:
        """Add or update a participant (and the database role it writes as)."""

    @abstractmethod
    async def claim_delivery(self, participant: str, event_id: str) -> bool:
        """Record that *participant* consumed *event_id*: True the first time only."""

    async def lease_delivery(self, participant: str, event_id: str, lease: timedelta) -> bool:
        """Reserve *event_id* for *participant* for *lease* while it is handled (#561).

        True if it was never seen or an earlier reservation expired; False if it
        is reserved or finished. This default never expires a reservation: it is
        :meth:`claim_delivery` (at most once).
        """
        return await self.claim_delivery(participant, event_id)

    async def finish_delivery(self, participant: str, event_id: str) -> None:
        """Mark *event_id* consumed by *participant* for good."""

    async def release_delivery(self, participant: str, event_id: str) -> None:
        """Drop *participant*'s reservation of *event_id* if it is not finished (#700).

        A handler that failed calls it, so that the redelivery is handled at once
        instead of after the lease. A finished delivery stays.
        """
        raise NotImplementedError(type(self).__name__)

    async def delete_deliveries(
        self, participant: str | None, before: datetime, *, keep_prefix: str | None = None
    ) -> int:
        """Delete *participant*'s finished deliveries recorded before *before* (#700).

        ``None`` deletes those of every participant (#696). Only in the current tenant;
        a reserved delivery (being handled) is never deleted, nor one whose event id
        starts with *keep_prefix*. Returns how many were deleted. A redelivery of a
        deleted event is handled again.
        """
        raise NotImplementedError(type(self).__name__)

    @abstractmethod
    async def save_snapshot(self, snapshot: Snapshot) -> None:
        """Store *snapshot* (replacing one at the same sequence and kind)."""

    @abstractmethod
    async def claim_due_deadlines(
        self, owners: Collection[str], now: datetime, lease: timedelta, limit: int = 100
    ) -> list[Deadline]:
        """Claim deadlines of *owners* due at *now*, in every tenant, for *lease*."""

    async def deadline(self, owner: str, transaction_id: str) -> Deadline | None:
        """*owner*'s deadline for *transaction_id* in the current tenant, if any (#749).

        This default has none: a store without it supports processing-time deadlines only.
        """
        return None

    async def claim_deadline(
        self, owner: str, transaction_id: str, now: datetime, lease: timedelta
    ) -> bool:
        """Claim *owner*'s deadline for *transaction_id* for *lease*, if not claimed at *now*.

        True if this caller claimed it: it then publishes the compensation (#749).
        """
        return False

    async def suspend_deadline(self, owner: str, transaction_id: str, at: datetime) -> bool:
        """Suspend *owner*'s deadline for *transaction_id* at *at* (#665, ADR-045).

        A suspended deadline is not claimed. True if this call suspended it; False if it
        has none, or it was suspended already (the first suspension's time is kept).
        """
        raise NotImplementedError(type(self).__name__)

    async def resume_deadline(
        self, owner: str, transaction_id: str, at: datetime
    ) -> Deadline | None:
        """Resume a suspended deadline at *at*, with the budget that remained (#665).

        Its due times move later by how long it was suspended. Returns the deadline as
        resumed, or None if it has none or it was not suspended.
        """
        raise NotImplementedError(type(self).__name__)

    async def claim_activity(self, activity: Activity) -> Activity:
        """Insert *activity* unless its transaction has one with its id; return the stored one.

        An atomic insert-if-absent (#665): of concurrent claims of one id, exactly one is
        stored, and every caller reads that one back. It is not dropped by a ``guard``.
        """
        raise NotImplementedError(type(self).__name__)

    def keeps_stops(self) -> bool:
        """True if this store implements what a choreography's stops need (#665).

        :meth:`claim_activity`, :meth:`suspend_deadline` and :meth:`resume_deadline`.
        """
        kind = type(self)
        return all(
            getattr(kind, name) is not getattr(SagaLogStore, name)
            for name in ("claim_activity", "suspend_deadline", "resume_deadline")
        )

    @abstractmethod
    def outbox_storage(self) -> OutboxStorage:
        """An ``OutboxStorage`` over the outbox this store writes ``LogWrite.publish`` to.

        Give it to an ``OutboxWorker`` (or use it with CDC) to relay the messages.
        """

    # -- reads -------------------------------------------------------------------

    @abstractmethod
    async def get_transaction(self, transaction_id: str) -> Transaction | None: ...

    @abstractmethod
    async def list_transactions(
        self,
        *,
        flow: str | None = None,
        coordination: str | None = None,
        status: str | None = None,
        limit: int = 1000,
    ) -> list[Transaction]:
        """Transactions, newest first."""

    @abstractmethod
    async def activities(self, transaction_id: str) -> list[Activity]:
        """The transaction's activities, oldest first."""

    @abstractmethod
    async def events(self, transaction_id: str, after_sequence: int = 0) -> list[LogEvent]:
        """The transaction's log entries after *after_sequence*, in order."""

    @abstractmethod
    async def latest_snapshot(
        self, transaction_id: str, kind: SnapshotKind = SnapshotKind.PROJECTION
    ) -> Snapshot | None: ...

    @abstractmethod
    async def participants(self) -> list[Participant]: ...

    # -- monitoring (SagaStallMonitor, #630) -----------------------------------------

    async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
        """Idle time of the orchestrated transactions ``executing``/``compensating``.

        One row per (flow, status); idle is the time since the transaction's last
        write (``_summary``). The current scope; every tenant in the system scope.
        """
        return await idle_summary(self, stall_after)

    async def saga_attention_summary(self) -> list[SagaAttentionRow]:
        """The orchestrated transactions ``partially_committed``/``forward_recovery``.

        One row per (flow, status). The current scope; every tenant in the system scope.
        """
        return await attention_summary(self)

    # -- lifecycle -----------------------------------------------------------------

    # -- export (ADR-013) --------------------------------------------------------

    async def read_committed(self, after: str | None = None, limit: int = 500) -> ExportBatch:
        """Committed events of every tenant after *after*, in an order no later
        commit can be inserted before (call in ``system_scope()`` under RLS)."""
        raise NotImplementedError(type(self).__name__)

    async def load_cursor(self, name: str) -> str | None:
        """The position the exporter *name* acknowledged last."""
        raise NotImplementedError(type(self).__name__)

    async def save_cursor(self, name: str, position: str) -> None:
        """Remember *position* as acknowledged by the exporter *name*."""
        raise NotImplementedError(type(self).__name__)

    async def close(self) -> None:
        """Release connections."""

    async def __aenter__(self) -> SagaLogStore:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()
