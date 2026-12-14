"""The existing outbox worker relays an orchestrated saga's published events (#704).

The rows a ``Publication`` queues in the saga log's write (#703) are ordinary outbox
rows: the ``OutboxWorker`` claims them from ``log.outbox_storage()``, publishes them,
retries them and dead-letters them like any other, with no second relay path.
"""

from __future__ import annotations

import json

import pytest

from sagaz import Saga, action
from sagaz.core.config import SagaConfig
from sagaz.core.outbox import InMemoryBroker, OutboxConfig, OutboxStatus, OutboxWorker
from sagaz.core.outbox.publication import Publication
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore

PUBLICATION = Publication(
    {"SagaCompleted": "order.placed", "StepExecuted:charge": "payment.charged"},
    payload=lambda event, context: {"order_id": context.get("order_id")},
)


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    store = SQLiteSagaLogStore(str(tmp_path / "log.db"))
    yield store
    await store.close()


async def run_order(log, saga_id="s-1"):
    class OrderSaga(Saga):
        saga_name = "order"

        class Meta:
            storage_layout = "unified"
            saga_log = log
            publish = PUBLICATION

        @action("charge")
        async def charge(self, ctx):
            return {"charge": "ch-1"}

    await OrderSaga(config=SagaConfig(metrics=False, logging=False)).run(
        {"order_id": 42}, saga_id=saga_id
    )


async def connected_broker() -> InMemoryBroker:
    broker = InMemoryBroker()
    await broker.connect()
    return broker


def body(message: dict) -> dict:
    return json.loads(message["message"])


class FailingBroker(InMemoryBroker):
    """Refuses every publication: a broker that is down."""

    async def publish(self, topic, message, headers=None, key=None):
        msg = "broker down"
        raise ConnectionError(msg)


class TestRelay:
    async def test_the_worker_publishes_the_selected_events(self, log):
        await run_order(log)
        broker = await connected_broker()
        worker = OutboxWorker(log.outbox_storage(), broker, OutboxConfig(batch_size=10))
        assert await worker.process_batch() == 2

        (charged,) = broker.get_messages("payment.charged")
        (placed,) = broker.get_messages("order.placed")
        assert body(placed)["payload"] == {"order_id": 42}
        assert body(placed)["aggregate_type"] == "saga"
        assert placed["key"] == "s-1"  # the saga id: one saga's messages stay in order
        completed = [e for e in await log.events("s-1") if e.event_type == "SagaCompleted"]
        assert placed["headers"]["log_event_id"] == completed[0].event_id
        assert charged["headers"]["event_id"] != placed["headers"]["event_id"]

        rows = await log.outbox_storage().get_events_by_saga("s-1")
        assert {r.status for r in rows} == {OutboxStatus.SENT}
        assert await worker.process_batch() == 0  # nothing is published twice

    async def test_a_failed_publication_is_retried_then_dead_lettered(self, log):
        await run_order(log)
        storage = log.outbox_storage()
        worker = OutboxWorker(storage, FailingBroker(), OutboxConfig(max_retries=2))
        for _ in range(3):
            await worker.process_batch()
        rows = await storage.get_events_by_saga("s-1")
        assert {r.status for r in rows} == {OutboxStatus.DEAD_LETTER}
        assert {r.retry_count for r in rows} == {2}

        # Once the broker is back, a requeued row is published with its id.
        broker = await connected_broker()
        placed = next(r for r in rows if r.event_type == "order.placed")
        await storage.requeue_dead_letter_event(placed.event_id)
        await OutboxWorker(storage, broker).process_batch()
        (message,) = broker.get_messages("order.placed")
        assert message["headers"]["event_id"] == placed.event_id

    async def test_published_but_not_marked_sent_is_published_again_with_the_same_id(
        self, log, monkeypatch
    ):
        """At least once: the broker got it, the SENT update failed, it goes out again."""
        await run_order(log)
        storage = log.outbox_storage()
        broker = await connected_broker()
        update_status = type(storage).update_status
        failed = []

        async def sent_fails_once(self, event_id, status, *args, **kwargs):
            if status == OutboxStatus.SENT and not failed:
                failed.append(event_id)
                msg = "connection lost while marking sent"
                raise ConnectionError(msg)
            return await update_status(self, event_id, status, *args, **kwargs)

        monkeypatch.setattr(type(storage), "update_status", sent_fails_once)
        worker = OutboxWorker(storage, broker, OutboxConfig(batch_size=1))
        while await worker.process_batch():
            pass

        topic = (await storage.get_by_id(failed[0])).event_type
        deliveries = broker.get_messages(topic)
        assert len(deliveries) == 2  # delivered twice: the consumer deduplicates
        assert {d["headers"]["event_id"] for d in deliveries} == {failed[0]}
        rows = await storage.get_events_by_saga("s-1")
        assert {r.status for r in rows} == {OutboxStatus.SENT}
