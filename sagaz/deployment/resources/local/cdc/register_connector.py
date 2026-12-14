"""One-shot setup of the cdc template: the outbox table, then the Debezium connector.

Debezium's publication names ``public.saga_outbox``, so the table must exist before
the connector starts. This creates it and the change topic the worker reads, registers the connector configuration at
``CONNECTOR_CONFIG`` (the shipped ``local/postgres/debezium/saga-outbox-connector.json``)
with Kafka Connect, and waits until the connector streams from its replication slot.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path

from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
from sagaz.integrations.cdc.debezium_connect import (
    connector_status,
    is_running,
    register_connector,
)

logger = logging.getLogger("register_connector")

TIMEOUT = 300.0


async def _retry(what: str, attempt: Callable[[], Awaitable[object]]) -> None:
    """Await ``attempt()`` until it returns a truthy value, for up to ``TIMEOUT`` seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TIMEOUT
    while True:
        try:
            result = await attempt()
            if result:
                return
            error: Exception | None = None
        except Exception as exc:
            error = exc
        if loop.time() > deadline:
            msg = f"gave up waiting for {what}: {error}"
            raise TimeoutError(msg)
        logger.info("waiting for %s (%s)", what, error or "not yet")
        await asyncio.sleep(3)


async def _create_outbox_table(database_url: str) -> bool:
    storage = PostgreSQLOutboxStorage(database_url)
    await storage.initialize()
    await storage.close()
    return True


async def _create_change_topic(bootstrap_servers: str, topic: str) -> bool:
    """Create the topic the worker reads, so that it need not wait for Debezium to."""
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic

    admin = AIOKafkaAdminClient(bootstrap_servers=bootstrap_servers)
    await admin.start()
    try:
        if topic not in await admin.list_topics():
            await admin.create_topics([NewTopic(topic, num_partitions=1, replication_factor=1)])
    finally:
        await admin.close()
    return True


async def _slot_active(database_url: str, slot: str) -> bool:
    import asyncpg

    conn = await asyncpg.connect(database_url)
    try:
        query = "SELECT active FROM pg_replication_slots WHERE slot_name = $1"
        return bool(await conn.fetchval(query, slot))
    finally:
        await conn.close()


async def main() -> None:
    database_url = os.environ["DATABASE_URL"]
    connect_url = os.environ["CONNECT_URL"]
    config = json.loads(Path(os.environ["CONNECTOR_CONFIG"]).read_text(encoding="utf-8"))

    topic = f"{config['topic.prefix']}.public.saga_outbox"

    await _retry("PostgreSQL", lambda: _create_outbox_table(database_url))
    await _retry(
        "Kafka", lambda: _create_change_topic(os.environ["KAFKA_BOOTSTRAP_SERVERS"], topic)
    )
    await _retry("Kafka Connect", lambda: register_connector(connect_url, config))
    await _retry("the connector", lambda: _running(connect_url))
    await _retry("the replication slot", lambda: _slot_active(database_url, config["slot.name"]))
    logger.info("the outbox connector streams from slot %s", config["slot.name"])


async def _running(connect_url: str) -> bool:
    return is_running(await connector_status(connect_url))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    asyncio.run(main())
