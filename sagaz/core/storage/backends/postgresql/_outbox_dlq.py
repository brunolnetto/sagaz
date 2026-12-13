"""
Dead-letter queue operations for ``PostgreSQLOutboxStorage``, and the backlog
the worker's metrics poll reads.
"""

from datetime import UTC, datetime, timedelta

from sagaz.core.outbox.types import OutboxEvent, OutboxStatus, ReplayLoopError
from sagaz.core.storage.backends.postgresql._outbox_base import PostgreSQLOutboxMixinBase
from sagaz.core.storage.backends.postgresql._outbox_rows import (
    PostgreSQLOutboxRowMappingMixin,
)
from sagaz.core.storage.backends.postgresql._outbox_tenancy import (
    scoped_connection,
    tenant_param,
    tenant_predicate,
)
from sagaz.core.storage.interfaces.outbox import OutboxBacklog

#: One aggregate read: ``idx_outbox_pending`` gives the oldest pending event and
#: ``idx_outbox_dead_letter`` the dead letter queue's size and oldest entry (#736).
_BACKLOG_QUERY = f"""
    SELECT
        (SELECT min(created_at) FROM saga_outbox
         WHERE status = 'pending' AND {tenant_predicate(1)}) AS oldest_pending_at,
        count(*) AS dead_letter_count,
        min(COALESCE(dead_letter_at, created_at)) AS oldest_dead_letter_at
    FROM saga_outbox
    WHERE status = 'dead_letter' AND {tenant_predicate(1)}
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters


class PostgreSQLOutboxDeadLetterMixin(PostgreSQLOutboxRowMappingMixin, PostgreSQLOutboxMixinBase):
    """List, replay and purge dead-letter events."""

    async def get_dead_letter_events(
        self,
        limit: int = 100,
    ) -> list[OutboxEvent]:
        """Get events in dead letter queue."""
        query = f"""
            SELECT * FROM saga_outbox
            WHERE status = 'dead_letter' AND {tenant_predicate(2)}
            ORDER BY created_at DESC
            LIMIT $1
        """  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters

        async with scoped_connection(self._pool) as conn:
            rows = await conn.fetch(query, limit, tenant_param())
            return [self._row_to_event(row) for row in rows]

    async def get_backlog(self) -> OutboxBacklog:
        """The oldest pending event and the dead letter queue's size and age."""
        async with scoped_connection(self._pool) as conn:
            row = await conn.fetchrow(_BACKLOG_QUERY, tenant_param())
        return OutboxBacklog(
            oldest_pending_at=row["oldest_pending_at"],
            dead_letter_count=int(row["dead_letter_count"]),
            oldest_dead_letter_at=row["oldest_dead_letter_at"],
        )

    async def requeue_dead_letter_event(self, event_id: str, force: bool = False) -> OutboxEvent:
        """Move a dead-letter event back to PENDING for replay."""
        event = await self.get_by_id(event_id)
        if event is None:
            msg = f"Event {event_id} not found"
            raise KeyError(msg)

        max_replays = 3
        if not force and event.replay_count >= max_replays:
            raise ReplayLoopError(
                event_id=event_id,
                replay_count=event.replay_count,
                max_replays=max_replays,
            )

        event.replay_count += 1
        event.retry_count = 0
        event.dead_letter_at = None
        event.dead_letter_reason = None
        event.worker_id = None
        event.claimed_at = None
        return await self.update_status(event_id, OutboxStatus.PENDING, event=event)

    async def purge_dead_letter_events(self, older_than: timedelta | None = None) -> int:
        """Permanently remove dead-letter events."""
        async with scoped_connection(self._pool) as conn:
            if older_than is None:
                result = await conn.execute(
                    f"DELETE FROM saga_outbox WHERE status = 'dead_letter' AND {tenant_predicate(1)}",  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                    tenant_param(),
                )
            else:
                cutoff = datetime.now(UTC) - older_than
                result = await conn.execute(
                    f"""
                    DELETE FROM saga_outbox
                    WHERE status = 'dead_letter'
                    AND dead_letter_at IS NOT NULL
                    AND dead_letter_at < $1
                    AND {tenant_predicate(2)}
                    """,  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                    cutoff,
                    tenant_param(),
                )
            return int(result.split()[-1]) if result.startswith("DELETE") else 0
