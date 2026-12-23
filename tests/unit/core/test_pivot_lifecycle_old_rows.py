"""Rows written before #720 read as they were written, after the upgrade (#723).

docs/reference/saga-lifecycle.md, "Rows written before" and "Upgrading": old streams
keep ``SagaRolledBack`` / ``rolled_back`` and ``SagaFailed`` / ``failed``, an old pivot
notice keeps the kind ``business`` and reads as a notice by the read rule, the classic
tracker's records keep their status, and ``migrate`` copies events as they are, which
is the one parity exception. A SQLite log file in the 2.6.0 schema opens, reads its
old rows and takes the new ones.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from sagaz import RecoveryAction, SagaFailedError
from sagaz.choreography.tracker import load_status, status_from_log
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.saga_log import EventKind, InMemorySagaLogStore, _model, migrate
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.tenant import tenant_scope
from sagaz.projections import build_projection
from tests.unit.core._pre_720_rows import (
    MIGRATED,
    migrate_exception,
    old_choreography,
    old_orchestrated,
    old_sqlite_file,
    old_tracker_record,
    save_tracker_record,
)
from tests.unit.core.test_pivot_lifecycle_recording import order
from tests.unit.test_choreography_pivot import Run, Shop


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    store = SQLiteSagaLogStore(str(tmp_path / "log.db"))
    yield store
    await store.close()


async def reading(log, tid: str) -> tuple[str, str, list[str]]:
    """The row's status, the projection's, and the stream's event types."""
    transaction = await log.get_transaction(tid)
    assert transaction is not None
    stream = await SagaLogEventStore(log).load_stream(tid)
    return transaction.status, build_projection(tid, stream).status, [e.event_type for e in stream]


class TestOldStreams:
    @pytest.mark.parametrize(
        ("outcome", "status", "last"),
        [("partial", "rolled_back", "SagaRolledBack"), ("stopped", "failed", "SagaFailed")],
    )
    async def test_an_old_stream_keeps_its_status(self, log, outcome, status, last):
        await old_orchestrated(log, "o-1", outcome)
        row, projected, types = await reading(log, "o-1")
        assert (row, projected) == (status, status)
        assert types[-2:] in (["StepCompensated", last], ["CompensationStarted", last])
        assert "SagaPartiallyCommitted" not in types
        assert "SagaStoppedForRecovery" not in types


class TestOldPivotNotice:
    async def test_it_keeps_its_kind_and_reads_as_a_notice(self, log):
        await old_choreography(log)
        notice = next(e for e in await log.events("c-old") if e.is_pivot_notice)
        assert (notice.kind, notice.classified_kind) == (EventKind.BUSINESS, EventKind.PIVOT)
        transaction = await log.get_transaction("c-old")
        assert transaction is not None
        assert (transaction.status, transaction.ended_at is not None) == (
            "partially_committed",
            True,
        )
        status = await status_from_log(log, "c-old")
        assert status is not None
        assert status.participants == ["orders", "payments"]  # the notice is not a participant
        assert status.pivots == [{"participant": "payments"}]


class TestOldTrackerRecords:
    @pytest.fixture(params=["memory", "sqlite"])
    async def storage(self, request, tmp_path):
        if request.param == "memory":
            yield InMemorySagaStorage()
            return
        async with SQLiteSagaStorage(str(tmp_path / "sagas.db")) as store:
            yield store

    @pytest.mark.parametrize(
        ("before_260", "status"), [(True, "rolled_back"), (False, "partially_committed")]
    )
    async def test_a_tracker_record_reads_with_its_status(self, storage, before_260, status):
        await save_tracker_record(storage, old_tracker_record("t-9", before_260=before_260))
        with tenant_scope("default"):
            loaded = await load_status(storage, "t-9")
        assert loaded is not None
        assert loaded.status == status
        assert loaded.ended_at is not None  # derived from its events when not stored

    @pytest.mark.parametrize(
        ("before_260", "status"), [(True, "rolled_back"), (False, "partially_committed")]
    )
    async def test_migrate_copies_it_with_its_status(self, before_260, status):
        storage, log = InMemorySagaStorage(), InMemorySagaLogStore()
        await save_tracker_record(storage, old_tracker_record("t-9", before_260=before_260))
        await migrate.unify(storage, log, {})
        transaction = await log.get_transaction("t-9")
        assert transaction is not None
        assert (transaction.status, transaction.ended_at is not None) == (status, True)
        tracked = await status_from_log(log, "t-9")
        assert tracked is not None
        assert tracked.status == status
        notices = [e for e in await log.events("t-9") if e.is_pivot_notice]
        assert len(notices) == (0 if before_260 else 1)


class TestTheMigrateException:
    """The classic record says ``partially_committed`` (``forward_recovery``); the copied
    stream ends ``SagaRolledBack`` (``SagaFailed``). ``migrate`` keeps both as they are."""

    @pytest.mark.parametrize("outcome", sorted(MIGRATED))
    async def test_the_row_and_the_stream_disagree(self, outcome):
        storage, log = InMemorySagaStorage(), InMemorySagaLogStore()
        tables = await migrate_exception(storage, outcome)
        report = await migrate.unify(storage, log, tables)
        assert report.counts["orchestrated transactions"] == 1
        assert report.counts["event streams"] == 1
        classic, last, old_status = MIGRATED[outcome]
        row, projected, types = await reading(log, "p-1")
        assert row == classic.value  # from the classic record
        assert projected == old_status  # from the old events, copied as they are
        assert types[-1] == last
        assert not {"SagaPartiallyCommitted", "SagaStoppedForRecovery"} & set(types)


class TestASqliteFileFrom260:
    async def test_it_opens_reads_its_old_rows_and_takes_new_ones(self, tmp_path, monkeypatch):
        path = await old_sqlite_file(tmp_path)
        with closing(sqlite3.connect(path)) as conn:
            columns = [r[1] for r in conn.execute("PRAGMA table_info(saga_log_event)")]
        assert "recorded_at" not in columns
        log = SQLiteSagaLogStore(path)
        try:
            assert (await reading(log, "o-partial"))[:2] == ("rolled_back", "rolled_back")
            assert (await reading(log, "o-stopped"))[:2] == ("failed", "failed")
            old = await log.events("c-old")
            assert {e.recorded_at for e in old} == {None}  # unknown, not the upgrade's time
            assert [e.kind for e in old if e.is_pivot_notice] == [EventKind.BUSINESS]
            # The new writers, on the same file: the outcomes and the pivot kind.
            for saga_id, answers in (("n-partial", None), ("n-stopped", [_MANUAL])):
                with pytest.raises(SagaFailedError):
                    await order(log, answers).run({"order": 1}, saga_id=saga_id)
            monkeypatch.setattr(_model, "PIVOT_NOTICE_KIND", EventKind.PIVOT)
            assert await Run(Shop(fails="ship"), saga_log=log).go() == "partially_committed"
            assert (await reading(log, "n-partial"))[:2] == ("partially_committed",) * 2
            assert (await reading(log, "n-stopped"))[:2] == ("forward_recovery",) * 2
            notices = [e for e in await log.events("t-1") if e.is_pivot_notice]
            assert {e.kind for e in notices} == {EventKind.PIVOT}
            assert all(e.recorded_at is not None for e in notices)
        finally:
            await log.close()


_MANUAL = RecoveryAction.MANUAL_INTERVENTION
