"""Statistics, cleanup and health checks for :class:`PostgreSQLSagaStorage`."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sagaz.core.storage._reserved import RESERVED_SAGA_LIKE
from sagaz.core.storage._saga_attention import WAITING_STATUSES_SQL, SagaAttentionRow
from sagaz.core.storage._saga_idle import ACTIVE_STATUSES_SQL, SagaIdleRow
from sagaz.core.storage.backends.postgresql._saga_query import tenant_condition
from sagaz.core.storage.backends.postgresql._tenancy import acquire_scoped
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from asyncpg import Pool

# One aggregate over the active sagas, served by idx_sagas_active (a partial index on
# them): the statuses are literals, so the planner can always use it.
_IDLE_SUMMARY = f"""
    SELECT saga_name, status,
           GREATEST(EXTRACT(EPOCH FROM (NOW() - MIN(updated_at))), 0)::float8 AS idle,
           COUNT(*) FILTER (WHERE updated_at < NOW() - make_interval(secs => $1)) AS stalled
    FROM sagas
    WHERE status IN {ACTIVE_STATUSES_SQL} AND saga_name NOT LIKE $2 ESCAPE '\\'
      AND {{condition}}
    GROUP BY saga_name, status
    ORDER BY saga_name, status
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters

# The sagas waiting for a person per name and status, served by idx_sagas_waiting (a
# partial index on them, whose statuses the query repeats as literals).
_ATTENTION_SUMMARY = f"""
    SELECT saga_name, status, COUNT(*) AS sagas
    FROM sagas
    WHERE status IN {WAITING_STATUSES_SQL} AND saga_name NOT LIKE $1 ESCAPE '\\'
      AND {{condition}}
    GROUP BY saga_name, status
    ORDER BY saga_name, status
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters


class _PostgreSQLSagaMaintenanceMixin:
    """Read-only statistics, retention cleanup and health probing.

    Statistics, counts and cleanup cover the current tenant (every tenant in
    the system scope).
    """

    if TYPE_CHECKING:

        async def _get_pool(self) -> "Pool": ...

        def _format_bytes(self, num_bytes: int) -> str: ...

    async def get_saga_statistics(self) -> dict[str, Any]:
        """Get storage statistics"""

        pool = await self._get_pool()

        async with acquire_scoped(pool) as conn:
            # Count by status
            params: list[Any] = []
            condition = tenant_condition("tenant_id", params)
            status_rows = await conn.fetch(
                f"""
                SELECT status, COUNT(*) as count
                FROM sagas WHERE {condition}
                GROUP BY status
            """,  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                *params,
            )

            status_counts = {row["status"]: row["count"] for row in status_rows}
            total_sagas = sum(status_counts.values())

            # Get database size
            db_size_row = await conn.fetchrow("SELECT pg_database_size(current_database()) as size")
            db_size = db_size_row["size"] if db_size_row else 0

            return {
                "total_sagas": total_sagas,
                "by_status": status_counts,
                "database_size_bytes": db_size,
                "database_size_human": self._format_bytes(db_size),
            }

    async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
        """Idle time of the active sagas per name and status, in one query (#734).

        Covers the current tenant; every tenant in the system scope, where the
        connection's ``app.tenant_id`` is ``'*'``, which the RLS policy admits.
        """
        pool = await self._get_pool()
        params: list[Any] = [float(stall_after), RESERVED_SAGA_LIKE]
        condition = tenant_condition("tenant_id", params)
        async with acquire_scoped(pool) as conn:
            rows = await conn.fetch(_IDLE_SUMMARY.format(condition=condition), *params)
        return [
            SagaIdleRow(row["saga_name"], row["status"], float(row["idle"]), int(row["stalled"]))
            for row in rows
        ]

    async def saga_attention_summary(self) -> list[SagaAttentionRow]:
        """Sagas waiting for a person per name and status, in one query (#674).

        Covers the current tenant; every tenant in the system scope.
        """
        pool = await self._get_pool()
        params: list[Any] = [RESERVED_SAGA_LIKE]
        condition = tenant_condition("tenant_id", params)
        async with acquire_scoped(pool) as conn:
            rows = await conn.fetch(_ATTENTION_SUMMARY.format(condition=condition), *params)
        return [
            SagaAttentionRow(row["saga_name"], row["status"], int(row["sagas"])) for row in rows
        ]

    async def cleanup_completed_sagas(
        self, older_than: datetime, statuses: list[SagaStatus] | None = None
    ) -> int:
        """Clean up old completed sagas"""

        if statuses is None:
            statuses = [SagaStatus.COMPLETED, SagaStatus.ROLLED_BACK]

        pool = await self._get_pool()
        params: list[Any] = [[s.value for s in statuses], older_than, RESERVED_SAGA_LIKE]
        condition = tenant_condition("tenant_id", params)

        async with acquire_scoped(pool) as conn:
            result = await conn.execute(
                f"""
                DELETE FROM sagas
                WHERE status = ANY($1) AND updated_at < $2
                  AND saga_name NOT LIKE $3 ESCAPE '\\' AND {condition}
            """,  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                *params,
            )

            return int(result.split()[-1])  # Extract affected row count

    async def health_check(self) -> dict[str, Any]:
        """Check storage health"""

        try:
            pool = await self._get_pool()

            async with acquire_scoped(pool) as conn:
                # Test basic query
                result = await conn.fetchval("SELECT 1")
                if result != 1:
                    msg = "Basic query failed"
                    raise RuntimeError(msg)

                # Get PostgreSQL version
                version = await conn.fetchval("SELECT version()")

                # Get connection stats
                pool_size = pool.get_size()

                return {
                    "status": "healthy",
                    "storage_type": "postgresql",
                    "postgresql_version": version.split()[1] if version else "unknown",
                    "pool_size": pool_size,
                    "timestamp": datetime.now(UTC).isoformat(),
                }

        except Exception as e:
            return {
                "status": "unhealthy",
                "storage_type": "postgresql",
                "error": str(e),
                "timestamp": datetime.now(UTC).isoformat(),
            }

    async def count(self) -> int:
        """Count total sagas."""
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            params: list[Any] = []
            condition = tenant_condition("tenant_id", params)
            return int(
                await conn.fetchval(f"SELECT COUNT(*) FROM sagas WHERE {condition}", *params)  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
            )
