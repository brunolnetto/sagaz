"""End-to-end checks of the older local presets (#877): postgres (HA), kafka, rabbitmq, redis.

These presets run no sagaz service, so this process does. Two order sagas record on
the unified saga log in the preset's PostgreSQL; one completes and one compensates.

- kafka, rabbitmq, redis: an outbox worker in this process publishes both outcomes
  to the preset's broker and marks them sent; the check reads them back from it. Their
  Grafana lists the sagaz dashboards, on its provisioned Prometheus datasource (#882).
- postgres (HA): the sagas write to the primary; the check reads both transactions
  back from the replica through the read pool, and queries the write pool.

    python scripts/template_e2e/presets.py <postgres|kafka|rabbitmq|redis>
"""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import uuid4

from _common import PUBLICATION, check, eventually, http_json, quiet, run_orders

from sagaz.core.outbox.brokers.factory import create_broker
from sagaz.core.outbox.types import OutboxStatus
from sagaz.core.outbox.worker import OutboxWorker
from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

# The broker presets publish PostgreSQL on 5433; the HA preset on 5432 (primary),
# 6432 (write pool, to the primary) and 6433 (read pool, to the replica).
DATABASE_URL = "postgresql://postgres:postgres@localhost:5433/sagaz"
HA_URL = "postgresql://postgres:postgres@localhost:{port}/sagaz"
TOPICS = ("order.placed", "order.cancelled")
EXPECTED = {"ok": "order.placed", "declined": "order.cancelled"}
GRAFANA = "http://localhost:3000"

Received = Callable[[set[str]], Awaitable[dict[str, str] | None]]


async def record_orders(database_url: str, prefix: str) -> tuple[str, str]:
    log = PostgreSQLSagaLogStore(database_url)
    try:
        config = quiet(storage_layout="unified", saga_log=log, publish=PUBLICATION)
        return await run_orders(config, f"{prefix}-{uuid4().hex[:6]}")
    finally:
        await log.close()


async def publish_outbox(broker: Any, saga_ids: set[str]) -> None:
    """Run an outbox worker here until every saga's outbox row is sent."""
    storage = PostgreSQLOutboxStorage(DATABASE_URL)
    await storage.initialize()
    await broker.connect()
    worker = OutboxWorker(storage, broker)
    try:

        async def all_sent() -> bool | None:
            await worker.process_batch()
            rows = [r for s in saga_ids for r in await storage.get_events_by_saga(s)]
            sent = len(rows) == len(saga_ids) and all(r.status == OutboxStatus.SENT for r in rows)
            return True if sent else None

        await eventually(all_sent, "the outbox rows marked sent")
        check(True, "the worker published every outbox row and marked it sent")
    finally:
        await broker.close()
        await storage.close()


def check_topics(topics: dict[str, str]) -> None:
    for saga_id, topic in sorted(topics.items()):
        expected = EXPECTED[saga_id.rsplit("-", 1)[-1]]
        check(topic == expected, f"{saga_id} published to {expected}")


async def redis_received(saga_ids: set[str]) -> dict[str, str] | None:
    import redis.asyncio as aioredis

    client = aioredis.from_url("redis://localhost:6379")
    try:
        entries = await client.xrange("sage.outbox")
    finally:
        await client.aclose()
    topics = {
        fields[b"header:saga_id"].decode(): fields[b"topic"].decode()
        for _, fields in entries
        if fields.get(b"header:saga_id", b"").decode() in saga_ids
    }
    return topics if set(topics) == saga_ids else None


async def kafka_received(saga_ids: set[str]) -> dict[str, str] | None:
    from aiokafka import AIOKafkaConsumer

    consumer = AIOKafkaConsumer(
        *TOPICS, bootstrap_servers="localhost:9092", group_id=None, auto_offset_reset="earliest"
    )
    await consumer.start()
    try:
        batches = await consumer.getmany(timeout_ms=5000)
    finally:
        await consumer.stop()
    topics = {
        json.loads(r.value)["saga_id"]: r.topic for records in batches.values() for r in records
    }
    topics = {s: t for s, t in topics.items() if s in saga_ids}
    return topics if set(topics) == saga_ids else None


