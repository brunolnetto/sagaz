"""A failure inside a SQLite slot transaction rolls it back: the next call is not stuck."""

from __future__ import annotations

import pytest

from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage


class _FailOnce:
    """The slots connection, failing the first statement that reads *table*."""

    def __init__(self, conn, table: str) -> None:
        self.conn, self.table, self.failed = conn, table, False

    async def execute(self, sql: str, *args):
        if not self.failed and sql.startswith("SELECT") and self.table in sql:
            self.failed = True
            msg = "disk I/O error"
            raise OSError(msg)
        return await self.conn.execute(sql, *args)


@pytest.mark.parametrize(
    ("table", "call"),
    [
        ("sagaz_trigger_slots", lambda s: s.acquire_slot("k", 1, "h", 30)),
        ("sagaz_trigger_rates", lambda s: s.reserve_rate("k", 1.0, 5.0)),
    ],
)
async def test_a_failed_transaction_is_rolled_back(tmp_path, monkeypatch, table, call):
    storage = SQLiteSagaStorage(str(tmp_path / "sagas.db"))
    async with storage:
        conn = await storage._slots_connection()
        failing = _FailOnce(conn, table)

        async def connection():
            return failing

        monkeypatch.setattr(storage, "_slots_connection", connection)
        with pytest.raises(OSError, match="disk I/O"):
            await call(storage)
        assert await call(storage) is not None  # a new transaction can begin
