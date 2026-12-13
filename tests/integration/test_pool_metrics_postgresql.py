"""The asyncpg pools sagaz creates, exported on scrape (#735).

Runs against the PostgreSQL container, or the server in ``SAGAZ_TEST_POSTGRES_URL``,
in a database of its own.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from sagaz.core.storage._pool_metrics import tracked_pools

asyncpg = pytest.importorskip("asyncpg")
pytest.importorskip("prometheus_client")
from prometheus_client import REGISTRY  # noqa: E402

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    """A database of its own: the saga log's schema changes the shared outbox table."""
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_pools_{uuid4().hex[:8]}"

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


def gauge(name: str, pool: str) -> float | None:
    return REGISTRY.get_sample_value(name, {"backend": "postgresql", "pool": pool})


async def test_a_saga_store_pool_is_exported_until_it_closes(database_url):
    from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

    before = tracked_pools().get("saga", 0)
    storage = PostgreSQLSagaStorage(database_url, pool_min_size=1, pool_max_size=3)
    async with storage:
        assert tracked_pools().get("saga", 0) == before + 1
        assert gauge("sagaz_db_pool_max", "saga") == 3 * (before + 1)
        free = gauge("sagaz_db_pool_available", "saga")
        pool = await storage._get_pool()
        async with pool.acquire():
            assert gauge("sagaz_db_pool_available", "saga") == free - 1
        assert gauge("sagaz_db_pool_available", "saga") == free
    assert tracked_pools().get("saga", 0) == before


async def test_an_exhausted_pool_reports_zero(database_url):
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    store = PostgreSQLSagaLogStore(database_url, pool_min_size=1, pool_max_size=2)
    try:
        pool = await store._get_pool()
        async with pool.acquire(), pool.acquire():
            assert gauge("sagaz_db_pool_available", "saga_log") == 0
        assert gauge("sagaz_db_pool_available", "saga_log") == 2
    finally:
        await store.close()
    assert gauge("sagaz_db_pool_max", "saga_log") is None


async def test_the_storage_manager_exports_its_shared_pool(database_url):
    from sagaz.core.storage.manager import StorageManager

    manager = StorageManager(database_url, pool_min_size=1, pool_max_size=4)
    await manager.initialize()
    try:
        assert gauge("sagaz_db_pool_max", "shared") == 4
    finally:
        await manager.close()
    assert gauge("sagaz_db_pool_max", "shared") is None


async def test_the_outbox_and_event_store_pools_are_named(database_url):
    from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
    from sagaz.core.storage.event_store.postgresql import PostgreSQLEventStore

    outbox = PostgreSQLOutboxStorage(database_url, pool_min_size=1, pool_max_size=2)
    events = PostgreSQLEventStore(database_url, pool_min_size=1, pool_max_size=2)
    await outbox.initialize()
    await events._get_pool()
    try:
        assert gauge("sagaz_db_pool_max", "outbox") == 2
        assert gauge("sagaz_db_pool_max", "event_store") == 2
    finally:
        await outbox.close()
        await events.close()
    assert tracked_pools().get("outbox", 0) == 0
    assert tracked_pools().get("event_store", 0) == 0
