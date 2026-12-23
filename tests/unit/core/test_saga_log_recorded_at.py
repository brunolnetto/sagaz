"""The saga log's recording time, ``recorded_at`` (#747, docs/reference/time-axes.md).

``TestRecordedAtContract`` runs on the in-memory and SQLite stores here, and on
PostgreSQL in ``tests/integration/test_saga_log_postgresql.py``.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from sagaz.core.storage.saga_log import LogWrite
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import system_scope
from tests.unit.core.test_saga_log import T0, event, store, tx
from tests.unit.core.test_saga_log_export import read_all

__all__ = ["store"]  # the memory and SQLite fixture

#: How far the store's clock (the database's, on PostgreSQL) may be from the test's.
SKEW = timedelta(minutes=5)


class TestRecordedAtContract:
    async def test_the_store_records_when_it_appends(self, store):
        before = datetime.now(UTC)
        stored = await store.write(
            LogWrite(transaction=tx(), events=[event(), event(event_type="StepExecuted")])
        )
        recorded = {e.recorded_at for e in stored}
        assert len(recorded) == 1  # one write, one recording time
        (recorded_at,) = recorded
        assert recorded_at is not None
        assert recorded_at.tzinfo is not None
        assert before - SKEW <= recorded_at <= datetime.now(UTC) + SKEW
        # Event time is the publisher's, and is kept as it is.
        assert [e.occurred_at for e in stored] == [T0, T0]

    async def test_reads_return_what_the_write_recorded(self, store):
        stored = await store.write(LogWrite(transaction=tx(), events=[event()]))
        (read,) = await store.events("t-1")
        assert read.recorded_at == stored[0].recorded_at
        with system_scope():
            (exported,) = await read_all(store)
        assert exported.event.recorded_at == stored[0].recorded_at

    async def test_a_recording_time_given_by_the_writer_is_ignored(self, store):
        forged = datetime(2000, 1, 1, tzinfo=UTC)
        stored = await store.write(
            LogWrite(transaction=tx(), events=[replace(event(), recorded_at=forged)])
        )
        (read,) = await store.events("t-1")
        assert stored[0].recorded_at != forged
        assert read.recorded_at == stored[0].recorded_at

    async def test_a_later_write_is_recorded_later(self, store):
        first = await store.write(LogWrite(transaction=tx(), events=[event()]))
        second = await store.write(LogWrite(events=[event(event_type="SagaCompleted")]))
        assert first[0].recorded_at is not None
        assert second[0].recorded_at is not None
        assert second[0].recorded_at >= first[0].recorded_at


# The saga_log_event table as SQLite stores created it before #747.
_OLD_EVENT_TABLE = """
CREATE TABLE saga_log_event (
    tenant_id TEXT NOT NULL, transaction_id TEXT NOT NULL, sequence INTEGER NOT NULL,
    event_id TEXT NOT NULL UNIQUE, event_type TEXT NOT NULL, kind TEXT NOT NULL,
    source TEXT, causation_id TEXT, payload TEXT NOT NULL DEFAULT '{}',
    occurred_at TEXT NOT NULL, event_version INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (tenant_id, transaction_id, sequence)
);
INSERT INTO saga_log_event VALUES
    ('default', 't-1', 1, 'old-1', 'SagaStarted', 'lifecycle', 'orders', NULL, '{}',
     '2026-11-18T12:00:00+00:00', 1);
"""


async def test_sqlite_adds_the_column_and_old_entries_read_as_none(tmp_path):
    path = tmp_path / "old.db"
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(_OLD_EVENT_TABLE)
    async with SQLiteSagaLogStore(str(path)) as log:
        (old,) = await log.events("t-1")
        assert old.event_id == "old-1"
        assert old.occurred_at == T0
        assert old.recorded_at is None  # unknown: not backfilled from occurred_at
        stored = await log.write(LogWrite(events=[event(event_type="SagaCompleted")]))
        assert stored[0].sequence == 2
        with system_scope():
            exported = await read_all(log)
        assert [e.event.recorded_at for e in exported] == [None, stored[0].recorded_at]
    # Opening it again changes nothing (the migration is idempotent).
    async with SQLiteSagaLogStore(str(path)) as log:
        assert [e.recorded_at for e in await log.events("t-1")] == [None, stored[0].recorded_at]
