"""A storage first used by several tasks at once opens one connection.

Each concurrent first caller used to open its own: all but one were never closed,
and their simultaneous schema setups locked an SQLite file ("database is locked").
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiosqlite
import pytest

from sagaz.core.storage.backends.postgresql import outbox as pg_outbox
from sagaz.core.storage.backends.sqlite import _lazy_connection
from sagaz.core.storage.backends.sqlite.outbox import SQLiteOutboxStorage
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage

CALLERS = 4


@pytest.fixture
def opened(monkeypatch):
    connections: list[aiosqlite.Connection] = []
    connect = aiosqlite.connect

    def counting(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection

    monkeypatch.setattr(_lazy_connection.aiosqlite, "connect", counting)
    return connections


@pytest.mark.parametrize("storage_class", [SQLiteSagaStorage, SQLiteOutboxStorage])
async def test_sqlite_opens_one_connection(storage_class, opened, tmp_path):
    storage = storage_class(str(tmp_path / "first-use.db"))
    try:
        got = await asyncio.gather(*(storage._get_connection() for _ in range(CALLERS)))
        assert len(opened) == 1
        assert all(conn is opened[0] for conn in got)
    finally:
        await storage.close()


async def test_concurrent_first_saves_all_land(tmp_path):
    storage = SQLiteSagaStorage(str(tmp_path / "first-use.db"))
    try:
        await asyncio.gather(
            *(storage.save_saga_state(f"s-{n}", "Order", "executing", [], {}) for n in range(8))
        )
        assert len(await storage.list_sagas()) == 8
    finally:
        await storage.close()


def fake_pool():
    pool = MagicMock()
    pool.close = AsyncMock()
    acquired = MagicMock()
    acquired.__aenter__ = AsyncMock(return_value=MagicMock())
    acquired.__aexit__ = AsyncMock(return_value=None)
    pool.acquire.return_value = acquired
    return pool


async def test_postgresql_outbox_creates_one_pool(monkeypatch):
    created: list[MagicMock] = []

    async def create_pool(*args, **kwargs):
        await asyncio.sleep(0)  # let the other callers in
        created.append(fake_pool())
        return created[-1]

    monkeypatch.setattr(pg_outbox.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(pg_outbox, "apply_schema", AsyncMock())
    storage = pg_outbox.PostgreSQLOutboxStorage("postgresql://localhost/test")
    await asyncio.gather(*(storage.initialize() for _ in range(CALLERS)))
    assert len(created) == 1
    assert storage._pool is created[0]


async def test_postgresql_outbox_closes_the_pool_when_the_schema_fails(monkeypatch):
    pool = fake_pool()
    monkeypatch.setattr(pg_outbox.asyncpg, "create_pool", AsyncMock(return_value=pool))
    monkeypatch.setattr(pg_outbox, "apply_schema", AsyncMock(side_effect=OSError("down")))
    storage = pg_outbox.PostgreSQLOutboxStorage("postgresql://localhost/test")
    with pytest.raises(OSError, match="down"):
        await storage.initialize()
    pool.close.assert_awaited_once()
    assert storage._pool is None
