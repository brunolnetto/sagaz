"""Stops and deadline suspension of the SQLite participant state (#665, ADR-045).

A ``choreography_stops`` row is a handler that stopped for forward recovery: its failed
event and what it failed with (``body``), and the request that answered it
(``answered_by``, ``answer``, ``answered_at``), ``NULL`` while it is open. A
``choreography_deadlines`` row with ``suspended_at`` set is held by a stop: it is not
claimed.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sagaz.choreography.events import Event
from sagaz.choreography.state._base import Deadline, resumed
from sagaz.choreography.state._stop import Stop, check_answer
from sagaz.core.storage._tenancy import write_tenant

if TYPE_CHECKING:
    from aiosqlite import Connection

STOPS_SCHEMA = """
CREATE TABLE IF NOT EXISTS choreography_stops (
    tenant_id      TEXT NOT NULL,
    participant    TEXT NOT NULL,
    stop_id        TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    event_id       TEXT NOT NULL,
    body           TEXT NOT NULL,
    stopped_at     TEXT NOT NULL,
    answered_by    TEXT,
    answer         TEXT,
    answered_at    TEXT,
    PRIMARY KEY (tenant_id, participant, stop_id)
);
CREATE INDEX IF NOT EXISTS idx_choreography_stops_tx
    ON choreography_stops (tenant_id, participant, correlation_id);
"""

_COLUMNS = "SELECT tenant_id, participant, stop_id, body, answered_by, answer, answered_at"
# Recorded unless the participant has an open stop for the same failed event.
_RECORD = (
    "INSERT OR IGNORE INTO choreography_stops (tenant_id, participant, stop_id,"
    " correlation_id, event_id, body, stopped_at) SELECT ?, ?, ?, ?, ?, ?, ?"
    " WHERE NOT EXISTS (SELECT 1 FROM choreography_stops WHERE tenant_id = ?"
    " AND participant = ? AND event_id = ? AND answered_by IS NULL)"
)
# The stop kept: the one of this id, else the open one of this failed event.
_KEPT = (
    f"{_COLUMNS} FROM choreography_stops WHERE tenant_id = ? AND participant = ?"
    " AND (stop_id = ? OR (event_id = ? AND answered_by IS NULL))"
    " ORDER BY stop_id = ? DESC LIMIT 1"
)
# The compare-and-set: an open stop, or one this request already won (its redelivery).
_ANSWER = (
    "UPDATE choreography_stops SET answered_by = ?, answer = COALESCE(answer, ?),"
    " answered_at = COALESCE(answered_at, ?) WHERE tenant_id = ? AND participant = ?"
    " AND correlation_id = ? AND stop_id = ? AND (answered_by IS NULL OR answered_by = ?)"
)
_DEADLINE_KEY = "tenant_id = ? AND participant = ? AND correlation_id = ?"


def _time(value: object) -> datetime | None:
    return datetime.fromisoformat(str(value)) if value else None


def to_stop(row: Sequence[Any]) -> Stop:
    tenant, participant, stop_id, body, answered_by, answer, answered_at = row
    return Stop.from_record(
        str(participant),
        str(stop_id),
        json.loads(body),
        str(tenant),
        (answered_by, answer, _time(answered_at)),
    )


class SQLiteRecoveryMixin:
    # Provided by the state.
    _lock: asyncio.Lock
    _connection: Callable[[], Awaitable[Any]]
    deadline: Callable[[str, str], Awaitable[Deadline | None]]

    async def actions(self, participant: str, correlation_id: str) -> list[Event]:
        conn = await self._connection()
        cursor = await conn.execute(
            "SELECT body FROM choreography_actions"
            " WHERE tenant_id = ? AND participant = ? AND correlation_id = ? ORDER BY id",
            (write_tenant(), participant, correlation_id),
        )
        return [Event.from_dict(json.loads(body)) for (body,) in await cursor.fetchall()]

    async def suspend_deadline(self, participant: str, correlation_id: str, at: datetime) -> bool:
        conn = await self._connection()
        async with self._lock:
            cursor = await conn.execute(
                "UPDATE choreography_deadlines SET suspended_at = ?"  # nosec B608 - constant SQL
                f" WHERE {_DEADLINE_KEY} AND suspended_at IS NULL",
                (at.isoformat(), write_tenant(), participant, correlation_id),
            )
            await conn.commit()
        return bool(cursor.rowcount == 1)

    async def resume_deadline(
        self, participant: str, correlation_id: str, at: datetime
    ) -> Deadline | None:
        conn = await self._connection()
        async with self._lock:  # one connection, one lock: the read and update are one
            found = await self.deadline(participant, correlation_id)
            if found is None or found.suspended_at is None:
                return None
            later = resumed(found, at)
            event_due = None if later.event_due_at is None else later.event_due_at.isoformat()
            await conn.execute(
                "UPDATE choreography_deadlines SET due_at = ?, event_due_at = ?,"  # nosec B608 - constant SQL
                f" suspended_at = NULL WHERE {_DEADLINE_KEY}",
                (later.due_at.isoformat(), event_due, write_tenant(), participant, correlation_id),
            )
            await conn.commit()
        return later

    async def record_stop(self, stop: Stop) -> Stop:
        conn = await self._connection()
        tenant, who, event_id = write_tenant(), stop.participant, stop.failed_event_id
        async with self._lock:
            await conn.execute(
                _RECORD,
                (
                    tenant,
                    who,
                    stop.stop_id,
                    stop.correlation_id,
                    event_id,
                    json.dumps(stop.to_record()),
                    stop.stopped_at.isoformat(),
                    tenant,
                    who,
                    event_id,
                ),
            )
            await conn.commit()
            cursor = await conn.execute(_KEPT, (tenant, who, stop.stop_id, event_id, stop.stop_id))
            row = await cursor.fetchone()
        return to_stop(row)

    async def stops(self, participant: str, correlation_id: str) -> list[Stop]:
        conn = await self._connection()
        cursor = await conn.execute(
            f"{_COLUMNS} FROM choreography_stops WHERE tenant_id = ? AND participant = ?"  # nosec B608 - constant SQL
            " AND correlation_id = ? ORDER BY stopped_at, stop_id",
            (write_tenant(), participant, correlation_id),
        )
        return [to_stop(row) for row in await cursor.fetchall()]

    async def answer_stop(
        self, participant: str, correlation_id: str, stop_id: str, request_id: str, kind: str
    ) -> bool:
        check_answer(kind)
        conn = await self._connection()
        now = datetime.now(UTC).isoformat()
        key = (write_tenant(), participant, correlation_id, stop_id)
        values = (request_id, kind, now, *key, request_id)
        async with self._lock:  # one writer: the compare-and-set is atomic
            cursor = await conn.execute(_ANSWER, values)
            await conn.commit()
        return bool(cursor.rowcount == 1)


async def prune_stops(conn: Connection, cutoff: str) -> int:
    """Delete the stops answered before *cutoff*: an open stop is kept, however old."""
    cursor = await conn.execute("DELETE FROM choreography_stops WHERE answered_at < ?", (cutoff,))
    return int(cursor.rowcount)
