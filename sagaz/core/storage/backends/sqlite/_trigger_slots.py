"""The trigger limits' slots and rates on SQLite (#972, #976).

Each operation is one ``BEGIN IMMEDIATE`` transaction, which SQLite serializes across
the processes that share the file. It runs on a connection of its own: the storage's
connection is shared by the other coroutines, whose commits would end the transaction
part way. Times are the wall clock, which processes on one machine share.
"""

from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING, Any

from sagaz.core.storage.interfaces._trigger_slots import TriggerSlots

if TYPE_CHECKING:
    import aiosqlite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sagaz_trigger_slots (
    key TEXT NOT NULL,
    holder TEXT NOT NULL,
    expires_at REAL NOT NULL,
    PRIMARY KEY (key, holder)
);
CREATE TABLE IF NOT EXISTS sagaz_trigger_rates (
    key TEXT PRIMARY KEY,
    next_at REAL NOT NULL
);
"""


class SQLiteTriggerSlots(TriggerSlots):
    db_path: str

    async def _slots_connection(self) -> aiosqlite.Connection:
        state: dict[str, Any] = self.__dict__.setdefault("_slots_state", {"lock": asyncio.Lock()})
        if "conn" not in state:
            import aiosqlite

            conn = await aiosqlite.connect(self.db_path, isolation_level=None)
            await conn.executescript(_SCHEMA)
            state["conn"] = conn
        connection: aiosqlite.Connection = state["conn"]
        return connection

    def _slots_lock(self) -> asyncio.Lock:
        state: dict[str, Any] = self.__dict__.setdefault("_slots_state", {"lock": asyncio.Lock()})
        lock: asyncio.Lock = state["lock"]
        return lock

    async def _close_slots(self) -> None:
        state = self.__dict__.get("_slots_state") or {}
        conn = state.pop("conn", None)
        if conn is not None:
            await conn.close()

    async def acquire_slot(self, key: str, limit: int, holder: str, lease_seconds: float) -> bool:
        async with self._slots_lock():
            conn = await self._slots_connection()
            now = time.time()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                await conn.execute(
                    "DELETE FROM sagaz_trigger_slots WHERE key = ? AND expires_at <= ?", (key, now)
                )
                cursor = await conn.execute(
                    "SELECT holder FROM sagaz_trigger_slots WHERE key = ?", (key,)
                )
                held = {row[0] for row in await cursor.fetchall()}
                taken = holder in held or len(held) < limit
                if taken:
                    await conn.execute(
                        "INSERT OR REPLACE INTO sagaz_trigger_slots VALUES (?, ?, ?)",
                        (key, holder, now + lease_seconds),
                    )
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
            return taken

    async def renew_slot(self, key: str, holder: str, lease_seconds: float) -> None:
        async with self._slots_lock():
            conn = await self._slots_connection()
            await conn.execute(
                "UPDATE sagaz_trigger_slots SET expires_at = ? WHERE key = ? AND holder = ?",
                (time.time() + lease_seconds, key, holder),
            )

    async def release_slot(self, key: str, holder: str) -> None:
        async with self._slots_lock():
            conn = await self._slots_connection()
            await conn.execute(
                "DELETE FROM sagaz_trigger_slots WHERE key = ? AND holder = ?", (key, holder)
            )

    async def reserve_rate(self, key: str, interval: float, max_wait: float) -> float | None:
        async with self._slots_lock():
            conn = await self._slots_connection()
            now = time.time()
            await conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = await conn.execute(
                    "SELECT next_at FROM sagaz_trigger_rates WHERE key = ?", (key,)
                )
                row = await cursor.fetchone()
                start = max(row[0], now) if row else now
                wait: float | None = None
                if start - now <= max_wait:
                    wait = start - now
                    await conn.execute(
                        "INSERT OR REPLACE INTO sagaz_trigger_rates VALUES (?, ?)",
                        (key, start + interval),
                    )
                await conn.execute("COMMIT")
            except BaseException:
                await conn.execute("ROLLBACK")
                raise
            return wait
