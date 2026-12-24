"""The services of the choreography templates: two participants and a tracker.

``python services.py inventory|payments|tracker`` runs one of them. Each has its own
consumer group (or queue), so each sees every event, as separate services do. The
environment picks the topology (``local/choreography/`` and its siblings):

- ``BUS``: ``redis`` (the default, Redis Streams at ``REDIS_URL``), ``kafka``
  (``SAGAZ_BUS_KAFKA_*``) or ``rabbitmq`` (``SAGAZ_BUS_RABBITMQ_*``);
- ``STATE_URL``: where participants keep their state, for example a PostgreSQL URL
  shared by a participant's replicas (default: in memory);
- ``SAGA_LOG_URL``: the unified saga log, for participants and tracker alike;
- ``TRACKER_STORAGE_URL``: where the tracker saves each status without a log, a
  ``redis://`` or ``postgresql://`` URL (default: ``REDIS_URL``);
- ``SCHEMA_REGISTRY_URL``: on Kafka, every event is checked against its schema in
  this registry (``PAYLOADS``);
- ``CONSUMER_NAME``: this process's name in its consumer group, so several trackers
  can share one group and split a Kafka topic's partitions.

- **inventory** reserves stock on ``order.created`` and releases it when the
  transaction is compensated;
- **payments** charges on ``stock.reserved`` and declines amounts over 100, which
  fails the transaction and makes inventory compensate;
- **tracker** projects every event into the transaction's status and saves it, where
  any process reads it: ``sagaz.choreography.tracker.load_status`` from its storage,
  or the transaction on the saga log.

An initiator (your application) starts a transaction with
``ChoreographedSaga.begin("order.created", {"order_id": ..., "amount": ...})``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from dataclasses import replace
from pathlib import Path

from sagaz.choreography import (
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    compensate,
    on_event,
)
from sagaz.choreography.buses.factory import create_event_bus
from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus
from sagaz.choreography.events import AbstractEventBus
from sagaz.choreography.protocol import Choreography, Role
from sagaz.core.storage.interfaces import SagaStorage

logger = logging.getLogger("choreography")

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
BUS = os.getenv("BUS", "redis")
STATE_URL = os.getenv("STATE_URL") or None
SAGA_LOG_URL = os.getenv("SAGA_LOG_URL") or None
TRACKER_STORAGE_URL = os.getenv("TRACKER_STORAGE_URL") or REDIS_URL
SCHEMA_REGISTRY_URL = os.getenv("SCHEMA_REGISTRY_URL") or None
CONSUMER_NAME = os.getenv("CONSUMER_NAME") or None
#: The payload schema of each business event, for a schema registry (Avro).
ORDER: dict[str, object] = {
    "type": "record",
    "name": "Order",
    "fields": [{"name": "order_id", "type": "string"}, {"name": "amount", "type": "long"}],
}
PAYLOADS: dict[str, str | dict[str, object]] = {
    "order.created": ORDER,
    "stock.reserved": ORDER,
    "payment.charged": ORDER,
}
STREAM = os.getenv("STREAM", "sagaz.orders")
#: The event that completes a transaction.
#: The protocol every service plays its part of; the initiator (sagaz demo) is "orders".
CHECKOUT = Choreography(
    "checkout",
    roles={
        "orders": Role(emits={"order.created"}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
        ),
        "payments": Role(handles={"stock.reserved": {"payment.charged"}}),
    },
    completion_events={"payment.charged"},
)
#: Payments declines larger amounts.
LIMIT = 100
#: Written once the service listens; the compose healthcheck waits for it.
READY = Path("/tmp/ready")  # nosec B108 - a marker file inside the container


class Inventory(ChoreographedSaga):
    @on_event("order.created")
    async def reserve(self, event: Event) -> None:
        logger.info("inventory: reserving stock for %s", event.data["order_id"])
        await self.emit("stock.reserved", event.data)

    @compensate("order.created")
    async def release(self, event: Event) -> None:
        logger.info("inventory: releasing stock of %s", event.data["order_id"])


class Payments(ChoreographedSaga):
    @on_event("stock.reserved", max_retries=0)
    async def charge(self, event: Event) -> None:
        if event.data["amount"] > LIMIT:
            msg = f"card declined for {event.data['order_id']}"
            raise ValueError(msg)
        logger.info("payments: charged %s", event.data["order_id"])
        await self.emit("payment.charged", event.data)


def bus(group: str) -> AbstractEventBus:
    """The bus of ``BUS``, as consumer group (or queue) ``group``."""
    if BUS == "redis":
        config = RedisStreamsBusConfig(
            url=REDIS_URL, stream_name=STREAM, consumer_group=group, consumer_name=f"{group}-1"
        )
        return RedisStreamsEventBus(config)
    if BUS == "kafka":
        from sagaz.choreography.buses.kafka import KafkaEventBusConfig

        kafka = replace(
            KafkaEventBusConfig.from_env(),
            consumer_group=group,
            consumer_name=CONSUMER_NAME or f"{group}-1",
        )
        if SCHEMA_REGISTRY_URL is not None:
            from sagaz.integrations.schema_registry import SchemaRegistrySerializer

            serializer = SchemaRegistrySerializer(
                SCHEMA_REGISTRY_URL, PAYLOADS, envelope="choreography"
            )
            kafka = replace(kafka, serializer=serializer)
        return create_event_bus("kafka", kafka)
    from sagaz.choreography.buses.rabbitmq import RabbitMQEventBusConfig

    rabbitmq = replace(RabbitMQEventBusConfig.from_env(), queue_name=f"sagaz.{group}")
    return create_event_bus(BUS, rabbitmq)


def tracker_storage() -> SagaStorage:
    """Where the tracker saves each status when there is no saga log."""
    if TRACKER_STORAGE_URL.startswith("postgresql"):
        from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

        return PostgreSQLSagaStorage(TRACKER_STORAGE_URL)
    from sagaz.core.storage.backends.redis.saga import RedisSagaStorage

    return RedisSagaStorage(TRACKER_STORAGE_URL)


async def serve(role: str) -> None:
    events = bus(role)
    await events.start()
    if role == "tracker":
        if SAGA_LOG_URL is not None:
            from sagaz.core.storage.saga_log import create_saga_log_store

            log = create_saga_log_store(SAGA_LOG_URL)
            tracker = ChoreographyTracker(events, saga_log=log, choreography=CHECKOUT)
        else:
            storage = tracker_storage()
            tracker = ChoreographyTracker(events, storage=storage, choreography=CHECKOUT)
        await tracker.start()
    else:
        participant = {"inventory": Inventory, "payments": Payments}[role](name=role)
        engine = ChoreographyEngine(
            events, choreography=CHECKOUT, state=STATE_URL, saga_log=SAGA_LOG_URL
        )
        engine.register(participant)
        await engine.start()
    READY.touch()
    logger.info("%s listens on the %s bus", role, BUS)
    await asyncio.Event().wait()  # until the container stops


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    asyncio.run(serve(sys.argv[1]))
