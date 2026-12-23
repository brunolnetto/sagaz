"""Open an SQLite storage's connection once, even when it is first used concurrently."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

# mypy reads the import alone: no ignore is needed with or without the dependency.
if TYPE_CHECKING:
    import aiosqlite
else:
    try:
        import aiosqlite
    except ImportError:  # pragma: no cover - optional package
        aiosqlite = None


class LazyConnectionMixin:
    """Opens the connection and creates the schema on first use, once.

    Callers that arrive while it is being opened wait for it. Each one used to
    open its own connection: all but the last were never closed, and their
    concurrent schema setups locked the database ("database is locked").
    """

    db_path: str
    _conn: aiosqlite.Connection | None
    _initialized: bool
    _init_lock: asyncio.Lock

    if TYPE_CHECKING:

        async def _init_schema(self) -> None: ...

    async def _get_connection(self) -> aiosqlite.Connection:
        """Get the connection, opening it and creating the schema on first use."""
        conn = self._conn
        if conn is None or not self._initialized:
            async with self._init_lock:
                conn = self._conn
                if conn is None:
                    conn = await aiosqlite.connect(self.db_path)
                    conn.row_factory = aiosqlite.Row
                    self._conn = conn
                if not self._initialized:
                    await self._init_schema()
                    self._initialized = True
        return conn
