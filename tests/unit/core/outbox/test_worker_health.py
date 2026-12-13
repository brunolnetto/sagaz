"""The outbox worker's health poll (#736).

``sagaz_outbox_lag_seconds``, ``sagaz_dlq_oldest_message_age_seconds`` and
``sagaz_dlq_depth`` are read from storage, so they keep reporting while nothing
is published and agree with the dead letter queue after replays, purges and
restarts. ``sagaz_cdc_connector_status`` reports the CDC source: Kafka Connect's
view of the Debezium connector (HTTP mocked here), or the worker's own
replication stream for ``pg_logical``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from prometheus_client import REGISTRY

from sagaz.core.outbox import _worker_health
from sagaz.core.outbox.brokers.memory import InMemoryBroker
from sagaz.core.outbox.types import OutboxConfig, OutboxEvent, OutboxStatus
from sagaz.core.outbox.worker import OutboxWorker
from sagaz.core.storage.backends.memory.outbox import InMemoryOutboxStorage
from sagaz.core.storage.interfaces.outbox import OutboxBacklog
from sagaz.core.tenant import system_scope, tenant_scope
from sagaz.integrations.cdc import CDCError, debezium_connect

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _value(name: str, **labels: str) -> float | None:
    return REGISTRY.get_sample_value(name, labels)


def _lag() -> float | None:
    return _value("sagaz_outbox_lag_seconds")


def _dlq_age() -> float | None:
    return _value("sagaz_dlq_oldest_message_age_seconds")


def _dlq_depth() -> float | None:
    return _value("sagaz_dlq_depth")


async def _insert(storage, *, age: timedelta, tenant: str = "default") -> OutboxEvent:
    event = OutboxEvent(saga_id="s", event_type="Evt", payload={}, tenant_id=tenant)
    event.created_at = datetime.now(UTC) - age
    with tenant_scope(tenant):
        return await storage.insert(event)


async def _dead_letter(storage, *, age: timedelta, tenant: str = "default") -> OutboxEvent:
    event = await _insert(storage, age=age, tenant=tenant)
    event.dead_letter_at = event.created_at
    with tenant_scope(tenant):
        return await storage.update_status(event.event_id, OutboxStatus.DEAD_LETTER, event=event)


def _worker(storage=None, **kwargs) -> OutboxWorker:
    return OutboxWorker(storage or InMemoryOutboxStorage(), InMemoryBroker(), **kwargs)


class TestRecordBacklog:
    def test_ages_are_measured_from_now(self):
        _worker_health.record_backlog(
            OutboxBacklog(
                oldest_pending_at=NOW - timedelta(seconds=90),
                dead_letter_count=3,
                oldest_dead_letter_at=NOW - timedelta(days=2),
            ),
            now=NOW,
        )
        assert _lag() == 90
        assert _dlq_age() == 2 * 86400
        assert _dlq_depth() == 3

    def test_an_empty_backlog_reports_zero(self):
        _worker_health.record_backlog(OutboxBacklog(), now=NOW)
        assert (_lag(), _dlq_age(), _dlq_depth()) == (0, 0, 0)

    def test_naive_timestamps_are_utc_and_ages_never_negative(self):
        naive = (NOW - timedelta(seconds=30)).replace(tzinfo=None)
        future = NOW + timedelta(seconds=30)
        _worker_health.record_backlog(
            OutboxBacklog(oldest_pending_at=naive, oldest_dead_letter_at=future), now=NOW
        )
        assert _lag() == 30
        assert _dlq_age() == 0


class TestBacklogPoll:
    async def test_the_poll_reads_every_tenant_from_storage(self):
        storage = InMemoryOutboxStorage()
        await _insert(storage, age=timedelta(minutes=5), tenant="acme")
        await _dead_letter(storage, age=timedelta(days=2), tenant="globex")
        await _dead_letter(storage, age=timedelta(hours=1))

        await _worker(storage).poll_health_metrics()

        assert _lag() == pytest.approx(300, abs=5)
        assert _dlq_age() == pytest.approx(2 * 86400, abs=5)
        assert _dlq_depth() == 2

    async def test_dlq_depth_falls_on_replay_and_purge(self):
        """The defect #733 found: the gauge only ever went up."""
        storage = InMemoryOutboxStorage()
        worker = _worker(storage)
        first = await _dead_letter(storage, age=timedelta(hours=2))
        await _dead_letter(storage, age=timedelta(hours=1))
        await worker.poll_health_metrics()
        assert _dlq_depth() == 2

        await storage.requeue_dead_letter_event(first.event_id)
        await worker.poll_health_metrics()
        assert _dlq_depth() == 1
        assert _dlq_age() == pytest.approx(3600, abs=5)

        with system_scope():
            await storage.purge_dead_letter_events()
        await worker.poll_health_metrics()
        assert (_dlq_depth(), _dlq_age()) == (0, 0)

    async def test_a_restarted_worker_reports_the_stored_queue(self):
        storage = InMemoryOutboxStorage()
        await _dead_letter(storage, age=timedelta(minutes=1))
        _worker_health.record_backlog(OutboxBacklog())  # as after a restart
        await _worker(storage).poll_health_metrics()
        assert _dlq_depth() == 1

    async def test_dead_lettering_in_process_leaves_the_depth_to_the_poll(self):
        storage = InMemoryOutboxStorage()
        worker = _worker(storage, config=OutboxConfig(max_retries=0))
        _worker_health.record_backlog(OutboxBacklog())
        event = await _insert(storage, age=timedelta(0))
        await worker._handle_publish_failure(event, RuntimeError("down"))
        assert _dlq_depth() == 0  # not incremented in process any more
        await worker.poll_health_metrics()
        assert _dlq_depth() == 1

    async def test_a_backend_without_a_backlog_leaves_the_gauges(self):
        class Silent(InMemoryOutboxStorage):
            async def get_backlog(self):
                return None

        _worker_health.record_backlog(OutboxBacklog(dead_letter_count=7), now=NOW)
        await _worker(Silent()).poll_health_metrics()
        assert _dlq_depth() == 7

    async def test_a_storage_error_keeps_the_last_values(self, caplog):
        class Broken(InMemoryOutboxStorage):
            async def get_backlog(self):
                msg = "database down"
                raise ConnectionError(msg)

        _worker_health.record_backlog(OutboxBacklog(dead_letter_count=4), now=NOW)
        with caplog.at_level(logging.WARNING):
            await _worker(Broken()).poll_health_metrics()
        assert _dlq_depth() == 4
        assert "database down" in caplog.text


