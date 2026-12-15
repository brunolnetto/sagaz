"""SQLite participant state, for single-node deployments and tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sagaz.choreography.events import Event
from sagaz.choreography.state._base import COMPENSATED, COMPLETED, Deadline, ParticipantState
from sagaz.choreography.state._sqlite_stops import STOPS_SCHEMA, SQLiteRecoveryMixin, prune_stops
from sagaz.core.exceptions import MissingDependencyError
from sagaz.core.storage._tenancy import write_tenant

# mypy reads the imports alone: no ignore is needed with or without the dependency.
if TYPE_CHECKING:
    import aiosqlite
    from aiosqlite import Connection
else:
    try:
        import aiosqlite
    except ImportError:  # pragma: no cover - aiosqlite is a dev dependency
        aiosqlite = None

SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS choreography_actions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id      TEXT NOT NULL,
    participant    TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    event_id       TEXT NOT NULL,
    body           TEXT NOT NULL,
    UNIQUE (tenant_id, participant, event_id)
);
CREATE INDEX IF NOT EXISTS idx_choreography_actions_tx
    ON choreography_actions (tenant_id, participant, correlation_id);
CREATE TABLE IF NOT EXISTS choreography_transactions (
    tenant_id      TEXT NOT NULL,
    participant    TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    state          TEXT NOT NULL,
    ended_at       TEXT NOT NULL,
    PRIMARY KEY (tenant_id, participant, correlation_id)
);
CREATE TABLE IF NOT EXISTS choreography_deadlines (
    tenant_id      TEXT NOT NULL,
    participant    TEXT NOT NULL,
    correlation_id TEXT NOT NULL,
    due_at         TEXT NOT NULL,
    claimed_until  TEXT,
    event_due_at   TEXT,
    suspended_at   TEXT,
    PRIMARY KEY (tenant_id, participant, correlation_id)
);
CREATE TABLE IF NOT EXISTS choreography_deliveries (
    tenant_id   TEXT NOT NULL,
    participant TEXT NOT NULL,
    event_id    TEXT NOT NULL,
    handled_at  TEXT NOT NULL,
    claimed_until TEXT,
    PRIMARY KEY (tenant_id, participant, event_id)
);
CREATE TABLE IF NOT EXISTS choreography_settled (
    tenant_id   TEXT NOT NULL,
    participant TEXT NOT NULL,
    event_id    TEXT NOT NULL,
    settled_at  TEXT NOT NULL,
    PRIMARY KEY (tenant_id, participant, event_id)
);
"""
    + STOPS_SCHEMA
)

# A delivery being handled is reserved until claimed_until; NULL means handled
# for good (every row written before #561). The claim takes the row only if it
# is new or its reservation expired.
_CLAIM = (
    "INSERT INTO choreography_deliveries"
    " (tenant_id, participant, event_id, handled_at, claimed_until) VALUES (?, ?, ?, ?, ?)"
    " ON CONFLICT (tenant_id, participant, event_id) DO UPDATE SET"
    " handled_at = excluded.handled_at, claimed_until = excluded.claimed_until"
    " WHERE choreography_deliveries.claimed_until <= ?"
)
_FINISH = (
    "INSERT INTO choreography_deliveries"
    " (tenant_id, participant, event_id, handled_at, claimed_until) VALUES (?, ?, ?, ?, NULL)"
    " ON CONFLICT (tenant_id, participant, event_id) DO UPDATE SET"
    " handled_at = excluded.handled_at, claimed_until = NULL"
)


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _at(moment: datetime) -> str:
    # A fixed width, so reservation times compare as text.
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


# An action the end of its transaction returned, or claimed for a late undo (#676).
_SETTLE = (
    "INSERT OR IGNORE INTO choreography_settled (tenant_id, participant, event_id, settled_at)"
    " SELECT tenant_id, participant, event_id, ? FROM choreography_actions"
    " WHERE tenant_id = ? AND participant = ? AND correlation_id = ?"
)
# A late action: settled if its transaction is compensated and it was not settled yet.
_SETTLE_LATE = (
    "INSERT OR IGNORE INTO choreography_settled (tenant_id, participant, event_id, settled_at)"
    " SELECT ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM choreography_transactions"
    " WHERE tenant_id = ? AND participant = ? AND correlation_id = ? AND state = 'compensated')"
)

_DEADLINE = (
    "SELECT tenant_id, participant, correlation_id, due_at, event_due_at, claimed_until,"
    " suspended_at"
)
_KEY = "tenant_id = ? AND participant = ? AND correlation_id = ?"
# Claimable: not suspended for forward recovery (#665), and not claimed at the time bound.
_FREE = "suspended_at IS NULL AND (claimed_until IS NULL OR claimed_until <= ?)"


def _time(value: object) -> datetime | None:
    return datetime.fromisoformat(str(value)) if value else None


