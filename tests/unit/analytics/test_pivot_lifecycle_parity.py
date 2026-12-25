"""Embedded and lakehouse reports agree on an upgraded log, old rows and new (#723).

docs/reference/saga-lifecycle.md, "Compatibility", and lifecycle-reports.md: a log that holds
rows written before #720 and rows written after it gives the same flow summary in the
embedded pipeline (DuckDB), the Iceberg summary and the Flink SQL summary. Old rows
count as they were written, new ones under the new statuses. The one exception is a
saga ``migrate`` copied from a classic record and an old event stream: the embedded
report reads the row, the lakehouse the events.
"""

from __future__ import annotations

import pytest

from sagaz import RecoveryAction, SagaFailedError

pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")
pytest.importorskip("sqldim")
pytest.importorskip("pyiceberg")

from sagaz.analytics import SagaAnalyticsPipeline, SagaQueries  # noqa: E402
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage  # noqa: E402
from sagaz.core.storage.saga_log import (  # noqa: E402
    EventKind,
    InMemorySagaLogStore,
    _model,
    migrate,
)
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore  # noqa: E402
from sagaz.core.tenant import system_scope  # noqa: E402
from sagaz.integrations.iceberg_metrics import flow_summary  # noqa: E402
from tests.unit.analytics.test_pivot_outcomes_analytics import (  # noqa: E402
    _by_flow,
    _counts,
    lakehouse_table,
    run_flink_sql,
)
from tests.unit.analytics.test_unified_analytics import reports  # noqa: E402
from tests.unit.core._pre_720_rows import (  # noqa: E402
    MIGRATED,
    migrate_exception,
    old_choreography,
    old_orchestrated,
    old_sqlite_file,
    old_tracker_record,
    save_tracker_record,
)
from tests.unit.core.test_pivot_lifecycle_recording import order  # noqa: E402
from tests.unit.test_choreography_pivot import Run, Shop  # noqa: E402


async def new_rows(log, monkeypatch) -> None:
    """What the upgraded writers add: both outcomes, and a notice of kind ``pivot``."""
    for saga_id, answers in (("n-partial", None), ("n-stopped", [_MANUAL])):
        with pytest.raises(SagaFailedError):
            await order(log, answers).run({"order": 1}, saga_id=saga_id)
    monkeypatch.setattr(_model, "PIVOT_NOTICE_KIND", EventKind.PIVOT)
    await Run(Shop(fails="ship"), saga_log=log).go()


@pytest.fixture(params=["memory", "sqlite", "sqlite-2.6.0-file"])
async def upgraded(request, tmp_path, monkeypatch):
    """A log with the old rows of each kind, then the new ones."""
    if request.param == "sqlite-2.6.0-file":
        log = SQLiteSagaLogStore(await old_sqlite_file(tmp_path))
    else:
        log = (
            InMemorySagaLogStore()
            if request.param == "memory"
            else SQLiteSagaLogStore(str(tmp_path / "log.db"))
        )
        await old_orchestrated(log, "o-partial", "partial")
        await old_orchestrated(log, "o-stopped", "stopped")
        await old_choreography(log)
    await new_rows(log, monkeypatch)
    yield log
    await log.close()


async def summaries(log) -> tuple[list[dict], list[dict], list[dict]]:
    """The flow summary: embedded, Iceberg and Flink SQL."""
    table = await lakehouse_table(log)
    (embedded,) = (await reports(log, "FLOW_SUMMARY")).values()
    return embedded, flow_summary(table), run_flink_sql(table)


def statuses(row: dict) -> dict:
    names = ("completed", "rolled_back", "partially_committed", "forward_recovery", "failed")
    return {name: row[name] for name in names}


class TestAnUpgradedLog:
    async def test_every_engine_gives_the_same_summary(self, upgraded):
        embedded, iceberg, flink = await summaries(upgraded)
        assert _counts(iceberg) == _counts(embedded)
        assert _counts(flink) == _counts(embedded)
        for lakehouse in (iceberg, flink):
            for row, reference in zip(lakehouse, embedded, strict=True):
                for column in ("p50_duration_ms", "p95_duration_ms"):
                    assert row[column] == pytest.approx(reference[column], abs=1.0)

    async def test_old_rows_count_as_written_and_new_ones_under_the_new_statuses(self, upgraded):
        embedded, _iceberg, _flink = await summaries(upgraded)
        flows = _by_flow(embedded)
        assert statuses(flows[("orchestrated", "order")]) == {
            "completed": 0,
            "rolled_back": 1,  # o-partial, recorded SagaRolledBack before #720
            "partially_committed": 1,  # n-partial
            "forward_recovery": 1,  # n-stopped
            "failed": 1,  # o-stopped, recorded SagaFailed before #720
        }
        choreographed = flows[("choreographed", "order.created")]
        assert choreographed["partially_committed"] == 2  # c-old and t-1: always recorded

    async def test_neither_notice_is_a_business_event(self, upgraded):
        pipeline = SagaAnalyticsPipeline(upgraded)
        with pipeline:
            with system_scope():
                await pipeline.run()
            kinds = pipeline.query(
                "SELECT correlation_id, kind FROM fact_choreography_event"
                " WHERE event_type = 'choreography.pivoted' ORDER BY correlation_id"
            )
            participants = pipeline.query(SagaQueries.CHOREOGRAPHY_PARTICIPANTS)
        assert [(r["correlation_id"], r["kind"]) for r in kinds] == [
            ("c-old", "pivot"),  # stored business, classified by the read rule
            ("t-1", "pivot"),
        ]
        emitted = {r["participant"]: r["events_emitted"] for r in participants}
        assert emitted["payments"] == 2  # payment.captured (c-old) and payment.charged (t-1)


class TestMigratedRows:
    async def test_old_tracker_records_agree_everywhere(self):
        storage, log = InMemorySagaStorage(), InMemorySagaLogStore()
        await save_tracker_record(storage, old_tracker_record("t-old", before_260=True))
        await save_tracker_record(storage, old_tracker_record("t-new", before_260=False))
        await migrate.unify(storage, log, {})
        embedded, iceberg, flink = await summaries(log)
        assert _counts(iceberg) == _counts(flink) == _counts(embedded)
        (row,) = embedded
        assert (row["rolled_back"], row["partially_committed"]) == (1, 1)

    @pytest.mark.parametrize("outcome", sorted(MIGRATED))
    async def test_the_migrate_exception(self, outcome):
        """The one parity exception: the embedded report reads the classic record's
        status from the row, the lakehouse the copied events (SagaRolledBack, SagaFailed)."""
        storage, log = InMemorySagaStorage(), InMemorySagaLogStore()
        await migrate.unify(storage, log, await migrate_exception(storage, outcome))
        embedded, iceberg, flink = await summaries(log)
        ((row,), (lake_iceberg,), (lake_flink,)) = embedded, iceberg, flink
        classic, _last, old_status = MIGRATED[outcome]
        assert statuses(lake_iceberg) == statuses(lake_flink)
        assert lake_iceberg[old_status] == 1
        assert statuses(row) == {**statuses(lake_iceberg), old_status: 0, classic.value: 1}


_MANUAL = RecoveryAction.MANUAL_INTERVENTION
