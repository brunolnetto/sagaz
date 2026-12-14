"""The outbox archive keeps the outbox's columns when the saga log's schema runs after it.

The saga log adds ``log_event_id`` to ``saga_outbox``; ``saga_outbox_archive`` is
created ``LIKE saga_outbox``. When the outbox's schema ran first, the archive lacked the
column, and ``export_all`` (``saga_outbox UNION ALL saga_outbox_archive``) failed.
Runs in a database of its own.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

asyncpg = pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


@pytest.fixture
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_archive_{uuid4().hex[:8]}"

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


async def columns(url: str, table: str) -> set[str]:
    conn = await asyncpg.connect(url)
    try:
        rows = await conn.fetch(
            "SELECT column_name FROM information_schema.columns WHERE table_name = $1", table
        )
    finally:
        await conn.close()
    return {row["column_name"] for row in rows}


async def test_the_archive_gains_log_event_id_when_the_saga_log_schema_runs_after(database_url):
    from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    outbox = PostgreSQLOutboxStorage(database_url, pool_min_size=1, pool_max_size=2)
    await outbox.initialize()
    log = PostgreSQLSagaLogStore(database_url)
    try:
        await log._get_pool()  # applies the saga log's schema
        assert "log_event_id" in await columns(database_url, "saga_outbox")
        assert await columns(database_url, "saga_outbox_archive") == await columns(
            database_url, "saga_outbox"
        )
        assert [record async for record in outbox.export_all()] == []
    finally:
        await log.close()
        await outbox.close()
