"""Where a :class:`~sagaz.core.recovery_worker.RecoveryWorker` finds runs (#971, 3.0).

A saga class records its runs in the saga log (ADR-041). It answers the worker's three
questions: which runs have a status, what status one has now, and the record a
``max_wait`` check reads (its stop and when it was last stored).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from sagaz.core.storage.saga_log import Coordination

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga
    from sagaz.core.storage.saga_log import SagaLogStore
    from sagaz.core.types import SagaStatus


class Runs(Protocol):
    """The runs of some saga classes, as the worker reads them."""

    @property
    def key(self) -> int:
        """Identifies the store: classes that share it are listed once."""
        ...

    async def listed(self, status: SagaStatus, limit: int) -> list[dict[str, Any]]:
        """``saga_id``, ``saga_name`` and ``tenant_id`` of runs in *status* (system scope)."""
        ...

    async def status_of(self, saga_id: str) -> str:
        """The run's status now, read in its tenant; empty if it has none."""
        ...

    async def record(self, saga_id: str) -> dict[str, Any]:
        """``metadata.forward_recovery`` and ``updated_at`` of a stopped run."""
        ...


@dataclass
class LogRuns:
    log: SagaLogStore

    @property
    def key(self) -> int:
        return id(self.log)

    async def listed(self, status: SagaStatus, limit: int) -> list[dict[str, Any]]:
        found = await self.log.list_transactions(
            coordination=str(Coordination.ORCHESTRATED), status=status.value, limit=limit
        )
        return [
            {"saga_id": t.transaction_id, "saga_name": t.flow, "tenant_id": t.tenant_id}
            for t in found
        ]

    async def status_of(self, saga_id: str) -> str:
        transaction = await self.log.get_transaction(saga_id)
        return "" if transaction is None else transaction.status

    async def record(self, saga_id: str) -> dict[str, Any]:
        transaction = await self.log.get_transaction(saga_id)
        if transaction is None:
            return {}
        stops = [
            e.payload
            for e in await self.log.events(saga_id)
            if e.event_type == "SagaStoppedForRecovery"
        ]
        stop = stops[-1] if stops else {}
        metadata = {
            "forward_recovery": {
                "failed_step": stop.get("failed_step", ""),
                "reversible": stop.get("reversible") is True,
            }
        }
        return {"metadata": metadata if stops else {}, "updated_at": transaction.updated_at}


def runs_of(saga: Saga) -> Runs | None:
    """Where *saga*'s class records its runs: its saga log, else none."""
    from sagaz.core.storage.event_store.recorder import event_sourcing_settings
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore

    settings = event_sourcing_settings(saga)
    store = settings[0] if settings else None
    if isinstance(store, SagaLogEventStore):
        return LogRuns(store.log)
    return None
