"""What the topology demonstrations share (#865).

Each demonstration runs against a local template started with ``docker compose up -d
--wait`` from ``sagaz/deployment/resources/local/<template>/``, prints each step, and
raises if what it shows did not happen. The ``deployment-templates`` CI job runs each one
against its template (``scripts/template_e2e/``), so they stay true.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

import sagaz
from sagaz import Saga, action, compensate
from sagaz.core.config import SagaConfig
from sagaz.core.outbox.publication import Publication

if TYPE_CHECKING:
    from sagaz.core.outbox.worker import OutboxWorker

T = TypeVar("T")

#: The local templates, as installed with sagaz.
TEMPLATES = Path(sagaz.__file__).resolve().parent / "deployment" / "resources" / "local"

#: The topology reference: which services each topology needs.
REFERENCE = "docs/infrastructure/topologies.md"

#: The lifecycle events the order saga publishes through the outbox.
PUBLICATION = Publication({"SagaCompleted": "order.placed", "SagaRolledBack": "order.cancelled"})

#: The topic each order's outcome is published to, by the suffix of its saga id.
EXPECTED = {"ok": "order.placed", "declined": "order.cancelled"}

#: An order of this amount or less is charged; a larger one is declined and compensated.
LIMIT = 100


def intro(title: str, template: str, needs: str) -> None:
    """Print what the demonstration shows and what it runs against."""
    print(f"\n=== {title} ===")
    print(f"Template: sagaz/deployment/resources/local/{template}/ (docker compose up -d --wait)")
    print(f"Services: {needs}. See {REFERENCE}.\n")


async def eventually(
    probe: Callable[[], Awaitable[T | None]], what: str, timeout: float = 120.0
) -> T:
    """Poll ``probe`` until it returns something other than ``None``."""
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while True:
        try:
            found = await probe()
        except Exception as error:  # the stack may still be settling
            found, last = None, error
        else:
            last = None
        if found is not None:
            return found
        if time.monotonic() > deadline:
            msg = f"timed out after {timeout:.0f}s waiting for {what} (last error: {last!r})"
            raise TimeoutError(msg)
        await asyncio.sleep(1)


def check(condition: bool, message: str) -> None:
    """Raise with ``message`` unless ``condition`` holds; print it otherwise."""
    if not condition:
        raise AssertionError(message)
    print(f"  ok: {message}")


class OrderSaga(Saga):
    """Reserve stock, then charge; a declined charge releases the stock."""

    saga_name = "order"

    @action("reserve")
    async def reserve(self, ctx: dict[str, Any]) -> dict[str, Any]:
        return {"reservation": f"r-{ctx['order_id']}"}

    @compensate("reserve")
    async def release(self, ctx: dict[str, Any]) -> None:
        return None

    @action("charge", depends_on=["reserve"])
    async def charge(self, ctx: dict[str, Any]) -> dict[str, Any]:
        if ctx["amount"] > LIMIT:
            msg = "card declined"
            raise ValueError(msg)
        return {"charge": f"ch-{ctx['order_id']}"}


async def run_orders(config: SagaConfig, prefix: str) -> tuple[str, str]:
    """Run an order that completes and one that compensates; return their saga ids."""
    completed, compensated = f"{prefix}-ok", f"{prefix}-declined"
    await OrderSaga(config=config).run({"order_id": completed, "amount": 40}, saga_id=completed)
    try:
        await OrderSaga(config=config).run(
            {"order_id": compensated, "amount": 500}, saga_id=compensated
        )
    except Exception as error:
        print(f"  {compensated}: {type(error).__name__}: {error}")
    else:
        msg = f"{compensated} should have been compensated"
        raise AssertionError(msg)
    print(f"  ran {completed} (completes) and {compensated} (compensates)")
    return completed, compensated


def quiet(**kwargs: Any) -> SagaConfig:
    """A config without the default listeners, where a failed step is not retried."""
    return SagaConfig(metrics=False, logging=False, default_max_retries=0, **kwargs)


async def record_orders(database_url: str, prefix: str) -> tuple[str, str]:
    """Run both orders on the unified saga log in PostgreSQL, queueing their outcomes."""
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    log = PostgreSQLSagaLogStore(database_url)
    try:
        config = quiet(storage_layout="unified", saga_log=log, publish=PUBLICATION)
        return await run_orders(config, prefix)
    finally:
        await log.close()


async def outbox_sent(
    database_url: str, saga_ids: set[str], *, worker: OutboxWorker | None = None
) -> None:
    """Wait until each saga's outbox row is sent; run *worker*'s batches meanwhile."""
    from sagaz.core.outbox.types import OutboxStatus
    from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage

    storage = PostgreSQLOutboxStorage(database_url)
    await storage.initialize()
    try:

        async def all_sent() -> bool | None:
            if worker is not None:
                await worker.process_batch()
            rows = [r for s in saga_ids for r in await storage.get_events_by_saga(s)]
            sent = len(rows) == len(saga_ids) and all(r.status == OutboxStatus.SENT for r in rows)
            return True if sent else None

        await eventually(all_sent, "the outbox rows marked sent", timeout=180)
        check(True, "every outbox row was published and marked sent")
    finally:
        await storage.close()


def check_topics(topics: dict[str, str]) -> None:
    """Each saga's outcome reached the topic its outcome names."""
    for saga_id, topic in sorted(topics.items()):
        expected = EXPECTED[saga_id.rsplit("-", 1)[-1]]
        check(topic == expected, f"{saga_id} was published to {expected}")


async def kafka_topics(bootstrap: str, saga_ids: set[str]) -> dict[str, str] | None:
    """The Kafka topic of each saga's message, once every saga has one."""
    from aiokafka import AIOKafkaConsumer

    consumer = AIOKafkaConsumer(
        *EXPECTED.values(), bootstrap_servers=bootstrap, group_id=None, auto_offset_reset="earliest"
    )
    await consumer.start()
    try:
        batches = await consumer.getmany(timeout_ms=5000)
    finally:
        await consumer.stop()
    topics = {
        json.loads(r.value)["saga_id"]: r.topic for records in batches.values() for r in records
    }
    found = {s: t for s, t in topics.items() if s in saga_ids}
    return found if set(found) == saga_ids else None


async def redis_topics(url: str, stream: str, saga_ids: set[str]) -> dict[str, str] | None:
    """The topic of each saga's message on a Redis stream, once every saga has one."""
    import redis.asyncio as aioredis

    client = aioredis.from_url(url)
    try:
        entries = await client.xrange(stream)
    finally:
        await client.aclose()
    topics = {
        fields[b"header:saga_id"].decode(): fields[b"topic"].decode()
        for _, fields in entries
        if fields.get(b"header:saga_id", b"").decode() in saga_ids
    }
    return topics if set(topics) == saga_ids else None


def unique(prefix: str) -> str:
    """*prefix* and a random suffix, so a demonstration can run again on the same stack."""
    from uuid import uuid4

    return f"{prefix}-{uuid4().hex[:6]}"
