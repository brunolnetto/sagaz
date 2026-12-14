"""The services of the choreography template: two participants and a tracker.

``python services.py inventory|payments|tracker`` runs one of them on the Redis
Streams bus at ``REDIS_URL``. Each has its own consumer group, so each sees every
event, as separate services do.

- **inventory** reserves stock on ``order.created`` and releases it when the
  transaction is compensated;
- **payments** charges on ``stock.reserved`` and declines amounts over 100, which
  fails the transaction and makes inventory compensate;
- **tracker** projects every event into the transaction's status and saves it in
  Redis, where any process reads it (``sagaz.choreography.tracker.load_status``).

An initiator (your application) starts a transaction with
``ChoreographedSaga.begin("order.created", {"order_id": ..., "amount": ...})``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from pathlib import Path

from sagaz.choreography import (
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    compensate,
    on_event,
)
from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus
from sagaz.core.storage.backends.redis.saga import RedisSagaStorage

logger = logging.getLogger("choreography")

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
STREAM = os.getenv("STREAM", "sagaz.orders")
#: The event that completes a transaction.
COMPLETION = frozenset({"payment.charged"})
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


def bus(group: str) -> RedisStreamsEventBus:
    """The bus as consumer group ``group``."""
    config = RedisStreamsBusConfig(
        url=REDIS_URL, stream_name=STREAM, consumer_group=group, consumer_name=f"{group}-1"
    )
    return RedisStreamsEventBus(config)


async def serve(role: str) -> None:
    events = bus(role)
    await events.start()
    if role == "tracker":
        storage = RedisSagaStorage(REDIS_URL)
        tracker = ChoreographyTracker(events, storage=storage, completion_events=COMPLETION)
        await tracker.start()
    else:
        participant = {"inventory": Inventory, "payments": Payments}[role](name=role)
        engine = ChoreographyEngine(events, completion_events=COMPLETION)
        engine.register(participant)
        await engine.start()
    READY.touch()
    logger.info("%s listens on stream %s", role, STREAM)
    await asyncio.Event().wait()  # until the container stops


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    asyncio.run(serve(sys.argv[1]))
