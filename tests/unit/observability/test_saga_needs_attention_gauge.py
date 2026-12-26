"""``sagaz_saga_needs_attention``: sagas waiting for a person, polled from the log (#674).

``SagaStallMonitor`` sets it from the saga log's ``saga_attention_summary``, in the same
poll as the stalled-saga gauges (docs/reference/metrics.md, "Sagas that wait for a person").
"""

from __future__ import annotations

import pytest

pytest.importorskip("prometheus_client")

from prometheus_client import REGISTRY

from sagaz.core.storage._saga_attention import SagaAttentionRow
from sagaz.core.storage._saga_idle import SagaIdleRow
from sagaz.core.storage.saga_log import (
    Coordination,
    InMemorySagaLogStore,
    LogWrite,
    Transaction,
)
from sagaz.core.tenant import is_system_scope, tenant_scope
from sagaz.observability.monitoring import SagaStallMonitor

WAITING = "sagaz_saga_needs_attention"


def gauge(saga_name: str, status: str) -> float | None:
    return REGISTRY.get_sample_value(WAITING, {"saga_name": saga_name, "status": status})


class FakeStorage:
    """Returns the waiting rows it is given, and records the scope of each call."""

    def __init__(self, *batches: list[SagaAttentionRow]) -> None:
        self.batches = list(batches)
        self.scopes: list[bool] = []

    async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
        return []

    async def saga_attention_summary(self) -> list[SagaAttentionRow]:
        self.scopes.append(is_system_scope())
        return self.batches.pop(0) if len(self.batches) > 1 else self.batches[0]


ROWS = [
    SagaAttentionRow("attention_test_order", "partially_committed", 3),
    SagaAttentionRow("attention_test_order", "forward_recovery", 1),
]


async def test_a_poll_sets_the_gauge_per_name_and_status():
    monitor = SagaStallMonitor(FakeStorage(ROWS))
    await monitor.poll()
    assert gauge("attention_test_order", "partially_committed") == 3
    assert gauge("attention_test_order", "forward_recovery") == 1
    await monitor.stop()
    assert gauge("attention_test_order", "partially_committed") is None


async def test_the_poll_runs_in_the_system_scope():
    storage = FakeStorage([])
    with tenant_scope("acme"):
        await SagaStallMonitor(storage).poll()
    assert storage.scopes == [True]


async def test_a_series_goes_away_with_its_last_saga():
    monitor = SagaStallMonitor(FakeStorage(ROWS, ROWS[:1]))
    await monitor.poll()
    await monitor.poll()
    assert gauge("attention_test_order", "partially_committed") == 3
    assert gauge("attention_test_order", "forward_recovery") is None
    await monitor.stop()


async def test_a_storage_without_the_summary_keeps_the_stall_gauges_only():
    class IdleOnly:
        async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
            return [SagaIdleRow("attention_test_idle", "executing", 5.0, 0)]

    monitor = SagaStallMonitor(IdleOnly())
    assert len(await monitor.poll()) == 1
    assert gauge("attention_test_idle", "partially_committed") is None
    await monitor.stop()


async def test_it_counts_a_real_saga_log_across_tenants():
    log = InMemorySagaLogStore()
    for tenant, saga_id, status in (
        ("default", "o-1", "partially_committed"),
        ("acme", "o-1", "partially_committed"),
        ("acme", "o-2", "forward_recovery"),
        ("acme", "o-3", "completed"),
    ):
        t = Transaction(saga_id, "attention_test_real", Coordination.ORCHESTRATED, status=status)
        with tenant_scope(tenant):
            await log.write(LogWrite(transaction=t))
    monitor = SagaStallMonitor(log)
    await monitor.poll()
    assert gauge("attention_test_real", "partially_committed") == 2
    assert gauge("attention_test_real", "forward_recovery") == 1
    assert gauge("attention_test_real", "completed") is None
    await monitor.stop()
