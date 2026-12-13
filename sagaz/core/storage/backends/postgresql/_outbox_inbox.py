"""
Consumer inbox (idempotent consumption) for ``PostgreSQLOutboxStorage``.

Inbox rows belong to the tenant of the scope that consumed the event
(ADR-020): consumers should run inside ``tenant_scope(<tenant_id header>)``.
An event is claimed once per ``(tenant, consumer, event id)``.

The claim is an ``INSERT ... ON CONFLICT DO NOTHING``, so a duplicate does not
abort the caller's transaction. Inside :meth:`inbox_transaction`, the claim stays
uncommitted until the handler is done (#686): a failed handler rolls it back, and
a concurrent delivery of the same event waits for the outcome on the key's lock.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.backends.postgresql._outbox_base import PostgreSQLOutboxMixinBase
from sagaz.core.storage.backends.postgresql._outbox_tenancy import (
    scoped_connection,
    tenant_param,
    tenant_predicate,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    import asyncpg as asyncpg_types


class PostgreSQLOutboxInboxMixin(PostgreSQLOutboxMixinBase):
    """``consumer_inbox`` deduplication, timing and cleanup."""

    @asynccontextmanager
    async def inbox_transaction(self) -> AsyncIterator["asyncpg_types.Connection"]:
        """A connection in a transaction, for an inbox claim and the handler's writes.

        Commits when the block ends, rolls back when it raises.
        """
        async with scoped_connection(self._pool) as conn, conn.transaction():
            yield conn

    async def check_and_insert_inbox(
        self,
        event_id: str,
        consumer_name: str,
        source_topic: str,
        event_type: str,
        payload: dict,
        connection: "asyncpg_types.Connection | None" = None,
    ) -> bool:
        """
        Check if event was already processed and insert if not.

        Args:
            event_id: Event identifier
            consumer_name: Consumer service name
            source_topic: Source topic/queue
            event_type: Event type
            payload: Event payload
            connection: Optional connection for transactions

        Returns:
            True if duplicate (already processed), False if new
        """

        async def _execute(conn: "asyncpg_types.Connection") -> bool:
            status = await conn.execute(
                """
                INSERT INTO consumer_inbox (
                    event_id, consumer_name, source_topic,
                    event_type, payload, consumed_at, tenant_id
                )
                VALUES ($1, $2, $3, $4, $5, NOW(), $6)
                ON CONFLICT DO NOTHING
                """,
                event_id,
                consumer_name,
                source_topic,
                event_type,
                json.dumps(payload),
                write_tenant(),
            )
            return str(status).endswith(" 0")  # "INSERT 0 0": the key exists, a duplicate

        if connection:
            async with scoped_connection(self._pool, connection) as conn:
                return await _execute(conn)
        async with scoped_connection(self._pool) as conn, conn.transaction():
            return await _execute(conn)

    async def update_inbox_duration(
        self,
        event_id: str,
        duration_ms: int,
        consumer_name: str | None = None,
        connection: "asyncpg_types.Connection | None" = None,
    ) -> None:
        """Update processing duration for an event (of one consumer, when given)."""
        consumer = "" if consumer_name is None else " AND consumer_name = $4"
        params: list[Any] = [duration_ms, event_id, tenant_param()]
        if consumer_name is not None:
            params.append(consumer_name)
        async with scoped_connection(self._pool, connection) as conn:
            await conn.execute(
                f"""
                UPDATE consumer_inbox
                SET processing_duration_ms = $1
                WHERE event_id = $2 AND {tenant_predicate(3)}{consumer}
                """,  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                *params,
            )

    async def cleanup_inbox(self, consumer_name: str, older_than_days: int) -> int:
        """
        Delete old inbox entries.

        Returns:
            Number of entries deleted
        """
        async with scoped_connection(self._pool) as conn:
            result = await conn.execute(
                f"""
                DELETE FROM consumer_inbox
                WHERE consumer_name = $1
                AND consumed_at < NOW() - make_interval(days => $2)
                AND {tenant_predicate(3)}
                """,  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                consumer_name,
                older_than_days,
                tenant_param(),
            )
            # Parse "DELETE N" to get count
            return int(result.split()[-1]) if result.startswith("DELETE") else 0
