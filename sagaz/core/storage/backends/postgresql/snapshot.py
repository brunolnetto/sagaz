# ============================================
# FILE: sagaz/storage/backends/postgresql/snapshot.py
# ============================================

"""
PostgreSQL Snapshot Storage

PostgreSQL-based persistent storage for saga snapshots with ACID guarantees,
advanced querying, and referential integrity.

Requires: pip install asyncpg
"""

import asyncio
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sagaz.core.exceptions import MissingDependencyError
from sagaz.core.replay import SagaSnapshot
from sagaz.core.storage._pool_metrics import track_pool, untrack_pool
from sagaz.core.storage.backends.postgresql._schema_version import apply_schema, close_quietly
from sagaz.core.storage.backends.postgresql._snapshot_replay import _PostgreSQLReplayLogMixin
from sagaz.core.storage.backends.postgresql._snapshot_schema import SNAPSHOT_TABLES_SQL
from sagaz.core.storage.interfaces.snapshot import SnapshotStorage
from sagaz.core.storage.snapshot_encryption import SnapshotEncryption

try:
    import asyncpg

    ASYNCPG_AVAILABLE = True
except ImportError:
    ASYNCPG_AVAILABLE = False
    asyncpg = None


def _configuration(row: "asyncpg.Record") -> list[str]:
    """The stored configuration; empty for older rows (the snapshot falls back to [status])."""
    keys = row.keys() if hasattr(row, "keys") else ()
    value = row["configuration"] if "configuration" in keys else None
    if value is None:
        return []
    return json.loads(value) if isinstance(value, str) else list(value)


