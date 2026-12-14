"""End-to-end check of the ``local/choreography`` template (#866).

This script is the initiator: it begins two orders on the template's bus. Payments
charges the first, and the transaction completes; it declines the second, so
inventory releases its stock and the transaction is rolled back. The template's
tracker must record both outcomes in Redis.
"""

from __future__ import annotations

import asyncio
import os

from _common import check, eventually

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, TransactionStatus
from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus
from sagaz.choreography.tracker import load_status
from sagaz.core.storage.backends.redis.saga import RedisSagaStorage

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
STREAM = "sagaz.orders"
COMPLETION = {"payment.charged"}
ENDED = {"completed", "rolled_back", "failed"}


async def main() -> None:
    bus = RedisStreamsEventBus(
        RedisStreamsBusConfig(
            url=REDIS_URL, stream_name=STREAM, consumer_group="orders", consumer_name="orders-1"
        )
    )
    engine = ChoreographyEngine(bus, completion_events=COMPLETION)
    orders = ChoreographedSaga(name="orders")
    engine.register(orders)
    await bus.start()
    await engine.start()
    storage = RedisSagaStorage(REDIS_URL)
    try:
        # The initiator stays up until both end: it reports its own compensation too.
        await check_orders(orders, storage)
    finally:
        await engine.stop()
        await bus.stop()
        await storage.close()


async def check_orders(orders: ChoreographedSaga, storage: RedisSagaStorage) -> None:
    ok = await orders.begin("order.created", {"order_id": "o-1", "amount": 40})
    declined = await orders.begin("order.created", {"order_id": "o-2", "amount": 500})
    print(f"began {ok.saga_id} (completes) and {declined.saga_id} (compensates)")

    async def ended(correlation_id: str) -> TransactionStatus | None:
        status = await load_status(storage, correlation_id)
        return status if status is not None and status.status in ENDED else None

    completed = await eventually(lambda: ended(ok.saga_id), "the completed transaction")
    check(completed.status == "completed", f"o-1 is {completed.status}")
    check(
        {"inventory", "payments"} <= set(completed.participants),
        f"o-1 went through {completed.participants}",
    )

    rolled_back = await eventually(lambda: ended(declined.saga_id), "the compensated transaction")
    check(rolled_back.status == "rolled_back", f"o-2 is {rolled_back.status}")
    failure = rolled_back.failure or {}
    check(failure.get("participant") == "payments", f"o-2 failed in {failure.get('participant')}")
    check("inventory" in rolled_back.compensated_by, "inventory compensated o-2")


if __name__ == "__main__":
    asyncio.run(main())
