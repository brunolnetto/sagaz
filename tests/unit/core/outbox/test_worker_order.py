"""One saga's events leave the outbox worker in the order they were written (#920).

Sagas are still published concurrently. An event that fails and will be retried holds the
saga's later ones back; a dead-lettered one does not. On the memory and SQLite outboxes;
PostgreSQL: tests/integration/test_outbox_order_postgresql.py.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from sagaz import RecoveryAction
from sagaz.core.outbox import InMemoryOutboxStorage, OutboxConfig, OutboxWorker
from sagaz.core.outbox.types import OutboxEvent, OutboxStatus
from sagaz.core.storage.backends.sqlite.outbox import SQLiteOutboxStorage
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import tenant_scope
from sagaz.integrations.cdc import CDCChange
from tests.unit.test_choreography_recovery_handlers import Run, Shop


class Broker:
    """Records what it publishes; *fails* maps an event type to how often it fails."""

    def __init__(self, fails: dict[str, int] | None = None, delays: dict[str, float] | None = None):
        self.fails, self.delays = dict(fails or {}), dict(delays or {})
        self.published: list[tuple[str, str]] = []
        self.now = self.peak = 0

    async def publish_event(self, event: OutboxEvent, topic: str | None = None) -> None:
        self.now += 1
        self.peak = max(self.peak, self.now)
        try:
            await asyncio.sleep(self.delays.get(event.event_type, 0))
            if self.fails.get(event.event_type):
                self.fails[event.event_type] -= 1
                msg = "broker down"
                raise ConnectionError(msg)
            self.published.append((event.saga_id, event.event_type))
        finally:
            self.now -= 1

    def of(self, saga_id: str) -> list[str]:
        return [event_type for saga, event_type in self.published if saga == saga_id]


@pytest.fixture(params=["memory", "sqlite"])
async def storage(request, tmp_path):
    if request.param == "memory":
        yield InMemoryOutboxStorage()
        return
    made = SQLiteOutboxStorage(str(tmp_path / "outbox.db"))
    await made.initialize()
    yield made
    await made.close()


async def write(storage: Any, *events: tuple[str, str]) -> list[str]:
    ids = []
    for saga_id, event_type in events:
        event = OutboxEvent(saga_id, event_type, {})
        await storage.insert(event)
        ids.append(event.event_id)
    return ids


def worker(storage: Any, broker: Broker, **config: Any) -> OutboxWorker:
    return OutboxWorker(storage, broker, OutboxConfig(**config))  # type: ignore[arg-type]


async def test_a_saga_in_order_and_sagas_concurrently(storage):
    broker = Broker(delays={"first": 0.05})
    await write(storage, ("a", "first"), ("a", "second"), ("a", "third"), ("b", "other"))
    assert await worker(storage, broker).process_batch() == 4
    assert broker.of("a") == ["first", "second", "third"]
    assert broker.published[0] == ("b", "other")  # it did not wait for saga a
    assert broker.peak == 2


async def test_many_sagas_are_all_concurrent(storage):
    broker = Broker(delays={"e": 0.02})
    await write(storage, *((f"s-{n}", "e") for n in range(20)))
    await worker(storage, broker).process_batch()
    assert broker.peak == 20


async def test_a_failed_event_holds_the_later_ones_of_its_saga(storage):
    broker = Broker(fails={"first": 1})
    ids = await write(storage, ("a", "first"), ("a", "second"), ("b", "other"))
    run = worker(storage, broker, max_retries=5)
    assert await run.process_batch() == 2  # first failed, other was published
    assert broker.published == [("b", "other")]
    held = await storage.get_by_id(ids[1])
    assert (held.status, held.retry_count) == (OutboxStatus.PENDING, 0)  # no retry spent
    assert await run.process_batch() == 2
    assert broker.of("a") == ["first", "second"]


async def test_a_dead_lettered_event_does_not_hold_them(storage):
    broker = Broker(fails={"first": 9})
    ids = await write(storage, ("a", "first"), ("a", "second"))
    await worker(storage, broker, max_retries=1).process_batch()
    assert broker.of("a") == ["second"]
    assert (await storage.get_by_id(ids[0])).status == OutboxStatus.DEAD_LETTER


async def test_one_saga_id_in_two_tenants_is_two_sagas():
    storage = InMemoryOutboxStorage()
    broker = Broker(fails={"first": 1})
    for tenant, event_type in (("acme", "first"), ("globex", "second")):
        with tenant_scope(tenant):
            await storage.insert(OutboxEvent("a", event_type, {}))
    await worker(storage, broker, max_retries=5).process_batch()
    assert broker.published == [("a", "second")]


async def test_an_event_whose_processing_raises_holds_them(storage, monkeypatch, caplog):
    broker = Broker()
    ids = await write(storage, ("a", "first"), ("a", "second"), ("a", "third"))
    run = worker(storage, broker)

    async def broken(event: OutboxEvent) -> bool:
        msg = "storage down"
        raise RuntimeError(msg)

    update = storage.update_status

    async def refuses_second(event_id: str, *args: Any, **kwargs: Any) -> Any:
        if event_id == ids[1]:
            msg = "still down"
            raise RuntimeError(msg)
        return await update(event_id, *args, **kwargs)

    monkeypatch.setattr(run, "_process_event", broken)
    monkeypatch.setattr(storage, "update_status", refuses_second)
    assert await run.process_batch() == 0
    # The second could not be given back: it stays claimed, for the stuck events' recovery.
    states = [(await storage.get_by_id(i)).status for i in ids]
    assert states == [OutboxStatus.CLAIMED, OutboxStatus.CLAIMED, OutboxStatus.PENDING]


async def test_captured_changes_keep_the_order_too():
    storage = InMemoryOutboxStorage()
    broker = Broker(fails={"first": 1}, delays={"one": 0.02})
    events = [
        OutboxEvent(saga_id, event_type, {})
        for saga_id, event_type in (("a", "first"), ("a", "second"), ("b", "one"), ("b", "two"))
    ]
    for event in events:
        await storage.insert(event)
    run = worker(storage, broker, max_retries=5)
    changes = [CDCChange(event, None, str(n)) for n, event in enumerate(events)]
    assert await run.process_changes(changes) == 2
    assert broker.published == [("b", "one"), ("b", "two")]
    await run.process_batch()  # the sweep
    assert broker.of("a") == ["first", "second"]


@pytest.mark.parametrize("attempt", range(3))
async def test_a_failure_after_a_pivot_recovers_with_whole_batches(tmp_path, attempt):
    """The pivot notice is handled before the event after it, so nothing is compensated."""
    log = SQLiteSagaLogStore(str(tmp_path / "log.db"))
    try:
        shop = Shop([RecoveryAction.RETRY])
        run = Run(shop, saga_log=log)
        assert run.engine.relay is not None
        assert run.engine.relay.worker.config.batch_size == 100
        assert await run.go() == "completed"
        assert len(shop.asked) == 1
    finally:
        await log.close()
