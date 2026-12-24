"""The Redis saga log (3.0 cutover): the shared contracts, and concurrent writers.

Runs against the Redis container, or the server in ``SAGAZ_TEST_REDIS_URL``. Each test
uses a key prefix of its own, so tests never see each other's records.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from sagaz.core.storage.saga_log import Activity, ConcurrencyError, LogWrite, StatusChange
from sagaz.core.storage.saga_log.redis import RedisSagaLogStore
from sagaz.core.tenant import system_scope
from tests.unit.core.test_saga_log import TestContract, TestGuardsAndOutbox, event, tx
from tests.unit.core.test_saga_log_export import TestExportContract
from tests.unit.core.test_saga_log_recorded_at import TestRecordedAtContract

pytest.importorskip("redis")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="redis")]

# The shared contracts, on Redis
__all__ = ["TestContract", "TestExportContract", "TestGuardsAndOutbox", "TestRecordedAtContract"]


@pytest.fixture
def prefix() -> str:
    return f"sagaz:test:{uuid4().hex[:8]}"


async def _drop(url: str, prefix: str) -> None:
    import redis.asyncio as redis

    client = redis.from_url(url)
    try:
        keys = [k async for k in client.scan_iter(match=f"*{prefix}*")]
        if keys:
            await client.delete(*keys)
    finally:
        await client.aclose()


@pytest.fixture
async def store(redis_url, prefix):
    if redis_url is None:
        pytest.skip("no Redis server")
    log = RedisSagaLogStore(redis_url, prefix=prefix)
    yield log
    await log.close()
    await _drop(redis_url, prefix)


async def test_concurrent_writers_never_share_a_sequence(store, redis_url, prefix):
    other = RedisSagaLogStore(redis_url, prefix=prefix)
    try:
        await asyncio.gather(
            *(
                (store if i % 2 else other).write(LogWrite(events=[event(event_type=str(i))]))
                for i in range(40)
            )
        )
    finally:
        await other.close()
    assert [e.sequence for e in await store.events("t-1")] == list(range(1, 41))


async def test_one_of_two_racing_status_changes_wins(store, redis_url, prefix):
    await store.write(LogWrite(transaction=tx()))
    other = RedisSagaLogStore(redis_url, prefix=prefix)

    async def change(log: RedisSagaLogStore, status: str) -> str:
        try:
            await log.write(LogWrite(status=StatusChange("t-1", status, expected_version=1)))
        except ConcurrencyError:
            return "lost"
        return status

    try:
        outcomes = await asyncio.gather(change(store, "completed"), change(other, "failed"))
    finally:
        await other.close()
    assert sorted(outcomes).count("lost") == 1
    stored = await store.get_transaction("t-1")
    assert stored is not None
    assert stored.version == 2
    assert stored.status in outcomes


async def test_one_of_two_racing_claims_wins(store, redis_url, prefix):
    other = RedisSagaLogStore(redis_url, prefix=prefix)
    claim = Activity("t-1", "a-1", "inventory", "reserve", "running")

    async def take(log: RedisSagaLogStore) -> bool:
        try:
            await log.write(LogWrite(claims=[claim]))
        except ConcurrencyError:
            return False
        return True

    try:
        won = await asyncio.gather(*(take(store if i % 2 else other) for i in range(6)))
    finally:
        await other.close()
    assert won.count(True) == 1


async def test_unify_copies_classic_redis_sagas_into_the_log(store, redis_url, prefix):
    """``sagaz migrate unify --source redis://...`` now has a log to write to."""
    from sagaz.core.storage.backends.redis.saga import RedisSagaStorage
    from sagaz.core.storage.saga_log.migrate import check, open_old_tables, unify
    from sagaz.core.types import SagaStatus

    classic = RedisSagaStorage(redis_url, key_prefix=f"{prefix}:saga:")
    try:
        await classic.save_saga_state(
            "s-1",
            "checkout",
            SagaStatus.COMPLETED,
            [{"name": "reserve", "status": "completed"}],
            {"order_id": "o-1"},
        )
        old_tables = open_old_tables(redis_url)
        report = await unify(classic, store, old_tables)
        assert report.counts
        assert await check(classic, store, old_tables) == {}
    finally:
        await classic.close()
    with system_scope():
        copied = await store.get_transaction("s-1")
    assert copied is not None
    assert (copied.flow, copied.status) == ("checkout", "completed")
