"""The saga log's summaries for ``SagaStallMonitor`` on PostgreSQL and Redis (#630).

The same scenarios as ``tests/unit/core/test_saga_log_summary.py``. On PostgreSQL they
run as an ordinary role (no superuser, no BYPASSRLS) that owns the tables, so they prove
the system-scope poll passes row-level security and sees every tenant.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from sagaz.core.storage.saga_log._sql_summary import _PG_IDLE
from tests.unit.core import _saga_log_summary_scenarios as scenarios

pytestmark = pytest.mark.integration


@pytest.fixture
async def pg_log(app_role_url):
    pytest.importorskip("asyncpg")
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    log = PostgreSQLSagaLogStore(app_role_url)
    yield log
    await log.close()


@pytest.fixture
async def redis_log(redis_url):
    pytest.importorskip("redis")
    if redis_url is None:
        pytest.skip("no Redis server")
    from sagaz.core.storage.saga_log.redis import RedisSagaLogStore

    prefix = f"sagaz:test:{uuid4().hex[:8]}"
    log = RedisSagaLogStore(redis_url, prefix=prefix)
    yield log
    client = await log._client()
    keys = [k async for k in client.scan_iter(match=f"*{prefix}*")]
    if keys:
        await client.delete(*keys)
    await log.close()


@pytest.mark.xdist_group(name="postgres")
@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda s: s.__name__)
async def test_postgresql(scenario, pg_log):
    await scenario(pg_log)


@pytest.mark.xdist_group(name="redis")
@pytest.mark.parametrize("scenario", scenarios.SCENARIOS, ids=lambda s: s.__name__)
async def test_redis(scenario, redis_log):
    await scenario(redis_log)


@pytest.mark.xdist_group(name="postgres")
async def test_the_idle_query_reads_the_status_index(pg_log, isolated_postgres_url):
    asyncpg = pytest.importorskip("asyncpg")
    await pg_log.participants()  # create the schema
    conn = await asyncpg.connect(isolated_postgres_url)
    try:
        await conn.execute("SET enable_seqscan = off")  # a tiny table is scanned otherwise
        plan = await conn.fetch("EXPLAIN " + _PG_IDLE, None, 300.0, r"\_\_sagaz\_%")
    finally:
        await conn.close()
    assert "idx_saga_transaction_status" in "\n".join(r[0] for r in plan)
