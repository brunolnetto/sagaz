"""
Dead-letter queue operations for ``SQLiteOutboxStorage``, and the backlog the
worker's metrics poll reads.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sagaz.core.outbox.types import OutboxEvent, OutboxStatus, ReplayLoopError
from sagaz.core.storage.backends.sqlite._outbox_base import SQLiteOutboxMixinBase
from sagaz.core.storage.backends.sqlite._outbox_rows import SQLiteOutboxRowMappingMixin
from sagaz.core.storage.backends.sqlite._outbox_tenancy import TENANT_FILTER, tenant_params
from sagaz.core.storage.interfaces.outbox import OutboxBacklog

#: Timestamps are ISO-8601 text, possibly with different offsets: ``julianday()``
#: compares them as instants. ``idx_outbox_status`` restricts each side (#736).
_BACKLOG_QUERY = f"""
    SELECT
        (SELECT MIN(julianday(created_at)) FROM outbox_events
         WHERE status = 'pending' AND {TENANT_FILTER}),
        COUNT(*),
        MIN(julianday(COALESCE(NULLIF(dead_letter_at, ''), created_at)))
    FROM outbox_events
    WHERE status = 'dead_letter' AND {TENANT_FILTER}
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters

#: The Julian day of the Unix epoch.
_UNIX_EPOCH_JULIAN_DAY = 2440587.5


def _from_julian_day(value: float | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp((value - _UNIX_EPOCH_JULIAN_DAY) * 86400.0, UTC)


class SQLiteOutboxDeadLetterMixin(SQLiteOutboxRowMappingMixin, SQLiteOutboxMixinBase):
    """List, replay and purge dead-letter events."""

    async def get_dead_letter_events(self, limit: int = 100) -> list[OutboxEvent]:
        """Get events in dead letter status."""
        conn = await self._get_connection()

        cursor = await conn.execute(
            f"""
            SELECT * FROM outbox_events
            WHERE status = 'dead_letter' AND {TENANT_FILTER}
            ORDER BY created_at DESC
            LIMIT ?
            """,  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
            (*tenant_params(), limit),
        )
        rows = await cursor.fetchall()

        return [self._row_to_event(row) for row in rows]

    async def get_backlog(self) -> OutboxBacklog:
        """The oldest pending event and the dead letter queue's size and age."""
        conn = await self._get_connection()
        cursor = await conn.execute(_BACKLOG_QUERY, (*tenant_params(), *tenant_params()))
        row = await cursor.fetchone()
        if row is None:  # pragma: no cover - an aggregate always returns a row
            return OutboxBacklog()
        return OutboxBacklog(
            oldest_pending_at=_from_julian_day(row[0]),
            dead_letter_count=int(row[1]),
            oldest_dead_letter_at=_from_julian_day(row[2]),
        )

    async def requeue_dead_letter_event(self, event_id: str, force: bool = False) -> OutboxEvent:
        """Move a DLQ event back to PENDING for replay."""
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
        event.worker_id = None
        event.claimed_at = None
        event.dead_letter_at = None
        event.dead_letter_reason = None
        updated = await self.update_status(event_id, OutboxStatus.PENDING, event=event)
        if updated is None:
            msg = f"Event {event_id} not found"
            raise KeyError(msg)
        return updated

    async def purge_dead_letter_events(
        self,
        older_than: timedelta | None = None,
    ) -> int:
        """Permanently remove DLQ events."""
        conn = await self._get_connection()

        if older_than is None:
            cursor = await conn.execute(
                f"DELETE FROM outbox_events WHERE status = 'dead_letter' AND {TENANT_FILTER}",  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                tenant_params(),
            )
        else:
            cutoff = (datetime.now(UTC) - older_than).isoformat()
            cursor = await conn.execute(
                f"""
                DELETE FROM outbox_events
                WHERE status = 'dead_letter'
                AND dead_letter_at IS NOT NULL
                AND dead_letter_at < ?
                AND {TENANT_FILTER}
                """,  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                (cutoff, *tenant_params()),
            )
        await conn.commit()
        return cursor.rowcount
