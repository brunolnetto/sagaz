"""End-to-end check of the ``local/outbox`` template (#866).

Two order sagas record on the unified saga log in the template's PostgreSQL; one
completes and one compensates, and each queues its outcome in ``saga_outbox``. The
template's outbox worker must publish both to the Redis stream and mark them sent.
"""

from __future__ import annotations

import asyncio
import os
from uuid import uuid4

from _common import PUBLICATION, check, eventually, quiet, run_orders

from sagaz.core.outbox.types import OutboxStatus
from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5433/sagaz")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
STREAM = "sage.outbox"


async def published(saga_ids: set[str]) -> dict[str, str] | None:
    """The topic of each saga's message on the stream, once every saga has one."""
    import redis.asyncio as aioredis

    client = aioredis.from_url(REDIS_URL)
    try:
        entries = await client.xrange(STREAM)
    finally:
        await client.aclose()
    topics = {
        fields[b"header:saga_id"].decode(): fields[b"topic"].decode()
        for _, fields in entries
        if fields.get(b"header:saga_id", b"").decode() in saga_ids
    }
    return topics if set(topics) == saga_ids else None


async def main() -> None:
    log = PostgreSQLSagaLogStore(DATABASE_URL)
    config = quiet(storage_layout="unified", saga_log=log, publish=PUBLICATION)
    completed, compensated = await run_orders(config, f"outbox-{uuid4().hex[:6]}")
    await log.close()

    topics = await eventually(lambda: published({completed, compensated}), "the published events")
    check(topics[completed] == "order.placed", f"{completed} published order.placed")
    check(topics[compensated] == "order.cancelled", f"{compensated} published order.cancelled")

    outbox = PostgreSQLOutboxStorage(DATABASE_URL)
    await outbox.initialize()
    try:

        async def all_sent() -> bool | None:
            rows = [r for s in (completed, compensated) for r in await outbox.get_events_by_saga(s)]
            return (
                True
                if len(rows) == 2 and all(r.status == OutboxStatus.SENT for r in rows)
                else None
            )

        await eventually(all_sent, "the outbox rows marked sent")
        check(True, "the worker marked every outbox row sent")
    finally:
        await outbox.close()


if __name__ == "__main__":
    asyncio.run(main())
