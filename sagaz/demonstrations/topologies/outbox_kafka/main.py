#!/usr/bin/env python3
"""
Outbox over Kafka: an outbox worker publishes saga outcomes to Kafka topics

Two order sagas record on the unified saga log in PostgreSQL, queueing their outcome in
``saga_outbox``. The ``local/kafka`` template runs PostgreSQL and Kafka but no worker, so
this process runs one (``OutboxWorker`` with a Kafka broker): it publishes the completed
order to ``order.placed`` and the compensated one to ``order.cancelled``, and marks each
row sent. Run more worker replicas in production: rows are claimed with ``SKIP LOCKED``.

Template: ``sagaz/deployment/resources/local/kafka/`` (``postgres``, ``kafka``).
Topology: "Outbox worker, Kafka" in ``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/kafka && docker compose up -d --wait
    sagaz demo run outbox_kafka
"""

from __future__ import annotations

import asyncio
import os

from sagaz.demonstrations.topologies._template import (
    check_topics,
    eventually,
    intro,
    kafka_topics,
    outbox_sent,
    record_orders,
    unique,
)

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5433/sagaz")
KAFKA = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")


async def run_worker(saga_ids: set[str], broker_type: str, **broker_config: object) -> None:
    """Run an outbox worker in this process until every saga's row is sent."""
    from sagaz.core.outbox.brokers.factory import create_broker
    from sagaz.core.outbox.worker import OutboxWorker
    from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage

    storage = PostgreSQLOutboxStorage(DATABASE_URL)
    await storage.initialize()
    broker = create_broker(broker_type, **broker_config)
    await broker.connect()
    try:
        await outbox_sent(DATABASE_URL, saga_ids, worker=OutboxWorker(storage, broker))
    finally:
        await broker.close()
        await storage.close()


async def _run() -> None:
    """Run two orders and publish their outcomes to Kafka with a worker in this process."""
    intro("Outbox over Kafka", "kafka", "PostgreSQL, Kafka and an outbox worker")
    print("1. Run two orders on the saga log in PostgreSQL:")
    saga_ids = set(await record_orders(DATABASE_URL, unique("kafka")))
    print("2. An outbox worker in this process publishes them to Kafka:")
    await run_worker(saga_ids, "kafka", bootstrap_servers=KAFKA)
    print("3. Read them back from the topics:")
    check_topics(await eventually(lambda: kafka_topics(KAFKA, saga_ids), "the Kafka messages"))


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