async def broker_preset(name: str, **broker_config: Any) -> None:
    completed, compensated = await record_orders(DATABASE_URL, name)
    saga_ids = {completed, compensated}
    receive: Received = redis_received if name == "redis" else kafka_received
    await publish_outbox(create_broker(name, **broker_config), saga_ids)
    check_topics(await eventually(lambda: receive(saga_ids), f"the {name} messages"))


async def rabbitmq_preset() -> None:
    """A queue bound before the worker publishes receives both outcomes."""
    import aio_pika

    url = "amqp://guest:guest@localhost:5672/"
    connection = await aio_pika.connect_robust(url)
    try:
        channel = await connection.channel()
        exchange = await channel.declare_exchange(
            "sage.outbox", aio_pika.ExchangeType.TOPIC, durable=True
        )
        queue = await channel.declare_queue(exclusive=True)
        await queue.bind(exchange, "order.*")

        completed, compensated = await record_orders(DATABASE_URL, "rabbitmq")
        saga_ids = {completed, compensated}
        await publish_outbox(create_broker("rabbitmq", url=url), saga_ids)

        topics: dict[str, str] = {}

        async def received() -> dict[str, str] | None:
            while message := await queue.get(no_ack=True, fail=False):
                topics[json.loads(message.body)["saga_id"]] = message.routing_key or ""
            return topics if saga_ids <= set(topics) else None

        await eventually(received, "the RabbitMQ messages")
        check_topics({s: topics[s] for s in saga_ids})
    finally:
        await connection.close()


async def ha_preset() -> None:
    """Sagas written to the primary are read back from the replica's pool."""
    import asyncpg

    completed, compensated = await record_orders(HA_URL.format(port=5432), "ha")
    query = "SELECT transaction_id, status FROM saga_transaction WHERE transaction_id = ANY($1)"
    ids = [completed, compensated]

    primary = await asyncpg.connect(HA_URL.format(port=5432))
    try:
        written = dict(await primary.fetch(query, ids))
    finally:
        await primary.close()
    check(len(set(written.values())) == 2, f"the primary recorded {written}")

    async def replicated() -> bool | None:
        replica = await asyncpg.connect(HA_URL.format(port=6433))
        try:
            standby = await replica.fetchval("SELECT pg_is_in_recovery()")
            read = dict(await replica.fetch(query, ids))
        finally:
            await replica.close()
        return standby if read == written else None

    check(await eventually(replicated, "both transactions on the replica"), "6433 reads a standby")
    check(True, "the replica serves both transactions through pgbouncer-ro")

    # Transaction pooling: no prepared statements survive across transactions.
    pool = await asyncpg.connect(HA_URL.format(port=6432), statement_cache_size=0)
    try:
        check(not await pool.fetchval("SELECT pg_is_in_recovery()"), "6432 writes the primary")
    finally:
        await pool.close()


async def grafana_provisioned() -> None:
    """Grafana has the Prometheus datasource and the sagaz dashboards (#882)."""

    async def dashboards() -> set[str] | None:
        uids = {d["uid"] for d in http_json(f"{GRAFANA}/api/search?type=dash-db")}
        return uids if "sagaz-saga-monitoring" in uids else None

    uids = await eventually(dashboards, "Grafana to load the sagaz dashboards")
    check(True, f"Grafana lists the sagaz dashboards: {sorted(uids)}")
    sources = {d["type"] for d in http_json(f"{GRAFANA}/api/datasources")}
    check("prometheus" in sources, f"Grafana has a Prometheus datasource ({sorted(sources)})")


def with_grafana(preset: Callable[[], Awaitable[None]]) -> Callable[[], Awaitable[None]]:
    async def checked() -> None:
        await preset()
        await grafana_provisioned()

    return checked


PRESETS: dict[str, Callable[[], Awaitable[None]]] = {
    "postgres": ha_preset,
    "kafka": with_grafana(lambda: broker_preset("kafka", bootstrap_servers="localhost:9092")),
    "rabbitmq": with_grafana(rabbitmq_preset),
    "redis": with_grafana(lambda: broker_preset("redis", url="redis://localhost:6379")),
}


if __name__ == "__main__":
    asyncio.run(PRESETS[sys.argv[1]]())