class PostgreSQLSnapshotStorage(_PostgreSQLReplayLogMixin, SnapshotStorage):
    """
    PostgreSQL implementation of snapshot storage

    Uses PostgreSQL for ACID-compliant snapshot storage with
    full SQL querying capabilities and referential integrity.

    Example:
        >>> async with PostgreSQLSnapshotStorage("postgresql://user:pass@localhost/db") as storage:
        ...     await storage.save_snapshot(snapshot)
    """

    # SQL schema for snapshot tables (from ADR-024)
    CREATE_TABLES_SQL = SNAPSHOT_TABLES_SQL

    def __init__(
        self,
        connection_string: str,
        pool_min_size: int = 5,
        pool_max_size: int = 20,
        encryption: SnapshotEncryption | None = None,
        **pool_kwargs: Any,
    ) -> None:
        """
        Configure the storage backend.

        Args:
            connection_string: asyncpg-compatible DSN
                (e.g. ``postgresql://user:pass@host/db``).
            pool_min_size: Minimum number of connections to keep alive.
            pool_max_size: Maximum connections; extra requests will wait.
            encryption: Keys to encrypt snapshots at rest with (#947); defaults to
                ``SAGAZ_SNAPSHOT_ENCRYPTION_KEYS``, and no encryption when that is unset.
            **pool_kwargs: Forwarded verbatim to ``asyncpg.create_pool``.

        Raises:
            MissingDependencyError: If *asyncpg* is not installed.
        """
        if not ASYNCPG_AVAILABLE:
            msg = "asyncpg"
            raise MissingDependencyError(msg, "PostgreSQL snapshot storage backend")

        self.connection_string = connection_string
        self.pool_min_size = pool_min_size
        self.pool_max_size = pool_max_size
        self.pool_kwargs = pool_kwargs
        if encryption is not None:
            self.encryption = encryption
        self._pool: Any = None
        self._lock = asyncio.Lock()

    async def _get_pool(self) -> "asyncpg.Pool":
        """Get the connection pool, creating it and its schema on first use.

        The lock makes concurrent first calls share one pool: without it each
        would create its own and the losers would leak their connections. The
        pool is published only once its schema is in place.
        """
        if self._pool is not None:
            return self._pool
        async with self._lock:
            if self._pool is None:
                try:
                    pool = await asyncpg.create_pool(
                        self.connection_string,
                        min_size=self.pool_min_size,
                        max_size=self.pool_max_size,
                        **self.pool_kwargs,
                    )
                    try:
                        # Create tables if they don't exist
                        async with pool.acquire() as conn:
                            await apply_schema(conn, "snapshot", self.CREATE_TABLES_SQL)
                    except BaseException:
                        await close_quietly(pool)
                        raise
                    self._pool = pool
                    track_pool(pool, "snapshot")
                except Exception as e:
                    msg = f"Failed to connect to PostgreSQL: {e}"
                    raise ConnectionError(msg) from e

        return self._pool

    async def save_snapshot(self, snapshot: SagaSnapshot) -> None:
        """Save snapshot to PostgreSQL"""
        pool = await self._get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO saga_snapshots (
                    snapshot_id, saga_id, saga_name, step_name, step_index,
                    status, context, completed_steps, created_at, retention_until,
                    configuration
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                ON CONFLICT (saga_id, step_name, created_at) DO UPDATE
                SET
                    snapshot_id = EXCLUDED.snapshot_id,
                    status = EXCLUDED.status,
                    context = EXCLUDED.context,
                    completed_steps = EXCLUDED.completed_steps,
                    retention_until = EXCLUDED.retention_until,
                    configuration = EXCLUDED.configuration
                """,
                snapshot.snapshot_id,
                snapshot.saga_id,
                snapshot.saga_name,
                snapshot.step_name,
                snapshot.step_index,
                snapshot.status.value if hasattr(snapshot.status, "value") else snapshot.status,
                json.dumps(snapshot.context),
                json.dumps(snapshot.completed_steps),
                snapshot.created_at,
                snapshot.retention_until,
                json.dumps([getattr(state, "value", state) for state in snapshot.configuration]),
            )

    async def get_snapshot(self, snapshot_id: UUID) -> SagaSnapshot | None:
        """Retrieve snapshot by ID"""
        pool = await self._get_pool()

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT snapshot_id, saga_id, saga_name, step_name, step_index,
                       status, context, completed_steps, created_at, retention_until, configuration
                FROM saga_snapshots
                WHERE snapshot_id = $1
                """,
                snapshot_id,
            )

            if row is None:
                return None

            return self._row_to_snapshot(row)

    async def get_latest_snapshot(
        self, saga_id: UUID, before_step: str | None = None
    ) -> SagaSnapshot | None:
        """Get most recent snapshot for saga"""
        pool = await self._get_pool()

        async with pool.acquire() as conn:
            if before_step:
                row = await conn.fetchrow(
                    """
                    SELECT snapshot_id, saga_id, saga_name, step_name, step_index,
                           status, context, completed_steps, created_at, retention_until, configuration
                    FROM saga_snapshots
                    WHERE saga_id = $1 AND step_name = $2
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    saga_id,
                    before_step,
                )
            else:
                row = await conn.fetchrow(
                    """
                    SELECT snapshot_id, saga_id, saga_name, step_name, step_index,
                           status, context, completed_steps, created_at, retention_until, configuration
                    FROM saga_snapshots
                    WHERE saga_id = $1
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    saga_id,
                )

            if row is None:
                return None

            return self._row_to_snapshot(row)

    async def get_snapshot_at_time(self, saga_id: UUID, timestamp: datetime) -> SagaSnapshot | None:
        """Get snapshot at or before given timestamp"""
        pool = await self._get_pool()

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT snapshot_id, saga_id, saga_name, step_name, step_index,
                       status, context, completed_steps, created_at, retention_until, configuration
                FROM saga_snapshots
                WHERE saga_id = $1 AND created_at <= $2
                ORDER BY created_at DESC
                LIMIT 1
                """,
                saga_id,
                timestamp,
            )

            if row is None:
                return None

            return self._row_to_snapshot(row)

    async def list_snapshots(self, saga_id: UUID, limit: int = 100) -> list[SagaSnapshot]:
        """List all snapshots for saga"""
        pool = await self._get_pool()

        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT snapshot_id, saga_id, saga_name, step_name, step_index,
                       status, context, completed_steps, created_at, retention_until, configuration
                FROM saga_snapshots
                WHERE saga_id = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                saga_id,
                limit,
            )

            return [self._row_to_snapshot(row) for row in rows]

    async def delete_snapshot(self, snapshot_id: UUID) -> bool:
        """Delete snapshot"""
        pool = await self._get_pool()

        async with pool.acquire() as conn:
            result = await conn.execute(
                """
                DELETE FROM saga_snapshots
                WHERE snapshot_id = $1
                """,
                snapshot_id,
            )

            return bool(result == "DELETE 1")

    async def delete_expired_snapshots(self) -> int:
        """Delete expired snapshots"""
        pool = await self._get_pool()
        now = datetime.now(UTC)

        async with pool.acquire() as conn:
            result = await conn.execute(
                """
                DELETE FROM saga_snapshots
                WHERE retention_until IS NOT NULL
                  AND retention_until < $1
                """,
                now,
            )

            # Parse "DELETE N" result
            return int(result.split()[-1]) if result.startswith("DELETE") else 0

    def _row_to_snapshot(self, row: "asyncpg.Record") -> SagaSnapshot:
        """Convert database row to SagaSnapshot"""
        from sagaz.core.types import SagaStatus

        return SagaSnapshot(
            snapshot_id=row["snapshot_id"],
            saga_id=row["saga_id"],
            saga_name=row["saga_name"],
            step_name=row["step_name"],
            step_index=row["step_index"],
            status=SagaStatus(row["status"]).value,
            context=json.loads(row["context"])
            if isinstance(row["context"], str)
            else row["context"],
            completed_steps=json.loads(row["completed_steps"])
            if isinstance(row["completed_steps"], str)
            else row["completed_steps"],
            created_at=row["created_at"],
            retention_until=row["retention_until"],
            configuration=_configuration(row),
        )

    async def close(self) -> None:
        """Close connection pool"""
        if self._pool:
            untrack_pool(self._pool)
            await self._pool.close()
            self._pool = None

    async def __aenter__(self) -> "PostgreSQLSnapshotStorage":
        """Context manager entry"""
        await self._get_pool()
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        """Context manager exit"""
        await self.close()
