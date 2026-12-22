#!/usr/bin/env python3
"""
CDC with PostgreSQL logical replication: the outbox streamed from the WAL, no Debezium

Two order sagas record on the unified saga log in PostgreSQL, queueing their outcome in
``saga_outbox``. The template's worker, in CDC mode with the ``pg_logical`` source, reads
PostgreSQL's write-ahead log through a replication slot (``pgoutput``) and publishes each
inserted row to the Redis stream ``sage.outbox``, then marks it sent. Compared with
``cdc_debezium``: no Kafka Connect, no Kafka, one worker per slot.

Template: ``sagaz/deployment/resources/local/cdc_pg_logical/`` (``postgres`` with
``wal_level=logical``, ``redis``, ``outbox-worker``). Topology: "CDC, ``pg_logical``" in
``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/cdc_pg_logical && docker compose up -d --wait
    sagaz demo run cdc_pg_logical
"""

from __future__ import annotations

import asyncio

from sagaz.demonstrations.topologies._template import (
    check_topics,
    eventually,
    intro,
    outbox_sent,
    record_orders,
    redis_topics,
    unique,
)
from sagaz.demonstrations.topologies.outbox_redis.main import DATABASE_URL, REDIS_URL, STREAM


async def _run() -> None:
    """Run two orders; the worker streams their outbox rows from the WAL to Redis."""
    intro(
        "CDC with PostgreSQL logical replication",
        "cdc_pg_logical",
        "PostgreSQL with wal_level=logical, Redis and one CDC worker",
    )
    print("1. Run two orders on the saga log in PostgreSQL:")
    saga_ids = set(await record_orders(DATABASE_URL, unique("pglogical")))
    print("2. The worker streams the outbox inserts from the WAL and publishes them:")
    await outbox_sent(DATABASE_URL, saga_ids)
    print(f"3. Read them back from the Redis stream {STREAM}:")
    topics = await eventually(lambda: redis_topics(REDIS_URL, STREAM, saga_ids), "the messages")
    check_topics(topics)


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
