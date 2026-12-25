"""The old storage layout's tables, read a batch at a time, for ``unify`` (ADR-041, #698).

No table is read whole into memory. PostgreSQL streams each table through a cursor in a
read-only, repeatable-read transaction, which does not block the writes ``unify`` makes
to the same database. SQLite reads one page per query and keeps no statement open
between pages, so writes to the same file are not locked out. ``saga_events`` comes in
stream order (tenant, saga, sequence), since a saga's events are copied together.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import aiosqlite

#: Tables of the layout before the unified saga log, in the order ``unify`` copies them.
OLD_TABLES = (
    "saga_events",
    "saga_event_snapshots",
    "choreography_actions",
    "choreography_transactions",
    "choreography_deliveries",
    "choreography_deadlines",
    "choreography_stops",
    "choreography_settled",
    "consumer_inbox",
    "saga_snapshots",
)
#: The order ``saga_events`` is read in: each saga's stream, in sequence.
STREAM_KEY = ("tenant_id", "saga_id", "sequence")
#: Rows per batch, unless the caller says otherwise.
DEFAULT_BATCH_SIZE = 1000

Row = dict[str, Any]


class OldTables:
    """The old-layout tables of one database, each read as batches of rows."""

    def __init__(self, batch_size: int = DEFAULT_BATCH_SIZE) -> None:
        if batch_size < 1:
            msg = f"batch_size must be at least 1, not {batch_size}"
            raise ValueError(msg)
        self.batch_size = batch_size

    async def batches(self, table: str) -> AsyncIterator[list[Row]]:
        """The rows of *table*, ``batch_size`` at a time; none if it does not exist."""
        return
        yield  # pragma: no cover - an empty async generator


class ListedOldTables(OldTables):
    """Rows already in memory (tests, small databases), batched like the others."""

    def __init__(
        self, tables: Mapping[str, list[Row]], batch_size: int = DEFAULT_BATCH_SIZE
    ) -> None:
        super().__init__(batch_size)
        self.tables = tables

    async def batches(self, table: str) -> AsyncIterator[list[Row]]:
        rows = list(self.tables.get(table, []))
        if table == "saga_events":
            rows.sort(key=lambda r: tuple(r[k] for k in STREAM_KEY))
        for start in range(0, len(rows), self.batch_size):
            yield rows[start : start + self.batch_size]


class PostgreSQLOldTables(OldTables):
    def __init__(self, url: str, batch_size: int = DEFAULT_BATCH_SIZE) -> None:
        super().__init__(batch_size)
        self.url = url

    async def batches(self, table: str) -> AsyncIterator[list[Row]]:
        import asyncpg

        conn = await asyncpg.connect(self.url)
        try:
            await conn.execute("SELECT set_config('app.tenant_id', '*', false)")  # all tenants
            if await conn.fetchval("SELECT to_regclass($1)", table) is None:
                return
            order = f" ORDER BY {', '.join(STREAM_KEY)}" if table == "saga_events" else ""
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                cursor = await conn.cursor(f"SELECT * FROM {table}{order}")  # nosec B608 - fixed names
                while rows := await cursor.fetch(self.batch_size):
                    yield [dict(r) for r in rows]
        finally:
            await conn.close()


class SQLiteOldTables(OldTables):
    def __init__(self, path: str, batch_size: int = DEFAULT_BATCH_SIZE) -> None:
        super().__init__(batch_size)
        self.path = path

    async def batches(self, table: str) -> AsyncIterator[list[Row]]:
        import aiosqlite

        key = STREAM_KEY if table == "saga_events" else ("rowid",)
        async with aiosqlite.connect(self.path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            )
            if await cursor.fetchone() is None:
                return
            after: tuple[Any, ...] | None = None
            while rows := await self._page(conn, table, key, after):
                after = tuple(rows[-1]["sagaz_rowid" if k == "rowid" else k] for k in key)
                yield [{k: v for k, v in r.items() if k != "sagaz_rowid"} for r in rows]
                if len(rows) < self.batch_size:
                    return

    async def _page(
        self,
        conn: aiosqlite.Connection,
        table: str,
        key: tuple[str, ...],
        after: tuple[Any, ...] | None,
    ) -> list[Row]:
        """The rows after *after* in *key* order; no statement stays open afterwards."""
        columns = ", ".join(key)
        where = "" if after is None else f" WHERE ({columns}) > ({', '.join('?' * len(key))})"
        cursor = await conn.execute(
            f"SELECT rowid AS sagaz_rowid, * FROM {table}{where} "  # nosec B608 - fixed names
            f"ORDER BY {columns} LIMIT ?",
            (*(after or ()), self.batch_size),
        )
        rows = [dict(r) for r in await cursor.fetchall()]
        await cursor.close()
        return rows


async def streams(source: OldTables) -> AsyncIterator[list[Row]]:
    """The ``saga_events`` rows of *source*, one saga's stream at a time, across batches."""
    stream: list[Row] = []
    async for batch in source.batches("saga_events"):
        for row in batch:
            if stream and (row["tenant_id"], row["saga_id"]) != (
                stream[0]["tenant_id"],
                stream[0]["saga_id"],
            ):
                yield stream
                stream = []
            stream.append(row)
    if stream:
        yield stream


def open_old_tables(url: str, batch_size: int = DEFAULT_BATCH_SIZE) -> OldTables:
    """The old-layout tables at *url*; ``memory://`` and ``redis://`` keep none."""
    if url.startswith(("postgresql://", "postgres://")):
        return PostgreSQLOldTables(url, batch_size)
    if url.startswith("sqlite://"):
        return SQLiteOldTables(url[len("sqlite://") :], batch_size)
    return OldTables(batch_size)


async def read_old_tables(url: str) -> dict[str, list[Row]]:
    """Every row of the old-layout tables at *url* (all tenants), in memory.

    For inspection and small databases; ``unify`` reads :func:`open_old_tables` in batches.
    """
    source = open_old_tables(url)
    tables: dict[str, list[Row]] = {}
    for table in OLD_TABLES:
        async for batch in source.batches(table):
            tables.setdefault(table, []).extend(batch)
    return tables
