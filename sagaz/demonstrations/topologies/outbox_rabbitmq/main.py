#!/usr/bin/env python3
"""
Outbox over RabbitMQ: saga outcomes routed through a topic exchange

Two order sagas record on the unified saga log in PostgreSQL, queueing their outcome in
``saga_outbox``. A queue is bound to the ``sage.outbox`` topic exchange first (RabbitMQ
drops a message no queue is bound for), then an outbox worker in this process publishes
each outcome with its event type as the routing key and marks it sent.

Template: ``sagaz/deployment/resources/local/rabbitmq/`` (``postgres``, ``rabbitmq``).
Topology: "Outbox worker, RabbitMQ" in ``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/rabbitmq && docker compose up -d --wait
    sagaz demo run outbox_rabbitmq
"""

from __future__ import annotations

import asyncio
import json
import os

from sagaz.demonstrations.topologies._template import (
    check_topics,
    eventually,
    intro,
    record_orders,
    unique,
)
from sagaz.demonstrations.topologies.outbox_kafka.main import DATABASE_URL, run_worker

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")
EXCHANGE = "sage.outbox"


async def _run() -> None:
    """Bind a queue, run two orders, and receive their outcomes from RabbitMQ."""
    import aio_pika

    intro("Outbox over RabbitMQ", "rabbitmq", "PostgreSQL, RabbitMQ and an outbox worker")
    connection = await aio_pika.connect_robust(RABBITMQ_URL)
    try:
        channel = await connection.channel()
        exchange = await channel.declare_exchange(
            EXCHANGE, aio_pika.ExchangeType.TOPIC, durable=True
        )
        queue = await channel.declare_queue(exclusive=True)
        await queue.bind(exchange, "order.*")
        print(f"1. Bound a queue to the {EXCHANGE} exchange for order.*")

        print("2. Run two orders on the saga log in PostgreSQL:")
        saga_ids = set(await record_orders(DATABASE_URL, unique("rabbitmq")))
        print("3. An outbox worker in this process publishes them to RabbitMQ:")
        await run_worker(saga_ids, "rabbitmq", url=RABBITMQ_URL)

        topics: dict[str, str] = {}

        async def received() -> dict[str, str] | None:
            while message := await queue.get(no_ack=True, fail=False):
                topics[json.loads(message.body)["saga_id"]] = message.routing_key or ""
            return topics if saga_ids <= set(topics) else None

        print("4. Receive them on the queue:")
        await eventually(received, "the RabbitMQ messages")
        check_topics({s: topics[s] for s in saga_ids})
    finally:
        await connection.close()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
