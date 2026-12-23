#!/usr/bin/env python3
"""
Outbox over Redis Streams: sagas publish their outcome through PostgreSQL and a worker

Two order sagas record on the unified saga log in PostgreSQL. One completes and one
compensates, and each queues its outcome in ``saga_outbox`` in the same write as its last
event (a ``Publication``). The template's outbox worker reads the table and publishes each
row to the Redis stream ``sage.outbox``, then marks it sent: an outcome is published only
if the saga recorded it, and is not lost if the process stops right after.

Template: ``sagaz/deployment/resources/local/outbox/`` (``postgres``, ``redis``,
``outbox-worker``). Topology: "Outbox worker, Redis Streams" in
``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/outbox && docker compose up -d --wait
    sagaz demo run outbox_redis
"""

from __future__ import annotations

import asyncio
import os

from sagaz.demonstrations.topologies._template import (
    check_topics,
    eventually,
    intro,
    outbox_sent,
    record_orders,
    redis_topics,
    unique,
)

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5433/sagaz")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
STREAM = "sage.outbox"


async def _run() -> None:
    """Run two orders and watch the template's worker publish their outcomes to Redis."""
    intro("Outbox over Redis Streams", "outbox", "PostgreSQL, Redis and the outbox worker")
    print("1. Run two orders on the saga log in PostgreSQL:")
    saga_ids = set(await record_orders(DATABASE_URL, unique("outbox")))
    print("2. The template's worker publishes each queued outcome:")
    await outbox_sent(DATABASE_URL, saga_ids)
    print(f"3. Read them back from the Redis stream {STREAM}:")
    topics = await eventually(lambda: redis_topics(REDIS_URL, STREAM, saga_ids), "the messages")
    check_topics(topics)


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
