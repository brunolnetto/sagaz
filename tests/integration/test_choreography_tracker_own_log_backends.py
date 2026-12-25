"""A tracker on a saga log of its own (#630), on PostgreSQL and Redis.

Re-runs :class:`TestParity` and :class:`TestTwoTrackers` of
``tests/unit/test_choreography_tracker_own_log.py``: the statuses a recording tracker
keeps on the log are those of an in-memory tracker, and two trackers on one log write
each event once. Every test uses correlation ids of its own, so tests share a database.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

from tests.unit.test_choreography_tracker_own_log import TestParity, TestTwoTrackers

pytestmark = [pytest.mark.integration]

__all__ = ["TestParity", "TestTwoTrackers"]


@pytest.fixture(scope="module")
def database_url(postgres_container):
    psycopg2 = pytest.importorskip("psycopg2")
    base = postgres_container.get_connection_url().replace(
        "postgresql+psycopg2://", "postgresql://"
    )
    name = f"sagaz_tracker_{uuid4().hex[:8]}"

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


async def _drop_keys(url: str, prefix: str) -> None:
    import redis.asyncio as redis

    client = redis.from_url(url)
    try:
        keys = [k async for k in client.scan_iter(match=f"*{prefix}*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


@pytest.fixture(params=["postgresql", "redis"])
async def log(request):
    if request.param == "postgresql":
        pytest.importorskip("asyncpg")
        from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

        store = PostgreSQLSagaLogStore(request.getfixturevalue("database_url"))
        yield store
        await store.close()
        return
    pytest.importorskip("redis")
    redis_url = request.getfixturevalue("redis_url")
    if redis_url is None:
        pytest.skip("no Redis server")
    from sagaz.core.storage.saga_log.redis import RedisSagaLogStore

    prefix = f"sagaz:test:{uuid4().hex[:8]}"
    store = RedisSagaLogStore(redis_url, prefix=prefix)
    yield store
    await store.close()
    await _drop_keys(redis_url, prefix)
