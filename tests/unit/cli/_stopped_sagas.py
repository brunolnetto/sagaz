"""Sagas that stop after a pivot, recorded for the listing tests (#674).

``order`` is reserve -> charge (the pivot) -> ship, and ship fails. Without a recovery
handler the saga ends ``partially_committed``; with one that asks for a person it stops
in ``forward_recovery``. ``record`` runs a set of them in two tenants, and one that
completes, in a saga storage or on a unified saga log.
"""

from __future__ import annotations

from typing import Any

from sagaz import RecoveryAction, Saga, SagaFailedError, action, compensate, forward_recovery
from sagaz.core.config import SagaConfig

#: (saga id, tenant, outcome) of what ``record`` runs.
RUNS = [
    ("p-1", "default", "partially_committed"),
    ("p-2", "default", "partially_committed"),
    ("f-1", "default", "forward_recovery"),
    ("ok-1", "default", "completed"),
    ("p-acme", "acme", "partially_committed"),
    ("f-acme", "acme", "forward_recovery"),
]


def order(outcome: str, *, storage: Any = None, log: Any = None) -> Saga:
    """An order saga that ends in *outcome*, kept in *storage* or on *log*."""

    class Order(Saga):
        saga_name = "order"

        if log is not None:

            class Meta:
                storage_layout = "unified"
                saga_log = log

        @action("reserve")
        async def reserve(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return {"reserved": True}

        @compensate("reserve")
        async def release(self, ctx: dict[str, Any]) -> None: ...

        @action("charge", depends_on=["reserve"], pivot=True)
        async def charge(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return {"charged": True}

        @action("ship", depends_on=["charge"])
        async def ship(self, ctx: dict[str, Any]) -> None:
            if outcome != "completed":
                msg = "no truck"
                raise RuntimeError(msg)

        if outcome == "forward_recovery":

            @forward_recovery("ship")
            async def recover(self, ctx: dict[str, Any], error: Exception) -> RecoveryAction:
                return RecoveryAction.MANUAL_INTERVENTION

    config = SagaConfig(storage=storage, metrics=False, logging=False, default_max_retries=0)
    return Order(config=config)


async def record(*, storage: Any = None, log: Any = None) -> None:
    """Run every saga of ``RUNS``."""
    for saga_id, tenant, outcome in RUNS:
        saga = order(outcome, storage=storage, log=log)
        try:
            await saga.run({"order": saga_id}, saga_id=saga_id, tenant=tenant)
        except SagaFailedError as failure:
            assert failure.status.value == outcome
