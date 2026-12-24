#!/usr/bin/env python3
"""
Choreography over Redis Streams: participants in their own processes, one tracker

This process is the initiator: it begins two orders on the template's bus. The template
runs the participants, inventory and payments, each in its own container, and a tracker.
Payments charges the first order and the transaction completes; it declines the second,
so inventory releases its stock and the transaction is rolled back. Nobody orchestrates:
each participant reacts to events, and the tracker records each transaction's outcome on
the saga log in Redis, where this process reads it. Participants and this initiator keep
their state on the same log and publish through its outbox.

Template: ``sagaz/deployment/resources/local/choreography/`` (``redis``, ``inventory``,
``payments``, ``tracker``). Topology: "Redis Streams bus" in
``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/choreography && docker compose up -d --wait
    sagaz demo run choreography_redis
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from sagaz.demonstrations.topologies._template import check, eventually, intro

if TYPE_CHECKING:
    from sagaz.choreography import ChoreographedSaga, TransactionStatus
    from sagaz.choreography.events import AbstractEventBus
    from sagaz.choreography.protocol import Choreography

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
STREAM = "sagaz.orders"
ENDED = {"completed", "rolled_back", "failed"}


Status = Callable[[str], Awaitable["TransactionStatus | None"]]


def checkout() -> Choreography:
    """The template's protocol (``services.py``); this process plays ``orders``."""
    from sagaz.choreography.protocol import Choreography, Role

    return Choreography(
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


async def check_orders(orders: ChoreographedSaga, status: Status) -> None:
    """Begin an order that completes and one that is rolled back; check both outcomes.

    *status* reads a transaction's status where the template's tracker saves it.
    """
    print("1. Begin two orders on the bus:")
    ok = await orders.begin("order.created", {"order_id": "o-1", "amount": 40})
    declined = await orders.begin("order.created", {"order_id": "o-2", "amount": 500})
    print(f"  began {ok.saga_id} (completes) and {declined.saga_id} (compensates)")

    async def ended(correlation_id: str | None) -> TransactionStatus | None:
        found = await status(correlation_id or "")
        return found if found is not None and found.status in ENDED else None

    print("2. The tracker records the first one completed:")
    completed = await eventually(lambda: ended(ok.saga_id), "the completed transaction")
    check(completed.status == "completed", f"o-1 is {completed.status}")
    check(
        {"inventory", "payments"} <= set(completed.participants),
        f"o-1 went through {completed.participants}",
    )

    print("3. And the second one rolled back, compensated by inventory:")
    rolled_back = await eventually(lambda: ended(declined.saga_id), "the compensated transaction")
    check(rolled_back.status == "rolled_back", f"o-2 is {rolled_back.status}")
    failure = rolled_back.failure or {}
    check(failure.get("participant") == "payments", f"o-2 failed in {failure.get('participant')}")
    check("inventory" in rolled_back.compensated_by, "inventory compensated o-2")


async def initiate(bus: AbstractEventBus, status: Status, **engine: Any) -> None:
    """Begin the orders on *bus* as the initiator, and check their outcomes in *status*."""
    from sagaz.choreography import ChoreographedSaga, ChoreographyEngine

    coordinator = ChoreographyEngine(bus, choreography=checkout(), **engine)
    orders = ChoreographedSaga(name="orders")
    coordinator.register(orders)
    await bus.start()
    await coordinator.start()
    try:
        # The initiator stays up until both end: it reports its own compensation too.
        await check_orders(orders, status)
    finally:
        await coordinator.stop()
        await bus.stop()


async def _run() -> None:
    """Initiate two orders; the template's participants and tracker do the rest."""
    from sagaz.choreography._transaction import status_from_log
    from sagaz.choreography.buses.redis_streams import (
        RedisStreamsBusConfig,
        RedisStreamsEventBus,
    )
    from sagaz.core.storage.saga_log.redis import RedisSagaLogStore

    intro(
        "Choreography over Redis Streams",
        "choreography",
        "Redis, the participants and a tracker",
    )
    bus = RedisStreamsEventBus(
        RedisStreamsBusConfig(
            url=REDIS_URL, stream_name=STREAM, consumer_group="orders", consumer_name="orders-1"
        )
    )
    log = RedisSagaLogStore(REDIS_URL)
    ending = checkout().completion_events
    try:
        await initiate(
            bus,
            lambda saga_id: status_from_log(log, saga_id, ending),
            saga_log=log,  # the order begins on the log too, published by its relay
        )
    finally:
        await log.close()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