class TestPollLoop:
    async def test_the_lag_keeps_growing_while_the_outbox_is_stuck(self):
        class StuckBroker(InMemoryBroker):
            async def publish(self, topic, message, headers=None, key=None):
                await asyncio.Event().wait()  # a publish that never returns

        storage = InMemoryOutboxStorage()
        await _insert(storage, age=timedelta(minutes=20))  # claimed, then stuck
        await _insert(storage, age=timedelta(minutes=10))  # waits behind it
        _worker_health.record_backlog(OutboxBacklog())
        worker = OutboxWorker(
            storage,
            StuckBroker(),
            OutboxConfig(batch_size=1, metrics_poll_interval_seconds=0.01),
        )
        task = asyncio.create_task(worker.start())
        try:
            for _ in range(200):
                if (_lag() or 0) > 0:
                    break
                await asyncio.sleep(0.01)
            assert _lag() == pytest.approx(600, abs=5)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_a_zero_interval_disables_the_poll(self, monkeypatch):
        calls = []

        async def poll(self):
            calls.append(1)

        monkeypatch.setattr(OutboxWorker, "poll_health_metrics", poll)
        worker = _worker(config=OutboxConfig(metrics_poll_interval_seconds=None))
        async with worker._health_poll():
            await asyncio.sleep(0.02)
        assert calls == []

    async def test_the_loop_stops_with_the_worker(self, monkeypatch):
        calls = []

        async def poll(self):
            calls.append(1)

        monkeypatch.setattr(OutboxWorker, "poll_health_metrics", poll)
        worker = _worker(config=OutboxConfig(metrics_poll_interval_seconds=0.01))
        loop = asyncio.create_task(worker._health_poll_loop())
        await asyncio.sleep(0.05)
        await worker.stop()
        await asyncio.wait_for(loop, 1)
        assert len(calls) >= 2


class DebeziumLike:
    """What the poll reads of a ``DebeziumKafkaSource``."""

    name = "debezium"

    def __init__(self, connect_url="http://connect:8083", connector_name="orders-outbox"):
        self.connect_url = connect_url
        self.connector_name = connector_name


