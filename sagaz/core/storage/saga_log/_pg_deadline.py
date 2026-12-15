"""Deadlines on the PostgreSQL saga log (#449, #749).

A ``saga_deadline`` row is a transaction its owner wants finished by ``due_at``. A claim
(``claimed_until``) holds it for one replica while that replica publishes the
compensation. ``event_due_at`` is set for an event-time deadline (#749); ``NULL``, as on
every row written before, is a processing-time deadline. ``suspended_at`` is set while a
stop for forward recovery holds the deadline (#665): it is not claimed then.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.backends.postgresql._tenancy import acquire_scoped
from sagaz.core.storage.saga_log import _codec as codec
from sagaz.core.storage.saga_log._model import Deadline, LogWrite

if TYPE_CHECKING:
    from asyncpg import Connection

_KEY = "tenant_id = $1 AND transaction_id = $2 AND owner = $3"
_COLUMNS = "tenant_id, transaction_id, owner, due_at, claimed_until, event_due_at, suspended_at"
# Claimable: not suspended (#665), and not claimed at $now.
_FREE = "suspended_at IS NULL AND (claimed_until IS NULL OR claimed_until <= {now})"

# The due times move later by how long it was suspended, never earlier (#665).
_RESUME = (
    "UPDATE saga_deadline SET due_at = due_at + GREATEST($4 - suspended_at, interval '0'),"
    " event_due_at = event_due_at + GREATEST($4 - suspended_at, interval '0'),"
    f" suspended_at = NULL WHERE {_KEY} AND suspended_at IS NOT NULL"  # nosec B608 - constant SQL
    f" RETURNING {_COLUMNS}"
)


async def write_deadlines(conn: Connection, tenant: str, batch: LogWrite) -> None:
    """Set and clear the deadlines of *batch* (in the write's transaction)."""
    if batch.deadline is not None:
        d = batch.deadline
        await conn.execute(
            "INSERT INTO saga_deadline (tenant_id, transaction_id, owner, due_at, event_due_at)"
            " VALUES ($1, $2, $3, $4, $5) ON CONFLICT (tenant_id, transaction_id, owner)"
            " DO UPDATE SET due_at = EXCLUDED.due_at, event_due_at = EXCLUDED.event_due_at,"
            " claimed_until = NULL, suspended_at = NULL",
            tenant,
            d.transaction_id,
            d.owner,
            d.due_at,
            d.event_due_at,
        )
    for transaction_id, owner in batch.clear_deadlines:
        await conn.execute(
            f"DELETE FROM saga_deadline WHERE {_KEY}",  # nosec B608 - a constant fragment
            tenant,
            transaction_id,
            owner,
        )


class PostgreSQLDeadlineMixin:
    _get_pool: Callable[[], Awaitable[Any]]  # provided by the store

    async def claim_due_deadlines(
        self, owners: Collection[str], now: datetime, lease: timedelta, limit: int = 100
    ) -> list[Deadline]:
        """Claim due deadlines in every tenant (call in ``system_scope()`` under RLS)."""
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            rows = await conn.fetch(
                "UPDATE saga_deadline d SET claimed_until = $3"
                " FROM (SELECT tenant_id, transaction_id, owner FROM saga_deadline"
                "  WHERE owner = ANY($1::text[]) AND due_at <= $2"
                f"  AND {_FREE.format(now='$2')}"  # nosec B608 - constant SQL
                "  ORDER BY due_at LIMIT $4 FOR UPDATE SKIP LOCKED) due"
                " WHERE d.tenant_id = due.tenant_id AND d.transaction_id = due.transaction_id"
                " AND d.owner = due.owner"
                " RETURNING d.tenant_id, d.transaction_id, d.owner, d.due_at,"
                " NULL AS claimed_until, d.event_due_at, d.suspended_at",
                list(owners),
                now,
                now + lease,
                limit,
            )
        return sorted((codec.to_deadline(r) for r in rows), key=lambda d: d.due_at)

    async def deadline(self, owner: str, transaction_id: str) -> Deadline | None:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            row = await conn.fetchrow(
                f"SELECT {_COLUMNS} FROM saga_deadline WHERE {_KEY}",  # nosec B608 - constant SQL
                write_tenant(),
                transaction_id,
                owner,
            )
        return None if row is None else codec.to_deadline(row)

    async def claim_deadline(
        self, owner: str, transaction_id: str, now: datetime, lease: timedelta
    ) -> bool:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            claimed = await conn.fetchval(
                f"UPDATE saga_deadline SET claimed_until = $5 WHERE {_KEY}"  # nosec B608 - constant SQL
                f" AND {_FREE.format(now='$4')} RETURNING 1",
                write_tenant(),
                transaction_id,
                owner,
                now,
                now + lease,
            )
        return claimed is not None

    async def suspend_deadline(self, owner: str, transaction_id: str, at: datetime) -> bool:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            suspended = await conn.fetchval(
                f"UPDATE saga_deadline SET suspended_at = $4 WHERE {_KEY}"  # nosec B608 - constant SQL
                " AND suspended_at IS NULL RETURNING 1",
                write_tenant(),
                transaction_id,
                owner,
                at,
            )
        return suspended is not None

    async def resume_deadline(
        self, owner: str, transaction_id: str, at: datetime
    ) -> Deadline | None:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            row = await conn.fetchrow(_RESUME, write_tenant(), transaction_id, owner, at)
        return None if row is None else codec.to_deadline(row)
