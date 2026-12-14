"""The transactional consumer inbox on PostgreSQL (#686, #707, #708).

Each test uses a business table, ``orders``, written by the handler through the
inbox's connection, and checks what was committed: the inbox claim and the
business row commit together or not at all.
"""

from __future__ import annotations

import asyncio
import uuid
from uuid import uuid4

import pytest

from sagaz.core.outbox.consumer_inbox import ConsumerInbox
from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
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
    store = PostgreSQLOutboxStorage(connection_string=database_url)
    await store.initialize()
    async with store._pool.acquire() as conn:
        await conn.execute("CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY)")
        await conn.execute("TRUNCATE orders, consumer_inbox")
    yield store
    await store.close()


async def orders(storage) -> list[str]:
    async with storage._pool.acquire() as conn:
        return [row["id"] for row in await conn.fetch("SELECT id FROM orders ORDER BY id")]


async def claims(storage) -> list[tuple[str, str]]:
    async with storage._pool.acquire() as conn:
        rows = await conn.fetch("SELECT consumer_name, event_id::text AS e FROM consumer_inbox")
        return sorted((row["consumer_name"], row["e"]) for row in rows)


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
    async with storage._pool.acquire() as conn:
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


async def test_an_old_inbox_key_is_migrated(database_url):
    """A database created before #686 keyed the inbox by event id alone."""
    import asyncpg

    name = f"sagaz_inbox_old_{uuid4().hex[:8]}"
    admin = await asyncpg.connect(database_url)
    try:
        await admin.execute(f"CREATE DATABASE {name}")
    finally:
        await admin.close()
    url = database_url.rsplit("/", 1)[0] + f"/{name}"
    old = await asyncpg.connect(url)
    try:
        await old.execute(
            "CREATE TABLE consumer_inbox (event_id UUID PRIMARY KEY, consumer_name VARCHAR(255)"
            " NOT NULL, source_topic VARCHAR(255) NOT NULL, event_type VARCHAR(255) NOT NULL,"
            " payload JSONB NOT NULL, consumed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),"
            " processing_duration_ms INTEGER)"
        )
    finally:
        await old.close()

    store = PostgreSQLOutboxStorage(connection_string=url)
    try:
        await store.initialize()
        async with store._pool.acquire() as conn:
            key = await conn.fetchval(
                "SELECT string_agg(a.attname, ',' ORDER BY array_position(c.conkey, a.attnum))"
                " FROM pg_constraint c JOIN pg_attribute a"
                " ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)"
                " WHERE c.conrelid = 'consumer_inbox'::regclass AND c.contype = 'p'"
            )
        assert key == "tenant_id,consumer_name,event_id"
    finally:
        await store.close()
        admin = await asyncpg.connect(database_url)
        try:
            await admin.execute(f"DROP DATABASE {name} WITH (FORCE)")
        finally:
            await admin.close()
