"""The saga lifecycle contract on PostgreSQL: transitions and an upgrade end to end (#723).

docs/reference/saga-lifecycle.md. The transition tables run on the PostgreSQL log as
they do on memory and SQLite (tests/unit/core/test_pivot_lifecycle_transitions.py and
tests/unit/test_choreography_lifecycle_transitions.py). The upgrade: a log with the
CHECK a release before #720 created and the rows it wrote, migrated by
``apply_schema``, then written by the new writers; the old rows read as written, and
the embedded, Iceberg and Flink SQL summaries agree on the whole log. Each test runs in
a database of its own (the fixture of test_pivot_lifecycle_postgresql.py).
"""

from __future__ import annotations

import pytest

from sagaz.core.storage.saga_log import EventKind
from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
from tests.integration.test_pivot_lifecycle_postgresql import (
    OLD_CHECK,
    allows_pivot,
    database_url,  # noqa: F401 - the fixture
    kind_checks,
    opened,
    sql,
)
from tests.unit.core._pre_720_rows import old_choreography, old_orchestrated
from tests.unit.core.test_pivot_lifecycle_transitions import RECORDED, check_reached, drive
from tests.unit.test_choreography_lifecycle_transitions import (
    FACTS,
    PATHS,
    ROWS,
    Recorder,
    check_row,
)

asyncpg = pytest.importorskip("asyncpg")

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="postgres")]


class TestTransitions:
    async def test_every_orchestrated_transition(self, database_url):  # noqa: F811
        log = await opened(database_url)
        try:
            for n, row in enumerate(RECORDED):
                transaction, projection = await drive(log, row, f"s-{n}")
                check_reached(row, transaction, projection)
        finally:
            await log.close()

    async def test_every_choreographed_transition(self, database_url):  # noqa: F811
        log = await opened(database_url)
        try:
            for n, row in enumerate(ROWS):
                recorder = Recorder(log, f"t-{n}")
                await recorder.see(PATHS[row["From"]])
                await recorder.see(FACTS[row["Fact"]])
                previous = None if row["From"] == "(none)" else row["From"]
                await check_row(recorder, row["To"], previous)
        finally:
            await log.close()


async def make_old_with_rows(url: str) -> None:
    """A log as a release before #720 left it: the old CHECK, and the rows it wrote."""
    store = await opened(url)
    await store.close()
    await sql(
        url,
        "ALTER TABLE saga_log_event DROP CONSTRAINT saga_log_event_kind_check",
        f"ALTER TABLE saga_log_event ADD CONSTRAINT saga_log_event_kind_check {OLD_CHECK}",
    )
    store = await opened(url)  # the DDL's version is current: it does not run
    try:
        await old_orchestrated(store, "o-partial", "partial")
        await old_orchestrated(store, "o-stopped", "stopped")
        await old_choreography(store)
    finally:
        await store.close()
    await sql(url, "DELETE FROM sagaz_schema_version WHERE component = 'saga_log'")


async def status(log: PostgreSQLSagaLogStore, tid: str) -> str:
    transaction = await log.get_transaction(tid)
    assert transaction is not None
    return transaction.status


class TestUpgrade:
    async def test_old_rows_read_and_new_writers_follow(self, database_url, monkeypatch):  # noqa: F811
        pytest.importorskip("duckdb")
        pytest.importorskip("sqldim")
        pytest.importorskip("pyiceberg")
        from tests.unit.analytics.test_pivot_lifecycle_parity import new_rows, summaries
        from tests.unit.analytics.test_pivot_outcomes_analytics import _by_flow, _counts

        await make_old_with_rows(database_url)
        log = await opened(database_url)  # migrates
        try:
            assert allows_pivot(await kind_checks(database_url))
            assert await status(log, "o-partial") == "rolled_back"
            assert await status(log, "o-stopped") == "failed"
            (notice,) = [e for e in await log.events("c-old") if e.is_pivot_notice]
            assert notice.kind == EventKind.BUSINESS  # not rewritten
            await new_rows(log, monkeypatch)  # writes the pivot kind the CHECK now allows
            assert await status(log, "n-partial") == "partially_committed"
            assert await status(log, "n-stopped") == "forward_recovery"
            (notice,) = [e for e in await log.events("t-1") if e.is_pivot_notice]
            assert notice.kind == EventKind.PIVOT
            embedded, iceberg, flink = await summaries(log)
        finally:
            await log.close()
        assert _counts(iceberg) == _counts(flink) == _counts(embedded)
        orchestrated = _by_flow(embedded)[("orchestrated", "order")]
        assert [orchestrated[k] for k in ("rolled_back", "partially_committed")] == [1, 1]
        assert [orchestrated[k] for k in ("forward_recovery", "failed")] == [1, 1]
        assert _by_flow(embedded)[("choreographed", "order.created")]["partially_committed"] == 2
