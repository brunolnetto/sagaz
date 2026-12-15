"""Deadlines on the SQLite saga log (#449, #749).

A ``saga_deadline`` row is a transaction its owner wants finished by ``due_at``. A claim
(``claimed_until``) holds it for one replica while that replica publishes the
compensation. ``event_due_at`` is set for an event-time deadline (#749); ``NULL``, as on
every row written before, is a processing-time deadline. ``suspended_at`` is set while a
stop for forward recovery holds the deadline (#665): it is not claimed then.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Collection
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.saga_log import _codec as codec
from sagaz.core.storage.saga_log._model import Deadline, LogWrite
from sagaz.core.storage.saga_log._suspension import resumed_deadline

if TYPE_CHECKING:
    from aiosqlite import Connection

_KEY = "tenant_id = ? AND transaction_id = ? AND owner = ?"
_ROW_KEY = ("tenant_id", "transaction_id", "owner")
# Claimable: not suspended (#665), and not claimed at the time bound last.
_FREE = "suspended_at IS NULL AND (claimed_until IS NULL OR claimed_until <= ?)"


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


async def migrate_deadlines(conn: Connection) -> None:
    """Add ``event_due_at`` (#749) and ``suspended_at`` (#665) to an older ``saga_deadline``."""
    cursor = await conn.execute("PRAGMA table_info(saga_deadline)")
    columns = {row[1] for row in await cursor.fetchall()}
    for column in ("event_due_at", "suspended_at"):
        if column not in columns:
            await conn.execute(f"ALTER TABLE saga_deadline ADD COLUMN {column} TEXT")


async def write_deadlines(conn: Connection, tenant: str, batch: LogWrite) -> None:
    """Set and clear the deadlines of *batch* (in the write's transaction)."""
    if batch.deadline is not None:
        d = batch.deadline
        await conn.execute(
            "INSERT OR REPLACE INTO saga_deadline"
            " (tenant_id, transaction_id, owner, due_at, claimed_until, event_due_at)"
            " VALUES (?, ?, ?, ?, NULL, ?)",
            (tenant, d.transaction_id, d.owner, _iso(d.due_at), _iso(d.event_due_at)),
        )
    for transaction_id, owner in batch.clear_deadlines:
        await conn.execute(
            f"DELETE FROM saga_deadline WHERE {_KEY}",  # nosec B608 - a constant fragment
            (tenant, transaction_id, owner),
        )


class SQLiteDeadlineMixin:
    # Provided by the store.
    _lock: asyncio.Lock
    _connection: Callable[[], Awaitable[Any]]

    async def claim_due_deadlines(
        self, owners: Collection[str], now: datetime, lease: timedelta, limit: int = 100
    ) -> list[Deadline]:
        names = list(owners)
        if not names:
            return []
        conn = await self._connection()
        marks = ", ".join("?" for _ in names)
        async with self._lock:
            cursor = await conn.execute(
                "SELECT * FROM saga_deadline"  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                f" WHERE owner IN ({marks}) AND due_at <= ?"
                f" AND {_FREE} ORDER BY due_at LIMIT ?",
                (*names, _iso(now), _iso(now), limit),
            )
            due = [codec.to_deadline(r) for r in await cursor.fetchall()]
            await conn.executemany(
                f"UPDATE saga_deadline SET claimed_until = ? WHERE {_KEY}",  # nosec B608 - constant SQL
                [(_iso(now + lease), d.tenant_id, d.transaction_id, d.owner) for d in due],
            )
            await conn.commit()
        return due

    async def deadline(self, owner: str, transaction_id: str) -> Deadline | None:
        conn = await self._connection()
        cursor = await conn.execute(
            f"SELECT * FROM saga_deadline WHERE {_KEY}",  # nosec B608 - a constant fragment
            (write_tenant(), transaction_id, owner),
        )
        row = await cursor.fetchone()
        return None if row is None else codec.to_deadline(row)

    async def claim_deadline(
        self, owner: str, transaction_id: str, now: datetime, lease: timedelta
    ) -> bool:
        conn = await self._connection()
        async with self._lock:
            cursor = await conn.execute(
                f"UPDATE saga_deadline SET claimed_until = ? WHERE {_KEY} AND {_FREE}",  # nosec B608 - constant SQL
                (_iso(now + lease), write_tenant(), transaction_id, owner, _iso(now)),
            )
            await conn.commit()
        return bool(cursor.rowcount == 1)

    async def suspend_deadline(self, owner: str, transaction_id: str, at: datetime) -> bool:
        conn = await self._connection()
        async with self._lock:
            cursor = await conn.execute(
                f"UPDATE saga_deadline SET suspended_at = ? WHERE {_KEY}"  # nosec B608 - constant SQL
                " AND suspended_at IS NULL",
                (_iso(at), write_tenant(), transaction_id, owner),
            )
            await conn.commit()
        return bool(cursor.rowcount == 1)

    async def resume_deadline(
        self, owner: str, transaction_id: str, at: datetime
    ) -> Deadline | None:
        conn = await self._connection()
        async with self._lock:  # one writer: the read and the update are one step
            cursor = await conn.execute(
                f"SELECT * FROM saga_deadline WHERE {_KEY}",  # nosec B608 - a constant fragment
                (write_tenant(), transaction_id, owner),
            )
            row = await cursor.fetchone()
            found = None if row is None else codec.to_deadline(row)
            if found is None or found.suspended_at is None:
                return None
            resumed = resumed_deadline(found, at)
            await conn.execute(
                "UPDATE saga_deadline SET due_at = ?, event_due_at = ?, suspended_at = NULL"
                f" WHERE {_KEY}",  # nosec B608 - a constant fragment
                (_iso(resumed.due_at), _iso(resumed.event_due_at), *(row[k] for k in _ROW_KEY)),
            )
            await conn.commit()
        return resumed
