"""Statistics, cleanup and health checks for :class:`SQLiteSagaStorage`."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sagaz.core.storage._reserved import RESERVED_SAGA_LIKE
from sagaz.core.storage._saga_attention import WAITING_STATUSES_SQL, SagaAttentionRow
from sagaz.core.storage._saga_idle import ACTIVE_STATUSES_SQL, SagaIdleRow
from sagaz.core.storage.backends.sqlite._saga_schema import tenant_filter
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    import aiosqlite

# One aggregate over the active sagas, served by idx_sagas_active (a partial index on
# them). ``updated_at`` is an ISO-8601 UTC string, so it compares as text.
_IDLE_SUMMARY = f"""
    SELECT saga_name, status, MIN(updated_at) AS oldest,
           SUM(CASE WHEN updated_at < ? THEN 1 ELSE 0 END) AS stalled
    FROM sagas
    WHERE status IN {ACTIVE_STATUSES_SQL} AND saga_name NOT LIKE ? ESCAPE '\\'{{clause}}
    GROUP BY saga_name, status
    ORDER BY saga_name, status
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters

# The sagas waiting for a person per name and status, served by idx_sagas_waiting.
_ATTENTION_SUMMARY = f"""
    SELECT saga_name, status, COUNT(*) AS sagas
    FROM sagas
    WHERE status IN {WAITING_STATUSES_SQL} AND saga_name NOT LIKE ? ESCAPE '\\'{{clause}}
    GROUP BY saga_name, status
    ORDER BY saga_name, status
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters


class _SQLiteSagaMaintenanceMixin:
    """Status counters, retention cleanup and health probing."""

    db_path: str

    if TYPE_CHECKING:

        async def _get_connection(self) -> aiosqlite.Connection: ...

    async def get_saga_statistics(self) -> dict[str, Any]:
        """Get statistics about stored sagas."""
        conn = await self._get_connection()

        clause, params = tenant_filter()
        cursor = await conn.execute(
            f"""
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as completed,
                SUM(CASE WHEN status = 'rolled_back' THEN 1 ELSE 0 END) as rolled_back,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed,
                SUM(CASE WHEN status = 'executing' THEN 1 ELSE 0 END) as executing
            FROM sagas WHERE 1=1{clause}
        """,  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
            params,
        )
        row = await cursor.fetchone()
        if not row:
            return {
                "total": 0,
                "by_status": {"completed": 0, "rolled_back": 0, "failed": 0, "executing": 0},
            }

        return {
            "total": row["total"] or 0,
            "by_status": {
                "completed": row["completed"] or 0,
                "rolled_back": row["rolled_back"] or 0,
                "failed": row["failed"] or 0,
                "executing": row["executing"] or 0,
            },
        }

    async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
        """Idle time of the active sagas per name and status, in one query (#734)."""
        conn = await self._get_connection()
        now = datetime.now(UTC)
        cutoff = (now - timedelta(seconds=stall_after)).isoformat()
        clause, params = tenant_filter()
        cursor = await conn.execute(
            _IDLE_SUMMARY.format(clause=clause), (cutoff, RESERVED_SAGA_LIKE, *params)
        )
        return [
            SagaIdleRow(
                row["saga_name"],
                row["status"],
                max(0.0, (now - datetime.fromisoformat(row["oldest"])).total_seconds()),
                int(row["stalled"]),
            )
            for row in await cursor.fetchall()
        ]

    async def saga_attention_summary(self) -> list[SagaAttentionRow]:
        """Sagas waiting for a person per name and status, in one query (#674)."""
        conn = await self._get_connection()
        clause, params = tenant_filter()
        cursor = await conn.execute(
            _ATTENTION_SUMMARY.format(clause=clause), (RESERVED_SAGA_LIKE, *params)
        )
        return [
            SagaAttentionRow(row["saga_name"], row["status"], int(row["sagas"]))
            for row in await cursor.fetchall()
        ]

    async def cleanup_completed_sagas(
        self,
        older_than: datetime,
        statuses: list[SagaStatus] | None = None,
    ) -> int:
        """Clean up old completed sagas."""
        conn = await self._get_connection()

        if statuses is None:
            statuses = [SagaStatus.COMPLETED, SagaStatus.ROLLED_BACK]

        status_values = [s.value for s in statuses]
        placeholders = ",".join("?" * len(status_values))
        clause, params = tenant_filter()

        cursor = await conn.execute(
            f"""
            DELETE FROM sagas
            WHERE status IN ({placeholders})
            AND updated_at < ?
            AND saga_name NOT LIKE ? ESCAPE '\\'{clause}
            """,  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
            (*status_values, older_than.isoformat(), RESERVED_SAGA_LIKE, *params),
        )
        await conn.commit()

        return cursor.rowcount

    async def health_check(self) -> dict[str, Any]:
        """Check storage health."""
        try:
            conn = await self._get_connection()
            cursor = await conn.execute("SELECT 1")
            await cursor.fetchone()

            return {
                "status": "healthy",
                "backend": "sqlite",
                "db_path": self.db_path,
            }
        except Exception as e:
            return {
                "status": "unhealthy",
                "error": str(e),
                "backend": "sqlite",
            }

    async def count(self) -> int:
        """Count total sagas."""
        conn = await self._get_connection()
        clause, params = tenant_filter()
        cursor = await conn.execute(f"SELECT COUNT(*) FROM sagas WHERE 1=1{clause}", params)  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
        row = await cursor.fetchone()
        return row[0] if row else 0
