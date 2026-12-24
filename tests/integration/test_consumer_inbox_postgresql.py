"""The transactional consumer inbox on the PostgreSQL saga log (#686, #707, #708, #700).

Each test uses a business table, ``orders``, written by the handler through the
claim's connection, and checks what was committed: the ``saga_delivery`` claim and
the business row commit together or not at all.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from sagaz.core.outbox.consumer_inbox import ConsumerInbox
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
from sagaz.core.tenant import tenant_scope

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_inbox_{uuid4().hex[:8]}"

    def admin(sql: str) -> None:
        conn = psycopg2.connect(base)
        conn.autocommit = True
        try:
            conn.cursor().execute(sql)
        finally:
            conn.close()

    admin(f"CREATE DATABASE {name}")
    yield base.rsplit("/", 1)[0] + f"/{name}"
    admin(f"DROP DATABASE {name} WITH (FORCE)")


@pytest.fixture
async def storage(database_url):
    store = PostgreSQLSagaLogStore(database_url)
    pool = await store._get_pool()
    async with pool.acquire() as conn:
        await conn.execute("CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY)")
        await conn.execute("TRUNCATE orders, saga_delivery")
    yield store
    await store.close()


async def orders(storage) -> list[str]:
    async with (await storage._get_pool()).acquire() as conn:
        return [row["id"] for row in await conn.fetch("SELECT id FROM orders ORDER BY id")]


async def claims(storage) -> list[tuple[str, str]]:
    async with (await storage._get_pool()).acquire() as conn:
        rows = await conn.fetch(
            "SELECT participant, event_id FROM saga_delivery WHERE claimed_until IS NULL"
        )
        return sorted((row["participant"], row["event_id"]) for row in rows)


def deliver(inbox, event_id, handler, **kwargs):
    return inbox.process_in_transaction(
        event_id=event_id,
        source_topic="orders",
        event_type="OrderCreated",
        payload={"order_id": "o-1"},
        handler=handler,
        **kwargs,
    )


async def insert_order(payload, conn):
    await conn.execute("INSERT INTO orders (id) VALUES ($1)", payload["order_id"])
    return "created"


async def test_a_failing_handler_rolls_back_its_row_and_the_claim(storage):
    inbox = ConsumerInbox(storage, "orders-service")
    event_id = str(uuid.uuid4())

    async def insert_then_fail(payload, conn):
        await insert_order(payload, conn)
        msg = "downstream check failed"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError):
        await deliver(inbox, event_id, insert_then_fail)
    assert await orders(storage) == []
    assert await claims(storage) == []

    # The redelivery runs the handler, and it can succeed.
    assert await deliver(inbox, event_id, insert_order) == "created"
    assert await orders(storage) == ["o-1"]
    assert await claims(storage) == [("orders-service", event_id)]


async def test_a_lost_ack_redelivery_is_a_duplicate(storage):
    inbox = ConsumerInbox(storage, "orders-service")
    event_id = str(uuid.uuid4())
    assert await deliver(inbox, event_id, insert_order) == "created"
    # The commit happened, the broker ack was lost: the broker delivers again.
    assert await deliver(inbox, event_id, insert_order) is None
    assert await orders(storage) == ["o-1"]


async def test_concurrent_deliveries_run_the_handler_once(storage):
    inbox = ConsumerInbox(storage, "orders-service")
    event_id = str(uuid.uuid4())
    runs = []

    async def slow_insert(payload, conn):
        runs.append(1)
        await asyncio.sleep(0.2)  # the second delivery waits on the claim's key meanwhile
        return await insert_order(payload, conn)

    results = await asyncio.gather(
        deliver(inbox, event_id, slow_insert), deliver(inbox, event_id, slow_insert)
    )
    assert sorted(results, key=str) == [None, "created"]
    assert runs == [1]
    assert await orders(storage) == ["o-1"]


async def test_a_concurrent_delivery_runs_after_a_failed_one(storage):
    inbox = ConsumerInbox(storage, "orders-service")
    event_id = str(uuid.uuid4())

    async def slow_fail(payload, conn):
        await insert_order(payload, conn)
        await asyncio.sleep(0.2)
        msg = "failed"
        raise RuntimeError(msg)

    first = asyncio.create_task(deliver(inbox, event_id, slow_fail))
    await asyncio.sleep(0.05)  # the first holds the claim
    second = await deliver(inbox, event_id, insert_order)  # waits, then claims
    with pytest.raises(RuntimeError):
        await first
    assert second == "created"
    assert await orders(storage) == ["o-1"]


async def test_each_consumer_and_tenant_processes_the_event(storage):
    event_id = str(uuid.uuid4())
    runs = []

    async def record(payload, conn):
        runs.append(1)

    await deliver(ConsumerInbox(storage, "orders-service"), event_id, record)
    await deliver(ConsumerInbox(storage, "billing-service"), event_id, record)
    with tenant_scope("acme"):
        await deliver(ConsumerInbox(storage, "orders-service"), event_id, record)
    assert len(runs) == 3


async def test_a_caller_transaction_commits_the_claim(storage):
    inbox = ConsumerInbox(storage, "orders-service")
    event_id = str(uuid.uuid4())
    async with (await storage._get_pool()).acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        await deliver(inbox, event_id, insert_order, connection=conn)
        await tx.rollback()  # the caller decides: nothing is kept
    assert await orders(storage) == []
    assert await claims(storage) == []


async def test_process_idempotent_retries_a_failed_handler(storage):
    inbox = ConsumerInbox(storage, "orders-service")
    event_id = str(uuid.uuid4())
    calls = []

    async def flaky(payload):
        calls.append(1)
        if len(calls) == 1:
            msg = "down"
            raise RuntimeError(msg)
        return "ok"

    args = (event_id, "orders", "OrderCreated", {})
    with pytest.raises(RuntimeError):
        await inbox.process_idempotent(*args, flaky)
    assert await inbox.process_idempotent(*args, flaky) == "ok"
    assert await inbox.process_idempotent(*args, flaky) is None
    assert len(calls) == 2


async def test_process_idempotent_skips_a_live_reservation(storage):
    inbox = ConsumerInbox(storage, "orders-service", lease=timedelta(milliseconds=50))
    event_id = str(uuid.uuid4())
    assert await storage.lease_delivery("orders-service", event_id, timedelta(milliseconds=50))
    args = (event_id, "orders", "OrderCreated", {})
    assert await inbox.process_idempotent(*args, record_payload) is None
    await asyncio.sleep(0.1)  # the reservation of a crashed handler expired
    assert await inbox.process_idempotent(*args, record_payload) == "ok"
    assert await claims(storage) == [("orders-service", event_id)]


async def record_payload(payload):
    return "ok"


async def test_process_in_transaction_takes_over_an_expired_reservation(storage):
    inbox = ConsumerInbox(storage, "orders-service")
    event_id = str(uuid.uuid4())
    assert await storage.lease_delivery("orders-service", event_id, timedelta(milliseconds=10))
    await asyncio.sleep(0.05)  # the handler that held it crashed
    assert await deliver(inbox, event_id, insert_order) == "created"
    assert await orders(storage) == ["o-1"]
    assert await claims(storage) == [("orders-service", event_id)]


async def test_cleanup_deletes_old_deliveries_of_the_consumer(storage):
    inbox = ConsumerInbox(storage, "orders-service")
    await inbox.process_idempotent("evt-1", "orders", "T", {}, record_payload)
    await ConsumerInbox(storage, "billing-service").process_idempotent(
        "evt-1", "orders", "T", {}, record_payload
    )
    assert await inbox.cleanup_old_entries(older_than_days=1) == 0
    after = datetime.now(UTC) + timedelta(seconds=1)
    assert await storage.delete_deliveries("orders-service", after) == 1
    assert await claims(storage) == [("billing-service", "evt-1")]


async def test_release_drops_a_reservation_only(storage):
    await storage.lease_delivery("orders-service", "evt-1", timedelta(minutes=5))
    await storage.finish_delivery("orders-service", "evt-2")
    await storage.release_delivery("orders-service", "evt-1")
    await storage.release_delivery("orders-service", "evt-2")
    assert await claims(storage) == [("orders-service", "evt-2")]
    assert await storage.lease_delivery("orders-service", "evt-1", timedelta(minutes=5))
