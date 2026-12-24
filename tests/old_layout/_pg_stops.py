"""Stops and deadline suspension of the PostgreSQL participant state (#665, ADR-045).

A ``choreography_stops`` row is a handler that stopped for forward recovery: its failed
event and what it failed with (``body``), and the request that answered it
(``answered_by``, ``answer``, ``answered_at``), ``NULL`` while it is open. Every replica
of the participant shares the table, so the compare-and-set on the answer lets exactly
one request win a stop. A ``choreography_deadlines`` row with ``suspended_at`` set is
held by a stop: it is not claimed.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sagaz.choreography.events import Event
from sagaz.choreography.state._base import Deadline
from sagaz.choreography.state._stop import Stop, check_answer
from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.backends.postgresql._tenancy import acquire_scoped, tenant_isolation_sql

if TYPE_CHECKING:
    from asyncpg import Connection, Pool

STOPS_SCHEMA = f"""
ALTER TABLE choreography_deadlines ADD COLUMN IF NOT EXISTS suspended_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS choreography_stops (
    tenant_id      TEXT        NOT NULL DEFAULT 'default',
    participant    TEXT        NOT NULL,
    stop_id        TEXT        NOT NULL,
    correlation_id TEXT        NOT NULL,
    event_id       TEXT        NOT NULL,
    body           JSONB       NOT NULL,
    stopped_at     TIMESTAMPTZ NOT NULL,
    answered_by    TEXT,
    answer         TEXT,
    answered_at    TIMESTAMPTZ,
    PRIMARY KEY (tenant_id, participant, stop_id)
);
CREATE INDEX IF NOT EXISTS idx_choreography_stops_tx
    ON choreography_stops (tenant_id, participant, correlation_id);
{tenant_isolation_sql("choreography_stops")}
"""

_COLUMNS = "tenant_id, participant, stop_id, body, answered_by, answer, answered_at"
_DEADLINE_KEY = "tenant_id = $1 AND participant = $2 AND correlation_id = $3"
# Recorded unless the participant has an open stop for the same failed event; the
# advisory lock serializes two records of one failed event (replicas of a redelivery).
_EVENT_LOCK = "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2 || '/stop/' || $3))"
_RECORD = (
    "INSERT INTO choreography_stops (tenant_id, participant, stop_id, correlation_id,"
    " event_id, body, stopped_at) SELECT $1, $2, $3, $4, $5, $6::jsonb, $7"
    " WHERE NOT EXISTS (SELECT 1 FROM choreography_stops WHERE tenant_id = $1"
    " AND participant = $2 AND event_id = $5 AND answered_by IS NULL)"
    " ON CONFLICT (tenant_id, participant, stop_id) DO NOTHING"
)
# The stop kept: the one of this id, else the open one of this failed event.
_KEPT = (
    f"SELECT {_COLUMNS} FROM choreography_stops WHERE tenant_id = $1 AND participant = $2"  # nosec B608 - constant SQL
    " AND (stop_id = $3 OR (event_id = $4 AND answered_by IS NULL))"
    " ORDER BY stop_id = $3 DESC LIMIT 1"
)
# The compare-and-set: an open stop, or one this request already won (its redelivery).
# The row lock of UPDATE makes a concurrent answer re-check the condition: one wins.
_ANSWER = (
    "UPDATE choreography_stops SET answered_by = $5, answer = COALESCE(answer, $6),"
    " answered_at = COALESCE(answered_at, $7) WHERE tenant_id = $1 AND participant = $2"
    " AND correlation_id = $3 AND stop_id = $4 AND (answered_by IS NULL OR answered_by = $5)"
    " RETURNING 1"
)
# The due times move later by how long it was suspended, never earlier.
_RESUME = (
    "UPDATE choreography_deadlines"
    " SET due_at = due_at + GREATEST($4 - suspended_at, interval '0'),"
    " event_due_at = event_due_at + GREATEST($4 - suspended_at, interval '0'),"
    f" suspended_at = NULL WHERE {_DEADLINE_KEY} AND suspended_at IS NOT NULL"  # nosec B608 - constant SQL
    " RETURNING tenant_id, participant, correlation_id, due_at, event_due_at, claimed_until,"
    " suspended_at"
)


def _body(body: str | dict[str, Any]) -> dict[str, Any]:
    """A JSONB column as asyncpg returns it: text without a codec, a dict with one."""
    return dict(json.loads(body)) if isinstance(body, str) else body


def to_stop(row: Mapping[str, Any]) -> Stop:
    body = row["body"]
    return Stop.from_record(
        row["participant"],
        row["stop_id"],
        _body(body),
        row["tenant_id"],
        (row["answered_by"], row["answer"], row["answered_at"]),
    )


class PostgreSQLRecoveryMixin:
    _get_pool: Callable[[], Awaitable[Pool]]  # provided by the state

    async def actions(self, participant: str, correlation_id: str) -> list[Event]:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            rows = await conn.fetch(
                "SELECT body FROM choreography_actions"  # nosec B608 - constant SQL
                f" WHERE {_DEADLINE_KEY} ORDER BY id",
                write_tenant(),
                participant,
                correlation_id,
            )
        return [Event.from_dict(_body(row["body"])) for row in rows]

    async def suspend_deadline(self, participant: str, correlation_id: str, at: datetime) -> bool:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            suspended = await conn.fetchval(
                "UPDATE choreography_deadlines SET suspended_at = $4"  # nosec B608 - constant SQL
                f" WHERE {_DEADLINE_KEY} AND suspended_at IS NULL RETURNING 1",
                write_tenant(),
                participant,
                correlation_id,
                at,
            )
        return suspended is not None

    async def resume_deadline(
        self, participant: str, correlation_id: str, at: datetime
    ) -> Deadline | None:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            row = await conn.fetchrow(_RESUME, write_tenant(), participant, correlation_id, at)
        return None if row is None else Deadline(**dict(row))

    async def record_stop(self, stop: Stop) -> Stop:
        tenant, who, event_id = write_tenant(), stop.participant, stop.failed_event_id
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn, conn.transaction():
            await conn.execute(_EVENT_LOCK, tenant, who, event_id)
            await conn.execute(
                _RECORD,
                tenant,
                who,
                stop.stop_id,
                stop.correlation_id,
                event_id,
                json.dumps(stop.to_record()),
                stop.stopped_at,
            )
            row = await conn.fetchrow(_KEPT, tenant, who, stop.stop_id, event_id)
        return to_stop(row)

    async def stops(self, participant: str, correlation_id: str) -> list[Stop]:
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            rows = await conn.fetch(
                f"SELECT {_COLUMNS} FROM choreography_stops"  # nosec B608 - constant SQL
                f" WHERE {_DEADLINE_KEY} ORDER BY stopped_at, stop_id",
                write_tenant(),
                participant,
                correlation_id,
            )
        return [to_stop(row) for row in rows]

    async def answer_stop(
        self, participant: str, correlation_id: str, stop_id: str, request_id: str, kind: str
    ) -> bool:
        check_answer(kind)
        pool = await self._get_pool()
        async with acquire_scoped(pool) as conn:
            won = await conn.fetchval(
                _ANSWER,
                write_tenant(),
                participant,
                correlation_id,
                stop_id,
                request_id,
                kind,
                datetime.now(UTC),
            )
        return won is not None


async def prune_stops(conn: Connection, cutoff: datetime) -> int:
    """Delete the stops answered before *cutoff*: an open stop is kept, however old."""
    status = await conn.execute("DELETE FROM choreography_stops WHERE answered_at < $1", cutoff)
    return int(status.split()[-1])