def _kafka_connect(monkeypatch, handler) -> list[str]:
    """Route ``debezium_connect``'s HTTP calls to ``handler``; return the paths requested."""
    seen: list[str] = []

    def route(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return handler(request)

    original = debezium_connect._client

    def client(url, timeout, transport):
        return original(url, timeout, httpx.MockTransport(route))

    monkeypatch.setattr(debezium_connect, "_client", client)
    return seen


def _status(connector: str, *tasks: str) -> httpx.Response:
    body = {
        "name": "orders-outbox",
        "connector": {"state": connector},
        "tasks": [{"id": i, "state": state} for i, state in enumerate(tasks)],
    }
    return httpx.Response(200, content=json.dumps(body))


def _connector_status(connector: str = "orders-outbox") -> float | None:
    return _value("sagaz_cdc_connector_status", source="debezium", connector=connector)


class TestDebeziumConnectorStatus:
    async def test_a_running_connector_reports_one(self, monkeypatch):
        seen = _kafka_connect(monkeypatch, lambda _: _status("RUNNING", "RUNNING"))
        await _worker(cdc_source=DebeziumLike()).poll_health_metrics()
        assert seen == ["/connectors/orders-outbox/status"]
        assert _connector_status() == 1

    @pytest.mark.parametrize(
        "response",
        [
            _status("RUNNING", "FAILED"),
            _status("PAUSED", "RUNNING"),
            _status("RUNNING"),  # no task
            httpx.Response(404, content=b'{"message": "not found"}'),
        ],
    )
    async def test_a_connector_not_running_reports_zero(self, monkeypatch, response):
        _kafka_connect(monkeypatch, lambda _: response)
        await _worker(cdc_source=DebeziumLike()).poll_health_metrics()
        assert _connector_status() == 0

    async def test_an_unreachable_kafka_connect_reports_zero(self, monkeypatch, caplog):
        def refuse(request):
            msg = "connection refused"
            raise httpx.ConnectError(msg, request=request)

        _kafka_connect(monkeypatch, refuse)
        with caplog.at_level(logging.WARNING):
            await _worker(cdc_source=DebeziumLike()).poll_health_metrics()
        assert _connector_status() == 0
        assert "connection refused" in caplog.text

    async def test_without_a_connect_url_nothing_is_polled(self, monkeypatch):
        seen = _kafka_connect(monkeypatch, lambda _: _status("RUNNING", "RUNNING"))
        await _worker(cdc_source=DebeziumLike(connect_url=None)).poll_health_metrics()
        await _worker().poll_health_metrics()
        assert seen == []

    def test_the_source_carries_the_connect_settings(self):
        from sagaz.integrations.cdc.debezium import DebeziumKafkaSource

        source = DebeziumKafkaSource(connect_url="http://connect:8083", connector_name="x")
        assert (source.connect_url, source.connector_name) == ("http://connect:8083", "x")
        assert DebeziumKafkaSource().connect_url is None
        assert DebeziumKafkaSource().connector_name == debezium_connect.CONNECTOR_NAME


class PgLogicalLike:
    """A scripted ``pg_logical`` source: streams until ``fail`` is set."""

    name = "pg_logical"

    def __init__(self, slot="orders_slot", fail_start=False):
        self.slot = slot
        self.fail_start = fail_start
        self.streaming = asyncio.Event()
        self.fail = asyncio.Event()

    async def start(self):
        if self.fail_start:
            msg = "cannot connect for logical replication"
            raise CDCError(msg)

    async def stop(self):
        pass

    async def changes(self):
        self.streaming.set()
        await self.fail.wait()
        msg = "slot dropped"
        raise CDCError(msg)
        yield []  # pragma: no cover - makes this an async generator

    async def ack(self, position):
        pass


def _stream_status(slot: str) -> float | None:
    return _value("sagaz_cdc_connector_status", source="pg_logical", connector=slot)


class TestPgLogicalStreamStatus:
    async def test_one_while_the_stream_is_consumed_then_zero_after_it_fails(self):
        source = PgLogicalLike(slot="status_slot")
        worker = _worker(
            config=OutboxConfig(cdc_sweep_interval_seconds=None, metrics_poll_interval_seconds=None)
        )
        run = asyncio.create_task(worker.run_cdc(source))
        await asyncio.wait_for(source.streaming.wait(), 5)
        assert _stream_status("status_slot") == 1

        source.fail.set()
        with pytest.raises(CDCError, match="slot dropped"):
            await asyncio.wait_for(run, 5)
        assert _stream_status("status_slot") == 0

    async def test_a_source_that_cannot_start_reports_zero(self):
        source = PgLogicalLike(slot="unstartable_slot", fail_start=True)
        with pytest.raises(CDCError):
            await _worker().run_cdc(source)
        assert _stream_status("unstartable_slot") == 0

    async def test_other_sources_are_not_reported_by_the_stream(self):
        source = PgLogicalLike(slot="other_slot")
        source.name = "scripted"
        source.fail.set()
        with pytest.raises(CDCError):
            await _worker().run_cdc(source)
        assert (
            _value("sagaz_cdc_connector_status", source="scripted", connector="other_slot") is None
        )
