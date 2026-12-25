"""Stalled-saga gauges and the started counter (#734).

``sagaz_saga_max_idle_seconds`` and ``sagaz_saga_stalled`` are set by
``SagaStallMonitor`` from the saga log (#630); ``sagaz_saga_started_total`` by
``PrometheusMetrics.saga_started`` through ``MetricsSagaListener.on_saga_start``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("prometheus_client")

from prometheus_client import REGISTRY, CollectorRegistry

from sagaz.core.listeners import MetricsSagaListener
from sagaz.core.storage._saga_idle import SagaIdleRow
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.saga_log import (
    Coordination,
    InMemorySagaLogStore,
    LogWrite,
    Transaction,
)
from sagaz.core.tenant import is_system_scope, tenant_scope
from sagaz.core.types import SagaStatus
from sagaz.observability.monitoring import SagaStallMonitor
from sagaz.observability.monitoring.prometheus import PrometheusMetrics

IDLE, STALLED = "sagaz_saga_max_idle_seconds", "sagaz_saga_stalled"


def gauge(name: str, saga_name: str, status: str) -> float | None:
    return REGISTRY.get_sample_value(name, {"saga_name": saga_name, "status": status})


class FakeStorage:
    """Returns the rows it is given, and records the scope and stall_after of each call."""

    def __init__(self, *batches: list[SagaIdleRow] | Exception) -> None:
        self.batches = list(batches)
        self.calls: list[tuple[float, bool]] = []

    async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
        self.calls.append((stall_after, is_system_scope()))
        batch = self.batches.pop(0) if len(self.batches) > 1 else self.batches[0]
        if isinstance(batch, Exception):
            raise batch
        return batch


ROWS = [
    SagaIdleRow("stall_test_order", "executing", 620.0, 2),
    SagaIdleRow("stall_test_order", "compensating", 40.0, 0),
]


class TestMonitor:
    async def test_a_poll_sets_both_gauges_per_name_and_status(self):
        storage = FakeStorage(ROWS)
        monitor = SagaStallMonitor(storage)
        assert await monitor.poll() == ROWS
        assert gauge(IDLE, "stall_test_order", "executing") == 620.0
        assert gauge(STALLED, "stall_test_order", "executing") == 2
        assert gauge(IDLE, "stall_test_order", "compensating") == 40.0
        assert gauge(STALLED, "stall_test_order", "compensating") == 0
        await monitor.stop()

    async def test_the_poll_runs_in_the_system_scope_with_the_default_stall_after(self):
        storage = FakeStorage([])
        with tenant_scope("acme"):
            await SagaStallMonitor(storage).poll()
        assert storage.calls == [(300.0, True)]

    async def test_a_series_goes_away_with_its_last_saga(self):
        storage = FakeStorage(ROWS, ROWS[:1])
        monitor = SagaStallMonitor(storage, stall_after=60)
        await monitor.poll()
        await monitor.poll()
        assert gauge(IDLE, "stall_test_order", "executing") == 620.0
        assert gauge(IDLE, "stall_test_order", "compensating") is None
        assert gauge(STALLED, "stall_test_order", "compensating") is None
        assert storage.calls[0][0] == 60.0
        await monitor.stop()  # and stopping removes the rest
        assert gauge(IDLE, "stall_test_order", "executing") is None

    async def test_it_polls_in_the_background_and_survives_a_failed_poll(self, caplog):
        storage = FakeStorage(RuntimeError("database down"), ROWS)
        async with SagaStallMonitor(storage, interval=0.01) as monitor:
            assert monitor.running
            monitor.start()  # already running: no second task
            for _ in range(200):
                if len(storage.calls) >= 2:
                    break
                await asyncio.sleep(0.01)
            assert gauge(IDLE, "stall_test_order", "executing") == 620.0
        assert not monitor.running
        assert "database down" in caplog.text
        assert gauge(IDLE, "stall_test_order", "executing") is None

    async def test_it_reads_a_real_saga_log(self):
        log = InMemorySagaLogStore()
        old = datetime.now(UTC) - timedelta(seconds=900)
        t = Transaction("s-1", "stall_test_real", Coordination.ORCHESTRATED, updated_at=old)
        with tenant_scope("acme"):
            await log.write(LogWrite(transaction=t))
        monitor = SagaStallMonitor(log)
        await monitor.poll()  # across tenants: acme's saga is seen from no tenant scope
        assert gauge(IDLE, "stall_test_real", "executing") == pytest.approx(900, abs=10)
        assert gauge(STALLED, "stall_test_real", "executing") == 1
        await monitor.stop()

    async def test_it_opens_a_saga_log_url_and_closes_it(self):
        monitor = SagaStallMonitor("memory://")
        assert await monitor.poll() == []
        await monitor.stop()

    def test_a_saga_storage_is_refused_naming_the_saga_log(self):
        with pytest.raises(TypeError, match=r"saga log.*SagaConfig\.saga_log"):
            SagaStallMonitor(InMemorySagaStorage())

    def test_an_object_that_cannot_answer_is_refused(self):
        with pytest.raises(TypeError, match="saga_log"):
            SagaStallMonitor(object())

    @pytest.mark.parametrize(("option", "value"), [("interval", 0), ("stall_after", -1)])
    def test_the_options_are_checked(self, option, value):
        with pytest.raises(ValueError, match=option):
            SagaStallMonitor(FakeStorage([]), **{option: value})


def started(registry: CollectorRegistry, saga_name: str) -> float:
    return registry.get_sample_value("sagaz_saga_started_total", {"saga_name": saga_name}) or 0.0


class TestStartedCounter:
    async def test_on_saga_start_counts_a_start(self):
        registry = CollectorRegistry()
        listener = MetricsSagaListener(metrics=PrometheusMetrics(registry=registry))
        await listener.on_saga_start("order", "o-1", {})
        await listener.on_saga_start("order", "o-2", {})
        await listener.on_saga_complete("order", "o-1", {})
        assert started(registry, "order") == 2  # finishing does not undo a start

    def test_the_counter_has_no_old_name(self):
        registry = CollectorRegistry()
        PrometheusMetrics(registry=registry)
        names = {family.name for family in registry.collect()}
        assert "sagaz_saga_started" in names
        assert "saga_started" not in names

    async def test_a_run_counts_once_and_resuming_its_compensation_does_not(self):
        from tests.unit.core.test_statechart_phase3 import ProcessDied, config, order_saga

        registry = CollectorRegistry()
        listener = MetricsSagaListener(metrics=PrometheusMetrics(registry=registry))
        storage = InMemorySagaLogStore()
        saga = order_saga([], {}, die_in_undo="reserve")(config=config(storage))
        saga.add_listener(listener)
        with pytest.raises(ProcessDied):
            await saga.run({}, saga_id="o-9")
        assert started(registry, "order") == 1

        resumed = order_saga([], {})(config=config(storage))
        resumed.add_listener(listener)
        assert await resumed.resume_compensation("o-9") == SagaStatus.ROLLED_BACK
        assert started(registry, "order") == 1
