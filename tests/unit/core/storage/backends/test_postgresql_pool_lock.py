"""The PostgreSQL saga and snapshot storages create one pool, under their lock (#772).

Without the lock, coroutines making their first call at the same time each saw
no pool, each created one, and every pool but the last leaked its connections.
A pool is also published only once its schema is in place: if applying the
schema fails, the pool is closed and the next call starts over.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sagaz.core.storage.base import SagaStorageConnectionError

SAGA = "sagaz.core.storage.backends.postgresql.saga"
SNAPSHOT = "sagaz.core.storage.backends.postgresql.snapshot"


def _fake_pool() -> MagicMock:
    pool = MagicMock()
    pool.close = AsyncMock()

    @asynccontextmanager
    async def acquire():
        yield MagicMock()

    pool.acquire = acquire
    return pool


def _slow_create_pool(created: list[MagicMock]):
    async def create_pool(*_args, **_kwargs):
        await asyncio.sleep(0.01)  # yield, so concurrent callers interleave
        pool = _fake_pool()
        created.append(pool)
        return pool

    return create_pool


def _saga_storage():
    from sagaz.core.storage.backends.postgresql.saga import PostgreSQLSagaStorage

    return PostgreSQLSagaStorage("postgresql://localhost/test")


def _snapshot_storage():
    from sagaz.core.storage.backends.postgresql.snapshot import PostgreSQLSnapshotStorage

    return PostgreSQLSnapshotStorage("postgresql://localhost/test")


STORES = [
    pytest.param(SAGA, _saga_storage, SagaStorageConnectionError, id="saga"),
    pytest.param(SNAPSHOT, _snapshot_storage, ConnectionError, id="snapshot"),
]


@pytest.mark.parametrize(("module", "make_storage", "_error"), STORES)
async def test_concurrent_first_calls_share_one_pool(module, make_storage, _error):
    created: list[MagicMock] = []
    with (
        patch(f"{module}.ASYNCPG_AVAILABLE", True),
        patch(f"{module}.asyncpg") as asyncpg,
        patch(f"{module}.apply_schema", new=AsyncMock()) as apply_schema,
    ):
        asyncpg.create_pool = _slow_create_pool(created)
        storage = make_storage()

        pools = await asyncio.gather(*(storage._get_pool() for _ in range(5)))

    assert len(created) == 1
    assert all(pool is created[0] for pool in pools)
    apply_schema.assert_awaited_once()


@pytest.mark.parametrize(("module", "make_storage", "error"), STORES)
async def test_schema_failure_closes_the_pool_and_the_next_call_retries(
    module, make_storage, error
):
    created: list[MagicMock] = []
    with (
        patch(f"{module}.ASYNCPG_AVAILABLE", True),
        patch(f"{module}.asyncpg") as asyncpg,
        patch(f"{module}.apply_schema", new=AsyncMock(side_effect=[RuntimeError("ddl"), True])),
    ):
        asyncpg.create_pool = _slow_create_pool(created)
        storage = make_storage()

        with pytest.raises(error, match="ddl"):
            await storage._get_pool()
        assert storage._pool is None
        created[0].close.assert_awaited_once()

        pool = await storage._get_pool()

    assert pool is created[1]
    assert storage._pool is created[1]


@pytest.mark.parametrize(("module", "make_storage", "error"), STORES)
async def test_a_failing_close_keeps_the_schema_error(module, make_storage, error):
    created: list[MagicMock] = []
    with (
        patch(f"{module}.ASYNCPG_AVAILABLE", True),
        patch(f"{module}.asyncpg") as asyncpg,
        patch(f"{module}.apply_schema", new=AsyncMock(side_effect=RuntimeError("ddl"))),
    ):
        asyncpg.create_pool = _slow_create_pool(created)
        storage = make_storage()
        original_create = asyncpg.create_pool

        async def create_with_broken_close(*args, **kwargs):
            pool = await original_create(*args, **kwargs)
            pool.close = AsyncMock(side_effect=OSError("socket closed"))
            return pool

        asyncpg.create_pool = create_with_broken_close

        with pytest.raises(error, match="ddl"):
            await storage._get_pool()
    assert storage._pool is None
