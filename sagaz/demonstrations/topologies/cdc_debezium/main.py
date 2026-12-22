#!/usr/bin/env python3
"""
CDC with Debezium: the outbox table streamed to Kafka from PostgreSQL's WAL

Two order sagas record on the unified saga log in PostgreSQL, queueing their outcome in
``saga_outbox``. Nobody polls the table: Debezium reads PostgreSQL's write-ahead log
(``wal_level=logical``) and streams each insert to Kafka, and the template's worker in CDC
mode (``SAGAZ_OUTBOX_MODE=cdc``) publishes each one under its event type and marks it sent.

Template: ``sagaz/deployment/resources/local/cdc/`` (``postgres``, ``kafka``, ``connect``,
``register-connector``, ``outbox-worker``). Topology: "CDC, Debezium" in
``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/cdc && docker compose up -d --wait
    sagaz demo run cdc_debezium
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


async def _run() -> None:
    """Run two orders; Debezium and the CDC worker carry their outcomes to Kafka."""
    intro(
        "CDC with Debezium",
        "cdc",
        "PostgreSQL with wal_level=logical, Kafka, Kafka Connect with Debezium, the worker",
    )
    print("1. Run two orders on the saga log in PostgreSQL:")
    saga_ids = set(await record_orders(DATABASE_URL, unique("cdc")))
    print("2. Debezium streams the outbox inserts; the CDC worker publishes them:")
    await outbox_sent(DATABASE_URL, saga_ids)
    print("3. Read them back from the topics:")
    check_topics(await eventually(lambda: kafka_topics(KAFKA, saga_ids), "the Kafka messages"))


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
