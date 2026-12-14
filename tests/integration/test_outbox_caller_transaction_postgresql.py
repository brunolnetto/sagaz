"""An outbox row commits with the business row only on the same connection (#641).

``PostgreSQLOutboxStorage.insert(event, connection=conn)`` writes through the
caller's connection, inside its transaction. Without ``connection=``, the storage
takes its own pooled connection: sharing the database is not sharing the
transaction, and a rolled back business write leaves its event behind.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from sagaz.core.outbox.types import OutboxEvent
from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_outbox_tx_{uuid4().hex[:8]}"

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
        await conn.execute("TRUNCATE orders, saga_outbox")
    yield store
    await store.close()


def order_created(order_id: str) -> OutboxEvent:
    return OutboxEvent(
        saga_id=f"saga-{order_id}",
        event_type="OrderCreated",
        aggregate_type="order",
        aggregate_id=order_id,
        payload={"order_id": order_id},
    )


async def committed(storage) -> tuple[list[str], list[str]]:
    async with storage._pool.acquire() as conn:
        orders = [r["id"] for r in await conn.fetch("SELECT id FROM orders ORDER BY id")]
        events = [
            r["aggregate_id"]
            for r in await conn.fetch("SELECT aggregate_id FROM saga_outbox ORDER BY 1")
        ]
    return orders, events


class RollbackError(Exception):
    """Raised to roll the business transaction back."""


async def test_the_business_row_and_its_event_commit_together(storage):
    async with storage._pool.acquire() as conn, conn.transaction():
        await conn.execute("INSERT INTO orders (id) VALUES ('o-1')")
        await storage.insert(order_created("o-1"), connection=conn)
    assert await committed(storage) == (["o-1"], ["o-1"])


async def test_a_rolled_back_transaction_keeps_neither(storage):
    with pytest.raises(RollbackError):
        async with storage._pool.acquire() as conn, conn.transaction():
            await conn.execute("INSERT INTO orders (id) VALUES ('o-1')")
            await storage.insert(order_created("o-1"), connection=conn)
            raise RollbackError
    assert await committed(storage) == ([], [])


async def test_without_the_connection_the_event_outlives_a_rollback(storage):
    """The same database is not the same transaction: the event is already committed."""
    with pytest.raises(RollbackError):
        async with storage._pool.acquire() as conn, conn.transaction():
            await conn.execute("INSERT INTO orders (id) VALUES ('o-1')")
            await storage.insert(order_created("o-1"))  # its own pooled connection
            raise RollbackError
    assert await committed(storage) == ([], ["o-1"])
