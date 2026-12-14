"""End-to-end check of the ``local/cdc`` template (#866).

Two order sagas record on the unified saga log in the template's PostgreSQL; one
completes and one compensates, and each queues its outcome in ``saga_outbox``.
Debezium must stream both inserts to Kafka, and the worker in CDC mode must publish
them under their event types and mark them sent.
"""

from __future__ import annotations

import asyncio
import json
import os
from uuid import uuid4

from _common import PUBLICATION, check, eventually, quiet, run_orders

from sagaz.core.outbox.types import OutboxStatus
from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5433/sagaz")
KAFKA = os.getenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")
TOPICS = ("order.placed", "order.cancelled")


async def published(saga_ids: set[str]) -> dict[str, str] | None:
    """The topic of each saga's message in Kafka, once every saga has one."""
    from aiokafka import AIOKafkaConsumer

    consumer = AIOKafkaConsumer(
        *TOPICS, bootstrap_servers=KAFKA, group_id=None, auto_offset_reset="earliest"
    )
    await consumer.start()
    try:
        batches = await consumer.getmany(timeout_ms=5000)
    finally:
        await consumer.stop()
    topics = {}
    for records in batches.values():
        for record in records:
            saga_id = json.loads(record.value)["saga_id"]
            if saga_id in saga_ids:
                topics[saga_id] = record.topic
    return topics if set(topics) == saga_ids else None


async def main() -> None:
    log = PostgreSQLSagaLogStore(DATABASE_URL)
    config = quiet(storage_layout="unified", saga_log=log, publish=PUBLICATION)
    completed, compensated = await run_orders(config, f"cdc-{uuid4().hex[:6]}")
    await log.close()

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

        await eventually(all_sent, "the outbox rows marked sent", timeout=180)
        check(True, "the CDC worker marked both outbox rows sent")
    finally:
        await outbox.close()

    topics = await eventually(lambda: published({completed, compensated}), "the Kafka messages")
    check(topics[completed] == "order.placed", f"{completed} published to order.placed")
    check(topics[compensated] == "order.cancelled", f"{compensated} published to order.cancelled")


if __name__ == "__main__":
    asyncio.run(main())
