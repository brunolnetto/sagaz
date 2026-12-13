"""``saga_idle_summary`` of PostgreSQLSagaStorage against a real PostgreSQL (#734).

The scenarios run as an ordinary role (no superuser, no BYPASSRLS), so they prove the
system-scope poll passes row-level security and sees every tenant.
"""

from __future__ import annotations

import pytest

from sagaz.core.storage.backends.postgresql._saga_maintenance import _IDLE_SUMMARY
from tests.unit.core.storage.backends import _saga_idle_scenarios as scenarios

pytestmark = pytest.mark.integration

asyncpg = pytest.importorskip("asyncpg")


def _storage(url):
    from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

    return PostgreSQLSagaStorage(url, pool_min_size=1, pool_max_size=2)


@pytest.fixture
async def storage(app_role_url, isolated_postgres_url):
    async with _storage(app_role_url) as s:
        s.admin_url = isolated_postgres_url  # a superuser, to age rows past RLS
        yield s


async def age(storage, tenant, saga_id, seconds):
    conn = await asyncpg.connect(storage.admin_url)
    try:
        await conn.execute(
            "UPDATE sagas SET updated_at = NOW() - make_interval(secs => $1)"
            " WHERE tenant_id = $2 AND saga_id = $3",
            float(seconds),
            tenant,
            saga_id,
        )
    finally:
        await conn.close()


@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda s: s.__name__)
async def test_scenario(scenario, storage):
    await scenario(storage, age)


async def test_empty_storage_has_no_rows(storage):
    await scenarios.empty_storage_has_no_rows(storage)


async def test_the_poll_reads_the_active_saga_index(storage):
    conn = await asyncpg.connect(storage.admin_url)
    try:
        await conn.execute("SET enable_seqscan = off")  # a tiny table is scanned otherwise
        plan = await conn.fetch(
            "EXPLAIN " + _IDLE_SUMMARY.format(condition="TRUE"), 300.0, r"\_\_sagaz\_%"
        )
    finally:
        await conn.close()
    assert "idx_sagas_active" in " ".join(row[0] for row in plan)
