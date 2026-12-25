"""Delivery reservations of the PostgreSQL saga log (#561).

A ``saga_delivery`` row with ``claimed_until`` set is a delivery being handled,
reserved until then; ``NULL`` means consumed for good (every row written
before #561). A delivery whose handler died is claimed again once its
reservation expired.

The same table deduplicates consumers outside sagas (``ConsumerInbox``, #700):
:meth:`delivery_transaction` and :meth:`take_delivery` claim a delivery for good in
the caller's transaction, :meth:`release_delivery` drops a failed handler's
reservation and :meth:`delete_deliveries` removes old ones.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.backends.postgresql._tenancy import acquire_scoped, apply_scope

if TYPE_CHECKING:
    import asyncpg

# ON CONFLICT locks the existing row and re-checks the WHERE: of concurrent
# claims, only one takes a new or expired reservation.
_LEASE = (
    "INSERT INTO saga_delivery (tenant_id, participant, event_id, consumed_at, claimed_until)"
    " VALUES ($1, $2, $3, $4, $5)"
    " ON CONFLICT (tenant_id, participant, event_id) DO UPDATE SET"
    " consumed_at = EXCLUDED.consumed_at, claimed_until = EXCLUDED.claimed_until"
    " WHERE saga_delivery.claimed_until <= $4 RETURNING 1"
)
_FINISH = (
    "INSERT INTO saga_delivery (tenant_id, participant, event_id, consumed_at, claimed_until)"
    " VALUES ($1, $2, $3, $4, NULL)"
    " ON CONFLICT (tenant_id, participant, event_id) DO UPDATE SET"
    " consumed_at = EXCLUDED.consumed_at, claimed_until = NULL"
)

# A claim for good inside a transaction: a concurrent claim of the same key waits on
# the row lock for the outcome; an expired reservation is taken over.
_TAKE = (
    "INSERT INTO saga_delivery (tenant_id, participant, event_id, consumed_at, claimed_until)"
    " VALUES ($1, $2, $3, $4, NULL)"
    " ON CONFLICT (tenant_id, participant, event_id) DO UPDATE SET"
    " consumed_at = EXCLUDED.consumed_at, claimed_until = NULL"
    " WHERE saga_delivery.claimed_until <= $4 RETURNING 1"
)
_RELEASE = (
    "DELETE FROM saga_delivery WHERE tenant_id = $1 AND participant = $2"
    " AND event_id = $3 AND claimed_until IS NOT NULL"
)
# A NULL participant matches every participant, a NULL prefix keeps nothing.
_DELETE_OLD = (
    "DELETE FROM saga_delivery WHERE tenant_id = $1 AND ($2::text IS NULL OR participant = $2)"
    " AND consumed_at < $3 AND claimed_until IS NULL"
    " AND ($4::text IS NULL OR NOT starts_with(event_id, $4))"
)


class PostgreSQLDeliveryMixin:
    _get_pool: Callable[[], Awaitable[Any]]  # provided by the store

    async def lease_delivery(self, participant: str, event_id: str, lease: timedelta) -> bool:
        now = datetime.now(UTC)
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            claimed = await conn.fetchval(
                _LEASE, write_tenant(), participant, event_id, now, now + lease
            )
        return claimed is not None

    async def finish_delivery(self, participant: str, event_id: str) -> None:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            await conn.execute(_FINISH, write_tenant(), participant, event_id, datetime.now(UTC))

    async def release_delivery(self, participant: str, event_id: str) -> None:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            await conn.execute(_RELEASE, write_tenant(), participant, event_id)

    async def delete_deliveries(
        self, participant: str | None, before: datetime, *, keep_prefix: str | None = None
    ) -> int:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            status = await conn.execute(
                _DELETE_OLD, write_tenant(), participant, before, keep_prefix
            )
        return int(str(status).split()[-1])

    @asynccontextmanager
    async def delivery_transaction(self) -> AsyncIterator[Any]:
        """A connection of the log's pool in a transaction, scoped to the current tenant.

        Commits when the block ends, rolls back when it raises.
        """
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn, conn.transaction():
            yield conn

    async def take_delivery(
        self, connection: asyncpg.Connection, participant: str, event_id: str
    ) -> bool:
        """Claim *event_id* for good on *connection*, in its transaction: True if new.

        Uncommitted until that transaction commits; a rollback leaves no trace.
        """
        await apply_scope(connection)
        claimed = await connection.fetchval(
            _TAKE, write_tenant(), participant, event_id, datetime.now(UTC)
        )
        return claimed is not None
