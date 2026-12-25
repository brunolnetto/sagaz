"""The tracker's incremental fold on PostgreSQL (#738).

Re-runs ``tests/unit/test_choreography_incremental_fold.py`` on the PostgreSQL unified
saga log. Every scenario uses its own correlation id, so the tests share one database.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from tests.unit.test_choreography_incremental_fold import TestLogFold, fixed_clock

pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]

__all__ = ["TestLogFold", "fixed_clock"]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_fold_{uuid4().hex[:8]}"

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
async def log(database_url):
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    store = PostgreSQLSagaLogStore(database_url)
    yield store
    await store.close()
