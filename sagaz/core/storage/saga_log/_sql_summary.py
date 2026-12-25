"""``saga_idle_summary`` and ``saga_attention_summary`` of the SQL saga logs (#630).

One query each, over ``saga_transaction`` (``idx_saga_transaction_status`` on PostgreSQL)
and, for the idle time, each active transaction's activities by primary key. What they
count is in ``_summary``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from sagaz.core.storage._reserved import RESERVED_SAGA_LIKE
from sagaz.core.storage._saga_attention import WAITING_STATUSES_SQL, SagaAttentionRow
from sagaz.core.storage._saga_idle import ACTIVE_STATUSES_SQL, SagaIdleRow, summarize
from sagaz.core.storage.saga_log._codec import as_datetime
from sagaz.core.storage.saga_log._summary import last_write

_ACTIVITY = (
    "FROM saga_activity a WHERE a.tenant_id = t.tenant_id AND a.transaction_id = t.transaction_id"
)

# PostgreSQL: $1 is the scoped tenant (None in the system scope), as in every read.
_PG_ACTIVE = f"""
    SELECT t.flow, t.status,
           GREATEST(t.updated_at, (SELECT MAX(GREATEST(a.started_at, a.ended_at)) {_ACTIVITY}))
               AS last_write
    FROM saga_transaction t
    WHERE ($1::text IS NULL OR t.tenant_id = $1) AND t.coordination = 'orchestrated'
      AND t.status IN {ACTIVE_STATUSES_SQL} AND t.flow NOT LIKE $3 ESCAPE '\\'
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
_PG_IDLE = f"""
    SELECT flow AS saga_name, status,
           GREATEST(EXTRACT(EPOCH FROM (NOW() - MIN(last_write))), 0)::float8 AS idle,
           COUNT(*) FILTER (WHERE last_write < NOW() - make_interval(secs => $2)) AS stalled
    FROM ({_PG_ACTIVE}) active
    GROUP BY flow, status
    ORDER BY flow, status
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
_PG_WAITING = f"""
    SELECT flow AS saga_name, status, COUNT(*) AS sagas
    FROM saga_transaction
    WHERE ($1::text IS NULL OR tenant_id = $1) AND coordination = 'orchestrated'
      AND status IN {WAITING_STATUSES_SQL} AND flow NOT LIKE $2 ESCAPE '\\'
    GROUP BY flow, status
    ORDER BY flow, status
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters

# SQLite: {tenant} is the store's tenant clause, bound first. Times are ISO text, so the
# latest write is taken in Python.
_SQLITE_ACTIVE = f"""
    SELECT t.flow, t.status, t.updated_at,
           (SELECT MAX(a.started_at) {_ACTIVITY}) AS started,
           (SELECT MAX(a.ended_at) {_ACTIVITY}) AS ended
    FROM saga_transaction t
    WHERE {{tenant}} AND t.coordination = 'orchestrated'
      AND t.status IN {ACTIVE_STATUSES_SQL} AND t.flow NOT LIKE ? ESCAPE '\\'
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
_SQLITE_WAITING = f"""
    SELECT flow AS saga_name, status, COUNT(*) AS sagas
    FROM saga_transaction
    WHERE {{tenant}} AND coordination = 'orchestrated'
      AND status IN {WAITING_STATUSES_SQL} AND flow NOT LIKE ? ESCAPE '\\'
    GROUP BY flow, status
    ORDER BY flow, status
"""  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters


def _waiting(rows: list[Any]) -> list[SagaAttentionRow]:
    return [SagaAttentionRow(r["saga_name"], r["status"], int(r["sagas"])) for r in rows]


class PostgreSQLSummaryMixin:
    # Provided by the store: a read in the current scope, the tenant bound as $1.
    _fetch: Callable[..., Awaitable[list[Any]]]

    async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
        """Idle time of the orchestrated active transactions, in one query (#630)."""
        rows = await self._fetch(_PG_IDLE, float(stall_after), RESERVED_SAGA_LIKE)
        return [
            SagaIdleRow(r["saga_name"], r["status"], float(r["idle"]), int(r["stalled"]))
            for r in rows
        ]

    async def saga_attention_summary(self) -> list[SagaAttentionRow]:
        """The orchestrated transactions waiting for a person, in one query (#630)."""
        return _waiting(await self._fetch(_PG_WAITING, RESERVED_SAGA_LIKE))


class SQLiteSummaryMixin:
    # Provided by the store: a read in the current scope, its tenant clause bound first.
    _fetch: Callable[..., Awaitable[list[Any]]]

    async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
        """Idle time of the orchestrated active transactions, in one query (#630)."""
        rows = await self._fetch(_SQLITE_ACTIVE, RESERVED_SAGA_LIKE)
        active = []
        for r in rows:
            updated = as_datetime(r["updated_at"])
            assert updated is not None  # NOT NULL
            since = last_write(updated, (as_datetime(r["started"]), as_datetime(r["ended"])))
            active.append((r["flow"], r["status"], since))
        return summarize(active, datetime.now(UTC), stall_after)

    async def saga_attention_summary(self) -> list[SagaAttentionRow]:
        """The orchestrated transactions waiting for a person, in one query (#630)."""
        return _waiting(await self._fetch(_SQLITE_WAITING, RESERVED_SAGA_LIKE))