def _deadline(row: Sequence[object]) -> Deadline:
    tenant, participant, correlation, due, event_due, claimed, suspended = row
    return Deadline(
        str(tenant),
        str(participant),
        str(correlation),
        datetime.fromisoformat(str(due)),
        _time(event_due),  # NULL before #749: a processing-time deadline
        _time(claimed),
        _time(suspended),  # NULL: running (#665)
    )


async def _migrate(conn: Connection) -> None:
    """Add the columns of #561, #749 and #665 to tables created before them."""
    for table, column in (
        ("choreography_deliveries", "claimed_until"),
        ("choreography_deadlines", "event_due_at"),
        ("choreography_deadlines", "suspended_at"),
    ):
        cursor = await conn.execute(f"PRAGMA table_info({table})")
        if column not in {row[1] for row in await cursor.fetchall()}:
            await conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT")


class SQLiteParticipantState(SQLiteRecoveryMixin, ParticipantState):
    """Participant state in a SQLite file (or ``":memory:"``)."""

    def __init__(self, db_path: str = ":memory:") -> None:
        if aiosqlite is None:  # pragma: no cover - the driver is installed in tests
            msg = "aiosqlite"
            raise MissingDependencyError(msg, "SQLite participant state")
        self.db_path = db_path
        self._conn: Connection | None = None
        self._lock = asyncio.Lock()
        self._init_lock = asyncio.Lock()

    async def _connection(self) -> Connection:
        # Initialized once, and published only when ready: a concurrent caller
        # must neither open a second connection nor use a half-made schema.
        conn = self._conn
        if conn is None:
            async with self._init_lock:
                conn = self._conn
                if conn is None:
                    conn = await aiosqlite.connect(self.db_path)
                    await conn.executescript(SCHEMA)
                    await _migrate(conn)
                    await conn.commit()
                    self._conn = conn
        return conn

    async def record_action(self, participant: str, event: Event) -> bool:
        if not event.saga_id:
            return False
        conn = await self._connection()
        tenant = write_tenant()
        key = (tenant, participant, event.saga_id)
        async with self._lock:  # one connection, one lock: the steps below are one (#676)
            recorded = await conn.execute(
                "INSERT OR IGNORE INTO choreography_actions"
                " (tenant_id, participant, correlation_id, event_id, body)"
                " SELECT ?, ?, ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM choreography_transactions"
                "  WHERE tenant_id = ? AND participant = ? AND correlation_id = ?)",
                (
                    tenant,
                    participant,
                    event.saga_id,
                    event.event_id,
                    json.dumps(event.to_dict()),
                    *key,
                ),
            )
            late = recorded.rowcount == 0 and await self._settle_late(conn, key, event)
            await conn.commit()
        return late

    @staticmethod
    async def _settle_late(conn: Connection, key: tuple[str, str, str], event: Event) -> bool:
        """Settle *event*'s action if its transaction is compensated: True if it was not."""
        tenant, participant, _ = key
        values = (tenant, participant, event.event_id, _now(), *key)
        cursor = await conn.execute(_SETTLE_LATE, values)
        return bool(cursor.rowcount == 1)

    async def finish(
        self, participant: str, correlation_id: str, *, compensated: bool
    ) -> list[Event]:
        conn = await self._connection()
        key = (write_tenant(), participant, correlation_id)
        async with self._lock:
            cursor = await conn.execute(
                "SELECT body FROM choreography_actions"
                " WHERE tenant_id = ? AND participant = ? AND correlation_id = ? ORDER BY id",
                key,
            )
            done = [Event.from_dict(json.loads(body)) for (body,) in await cursor.fetchall()]
            await conn.execute(_SETTLE, (_now(), *key))
            for table in ("choreography_actions", "choreography_deadlines"):
                await conn.execute(
                    f"DELETE FROM {table}"  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                    " WHERE tenant_id = ? AND participant = ? AND correlation_id = ?",
                    key,
                )
            await conn.execute(
                "INSERT INTO choreography_transactions"
                " (tenant_id, participant, correlation_id, state, ended_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT (tenant_id, participant, correlation_id) DO UPDATE SET"
                " state = CASE WHEN excluded.state = 'compensated' THEN 'compensated'"
                " ELSE choreography_transactions.state END",
                (*key, COMPENSATED if compensated else COMPLETED, _now()),
            )
            await conn.commit()
        return done

    async def was_compensated(self, participant: str, correlation_id: str) -> bool:
        conn = await self._connection()
        cursor = await conn.execute(
            "SELECT 1 FROM choreography_transactions WHERE tenant_id = ? AND participant = ?"
            " AND correlation_id = ? AND state = 'compensated'",
            (write_tenant(), participant, correlation_id),
        )
        return await cursor.fetchone() is not None

    async def ended(self, participant: str, correlation_id: str) -> str | None:
        conn = await self._connection()
        cursor = await conn.execute(
            f"SELECT state FROM choreography_transactions WHERE {_KEY}",  # nosec B608 - constant SQL
            (write_tenant(), participant, correlation_id),
        )
        row = await cursor.fetchone()
        return None if row is None else str(row[0])

    async def first_delivery(self, participant: str, event_id: str) -> bool:
        conn = await self._connection()
        async with self._lock:
            cursor = await conn.execute(
                "INSERT OR IGNORE INTO choreography_deliveries"
                " (tenant_id, participant, event_id, handled_at) VALUES (?, ?, ?, ?)",
                (write_tenant(), participant, event_id, _now()),
            )
            await conn.commit()
        return bool(cursor.rowcount == 1)

    async def claim_delivery(self, participant: str, event_id: str, lease: timedelta) -> bool:
        conn = await self._connection()
        now = datetime.now(UTC)
        async with self._lock:
            cursor = await conn.execute(
                _CLAIM,
                (write_tenant(), participant, event_id, _at(now), _at(now + lease), _at(now)),
            )
            await conn.commit()
        return bool(cursor.rowcount == 1)

    async def finish_delivery(self, participant: str, event_id: str) -> None:
        conn = await self._connection()
        async with self._lock:
            await conn.execute(_FINISH, (write_tenant(), participant, event_id, _now()))
            await conn.commit()

    async def set_deadline(
        self,
        participant: str,
        correlation_id: str,
        due_at: datetime,
        event_due_at: datetime | None = None,
    ) -> None:
        conn = await self._connection()
        key = (write_tenant(), participant, correlation_id)
        event_due = None if event_due_at is None else event_due_at.isoformat()
        async with self._lock:
            await conn.execute(
                "INSERT OR REPLACE INTO choreography_deadlines"
                " (tenant_id, participant, correlation_id, due_at, claimed_until, event_due_at)"
                " SELECT ?, ?, ?, ?, NULL, ? WHERE NOT EXISTS ("  # nosec B608 - constant SQL
                f" SELECT 1 FROM choreography_transactions WHERE {_KEY})",
                (*key, due_at.isoformat(), event_due, *key),
            )
            await conn.commit()

    async def deadline(self, participant: str, correlation_id: str) -> Deadline | None:
        conn = await self._connection()
        cursor = await conn.execute(
            f"{_DEADLINE} FROM choreography_deadlines WHERE {_KEY}",  # nosec B608 - constant SQL
            (write_tenant(), participant, correlation_id),
        )
        row = await cursor.fetchone()
        return None if row is None else _deadline(row)

    async def claim_deadline(
        self, participant: str, correlation_id: str, now: datetime, lease: timedelta
    ) -> bool:
        conn = await self._connection()
        async with self._lock:
            cursor = await conn.execute(
                f"UPDATE choreography_deadlines SET claimed_until = ? WHERE {_KEY} AND {_FREE}",  # nosec B608 - constant SQL
                (
                    (now + lease).isoformat(),
                    write_tenant(),
                    participant,
                    correlation_id,
                    now.isoformat(),
                ),
            )
            await conn.commit()
        return bool(cursor.rowcount == 1)

    async def claim_due_deadlines(
        self, participants: Collection[str], now: datetime, lease: timedelta, limit: int = 100
    ) -> list[Deadline]:
        names = list(participants)
        if not names:
            return []
        conn = await self._connection()
        marks = ", ".join("?" for _ in names)
        async with self._lock:
            cursor = await conn.execute(
                f"{_DEADLINE} FROM choreography_deadlines"  # nosec B608 - only constant SQL fragments are interpolated; values are bound parameters
                f" WHERE participant IN ({marks}) AND due_at <= ? AND {_FREE}"
                " ORDER BY due_at LIMIT ?",
                (*names, now.isoformat(), now.isoformat(), limit),
            )
            due = [_deadline(row) for row in await cursor.fetchall()]
            await conn.executemany(
                f"UPDATE choreography_deadlines SET claimed_until = ? WHERE {_KEY}",  # nosec B608 - constant SQL
                [
                    ((now + lease).isoformat(), d.tenant_id, d.participant, d.correlation_id)
                    for d in due
                ],
            )
            await conn.commit()
        return due

    async def prune(self, older_than: timedelta) -> int:
        conn = await self._connection()
        cutoff = (datetime.now(UTC) - older_than).isoformat()
        async with self._lock:
            ended = await conn.execute(
                "DELETE FROM choreography_transactions WHERE ended_at < ?", (cutoff,)
            )
            seen = await conn.execute(
                "DELETE FROM choreography_deliveries WHERE handled_at < ?", (cutoff,)
            )
            settled = await conn.execute(
                "DELETE FROM choreography_settled WHERE settled_at < ?", (cutoff,)
            )
            stops = await prune_stops(conn, cutoff)
            await conn.commit()
        return int(ended.rowcount) + int(seen.rowcount) + int(settled.rowcount) + stops

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
