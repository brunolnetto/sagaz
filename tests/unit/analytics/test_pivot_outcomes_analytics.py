"""The two pivot outcomes in the reports, embedded and lakehouse alike (#722).

The contract is docs/reference/saga-lifecycle.md, "Reports": every flow summary counts
``partially_committed`` and ``forward_recovery`` under the same names, the compensation
rate leaves ``forward_recovery`` out, and reports leave the pivot notice out of the
business events and of the steps.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from sagaz import RecoveryAction, Saga, SagaFailedError, action, compensate

pa = pytest.importorskip("pyarrow")
duckdb = pytest.importorskip("duckdb")
pytest.importorskip("sqldim")
pytest.importorskip("pyiceberg")
pytest.importorskip("prometheus_client")

from prometheus_client import CollectorRegistry, generate_latest  # noqa: E402

from sagaz.analytics import SagaAnalyticsPipeline, SagaQueries  # noqa: E402
from sagaz.analytics._choreography import FINISHED, choreography_rows  # noqa: E402
from sagaz.analytics.sources import read_saga_log  # noqa: E402
from sagaz.core.config import SagaConfig  # noqa: E402
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage  # noqa: E402
from sagaz.core.storage.saga_log import (  # noqa: E402
    Activity,
    Coordination,
    EventKind,
    InMemorySagaLogStore,
    LogEvent,
    LogWrite,
    StatusChange,
    Transaction,
    _model,
)
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore  # noqa: E402
from sagaz.core.tenant import system_scope  # noqa: E402
from sagaz.integrations import flink_sql  # noqa: E402
from sagaz.integrations.fluss import _arrow_schema  # noqa: E402
from sagaz.integrations.iceberg_metrics import IcebergFlowCollector, flow_summary  # noqa: E402
from tests.unit.analytics.test_unified_analytics import reports  # noqa: E402
from tests.unit.core.test_pivot_lifecycle_recording import order  # noqa: E402
from tests.unit.core.test_unified_orchestration import order_saga  # noqa: E402
from tests.unit.test_choreography_pivot import Run, Shop  # noqa: E402
from tests.unit.test_choreography_unified import shop  # noqa: E402
from tests.unit.test_iceberg_metrics import exported  # noqa: E402

#: The status columns of every flow summary, in order (saga-lifecycle.md, "Status columns").
STATUS_COLUMNS = [
    "transactions",
    "completed",
    "rolled_back",
    "compensated",
    "partially_committed",
    "forward_recovery",
    "failed",
    "in_flight",
    "compensation_rate_pct",
    "p50_duration_ms",
    "p95_duration_ms",
]


async def _fails(saga, saga_id: str, data: dict) -> None:
    with pytest.raises(SagaFailedError):
        await saga.run(data, saga_id=saga_id)


async def fill(log) -> None:
    """Each outcome once per style: five orchestrated sagas, three choreographed."""
    await order_saga(log).run({"order_id": "o-1"}, saga_id="completed")
    await _fails(order_saga(log, fail_charge=True), "rolled-back", {"order_id": "o-2"})
    await _fails(
        order_saga(log, fail_charge=True, fail_release=True), "failed", {"order_id": "o-3"}
    )
    await _fails(order(log), "partial", {"order": 4})
    await _fails(order(log, [RecoveryAction.MANUAL_INTERVENTION]), "stopped", {"order": 5})
    await Run(Shop(fails="ship"), saga_log=log).go()  # partially committed
    service, orders, _ = shop(log)
    async with service:
        for amount in (40, 500):  # completed, rolled back
            await orders.begin("order.created", {"order_id": "c", "amount": amount})
        await service.settle()


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    store = (
        InMemorySagaLogStore()
        if request.param == "memory"
        else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    )
    await fill(store)
    yield store
    await store.close()


def _by_flow(rows: list[dict]) -> dict[tuple[str, str], dict]:
    return {(r["coordination"], r["flow"]): r for r in rows}


def _counts(rows: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if "duration" not in k} for r in rows]


def run_flink_sql(table) -> list[dict]:
    """The Flink SQL flow summary, run in DuckDB: the same SQL bar two dialect words."""
    sql = flink_sql.report("flow-summary", "log").replace("`", '"')
    sql = sql.replace("JSON_VALUE(", "json_extract_string(")
    conn = duckdb.connect()
    try:
        conn.register("log", table)
        cursor = conn.execute(sql)
        names = [d[0] for d in cursor.description]
        return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]
    finally:
        conn.close()


async def lakehouse_table(log):
    return pa.Table.from_pylist(await exported(log), schema=_arrow_schema())


class TestEmbedded:
    async def test_the_flow_summary_counts_each_outcome(self, log):
        (rows,) = (await reports(log, "FLOW_SUMMARY")).values()
        assert list(rows[0]) == ["coordination", "flow", *STATUS_COLUMNS]
        flows = _by_flow(rows)
        orchestrated = flows[("orchestrated", "order")]
        assert {k: orchestrated[k] for k in STATUS_COLUMNS[:8]} == {
            "transactions": 5,
            "completed": 1,
            "rolled_back": 1,
            "compensated": 1,
            "partially_committed": 1,
            "forward_recovery": 1,
            "failed": 1,
            "in_flight": 0,
        }
        # 3 of the 4 that ended did not complete; forward_recovery is in neither part.
        assert orchestrated["compensation_rate_pct"] == pytest.approx(75.0)
        choreographed = flows[("choreographed", "order.created")]
        assert {k: choreographed[k] for k in STATUS_COLUMNS[:8]} == {
            "transactions": 3,
            "completed": 1,
            "rolled_back": 1,
            "compensated": 1,
            "partially_committed": 1,
            "forward_recovery": 0,  # no forward recovery in a choreography (#665)
            "failed": 0,
            "in_flight": 0,
        }
        assert choreographed["compensation_rate_pct"] == pytest.approx(66.67)

    async def test_the_choreography_summary_counts_a_partial_commit(self, log):
        (rows,) = (await reports(log, "CHOREOGRAPHY_SUMMARY")).values()
        (row,) = rows
        assert list(row) == ["flow", *STATUS_COLUMNS, "avg_participants"]
        assert (row["partially_committed"], row["forward_recovery"]) == (1, 0)
        assert row["p50_duration_ms"] is not None  # a partial commit ended: it has one

    async def test_the_saga_summary_has_both_columns(self, log):
        (rows,) = (await reports(log, "SAGA_SUMMARY")).values()
        (row,) = rows
        assert (row["total_sagas"], row["completed"], row["compensated"]) == (5, 1, 1)
        assert (row["partially_committed"], row["forward_recovery"]) == (1, 1)

    async def test_a_partial_commit_ends_its_lifecycle_and_a_stop_does_not(self, log):
        pipeline = SagaAnalyticsPipeline(log)
        with pipeline:
            with system_scope():
                await pipeline.run()
            milestones = pipeline.query(SagaQueries.SAGA_LIFECYCLE_MILESTONES)
            lifecycle = pipeline.query(
                "SELECT saga_id, partially_committed_at, rolled_back_at FROM fact_saga_lifecycle"
            )
        ended = {r["saga_id"]: r["ended_at"] for r in milestones}
        assert ended["partial"] is not None
        assert ended["stopped"] is None  # open: it waits for a person
        marks = {r["saga_id"]: r for r in lifecycle}
        assert marks["partial"]["partially_committed_at"] == ended["partial"]
        assert marks["partial"]["rolled_back_at"] is None
        assert marks["rolled-back"]["partially_committed_at"] is None


class TestLakehouseParity:
    async def test_iceberg_and_flink_sql_equal_the_embedded_summary(self, log):
        table = await lakehouse_table(log)
        (embedded,) = (await reports(log, "FLOW_SUMMARY")).values()
        for lakehouse in (flow_summary(table), run_flink_sql(table)):
            assert _counts(lakehouse) == _counts(embedded)
            for row, reference in zip(lakehouse, embedded, strict=True):
                for column in ("p50_duration_ms", "p95_duration_ms"):
                    assert row[column] == pytest.approx(reference[column], abs=1.0)

    async def test_the_metrics_have_both_series(self, log):
        table = await lakehouse_table(log)

        class Source:
            def read(self):
                return table

        registry = CollectorRegistry()
        registry.register(IcebergFlowCollector(Source()))  # type: ignore[arg-type]
        text = generate_latest(registry).decode()
        for flow, status, value in (
            ('coordination="orchestrated",flow="order"', "partially_committed", 1),
            ('coordination="orchestrated",flow="order"', "forward_recovery", 1),
            ('coordination="choreographed",flow="order.created"', "partially_committed", 1),
            ('coordination="choreographed",flow="order.created"', "forward_recovery", 0),
        ):
            assert f'sagaz_flow_transactions{{{flow},status="{status}"}} {value}.0' in text
        assert (
            'sagaz_flow_compensation_rate_percent{coordination="orchestrated",flow="order"} 75.0'
            in text
        )


class TestThePivotNotice:
    @pytest.fixture(params=["business", "pivot"])
    async def notice_log(self, request, monkeypatch):
        """A choreography whose notice is stored as ``business`` (before the writers switch)
        or as ``pivot`` (after)."""
        if request.param == "pivot":
            monkeypatch.setattr(_model, "PIVOT_NOTICE_KIND", EventKind.PIVOT)
        store = InMemorySagaLogStore()
        await Run(Shop(fails="ship"), saga_log=store).go()
        kinds = {e.kind for e in await store.events("t-1") if e.is_pivot_notice}
        assert kinds == {request.param}
        yield store
        await store.close()

    async def test_it_is_not_a_business_event(self, notice_log):
        pipeline = SagaAnalyticsPipeline(notice_log)
        with pipeline:
            with system_scope():
                await pipeline.run()
            kinds = pipeline.query(
                "SELECT event_type, kind FROM fact_choreography_event"
                " WHERE event_type = 'choreography.pivoted'"
            )
            participants = pipeline.query(SagaQueries.CHOREOGRAPHY_PARTICIPANTS)
            hops = pipeline.query(SagaQueries.CHOREOGRAPHY_HOP_LATENCY)
            (summary,) = pipeline.query(SagaQueries.CHOREOGRAPHY_SUMMARY)
        assert kinds == [{"event_type": "choreography.pivoted", "kind": "pivot"}]
        emitted = {r["participant"]: r["events_emitted"] for r in participants}
        assert emitted["payments"] == 1  # payment.captured, not the notice
        assert "choreography.pivoted" not in {r["event_type"] for r in hops}
        assert summary["partially_committed"] == 1

    async def test_its_activity_is_not_a_step(self):
        log = InMemorySagaLogStore()
        tid = "o-1"
        await log.write(
            LogWrite(
                transaction=Transaction(
                    tid, "order", coordination=Coordination.ORCHESTRATED, status="executing"
                ),
                events=[LogEvent(tid, "SagaStarted", EventKind.LIFECYCLE)],
                activities=[
                    Activity(tid, "a-1", "orders", "reserve", status="completed"),
                    Activity(tid, "a-2", "orders", "choreography.pivoted", status="completed"),
                    Activity(tid, "a-3", "orders", "__transaction__", status="completed"),
                ],
            )
        )
        with system_scope():
            _sagas, steps, _choreography = await read_saga_log(log)
        assert [s["step_name"] for s in steps] == ["reserve"]


class TestOldData:
    def test_a_tracker_record_partially_committed_has_an_end_and_a_duration(self):
        assert "partially_committed" in FINISHED
        record = {
            "saga_id": "t-1",
            "saga_name": "choreography",
            "context": {
                "status": "partially_committed",
                "events": [
                    {"event_id": "e1", "event_type": "order.created", "at": "2026-01-01T00:00:00"},
                    {
                        "event_id": "e2",
                        "event_type": "choreography.pivoted",
                        "source": "payments",
                        "causation_id": "e1",
                        "at": "2026-01-01T00:00:02",
                    },
                ],
            },
        }
        transaction, events, _ = choreography_rows(record)
        assert transaction["status"] == "partially_committed"
        assert transaction["duration_ms"] == 2000.0
        assert [e["kind"] for e in events] == ["business", "pivot"]

    async def test_a_saga_failed_after_a_pivot_before_720_keeps_its_old_status(self):
        """It was recorded ``SagaRolledBack`` / ``rolled_back``: every engine says so."""
        log = InMemorySagaLogStore()
        tid = "old"
        await log.write(
            LogWrite(
                transaction=Transaction(
                    tid, "order", coordination=Coordination.ORCHESTRATED, status="executing"
                ),
                events=[LogEvent(tid, "SagaStarted", EventKind.LIFECYCLE)],
            )
        )
        await log.write(
            LogWrite(
                status=StatusChange(tid, "rolled_back", 1, ended_at=datetime.now(UTC)),
                events=[
                    LogEvent(tid, "CompensationStarted", EventKind.LIFECYCLE),
                    LogEvent(tid, "SagaRolledBack", EventKind.LIFECYCLE),
                ],
            )
        )
        table = await lakehouse_table(log)
        (embedded,) = (await reports(log, "FLOW_SUMMARY")).values()
        for rows in (embedded, flow_summary(table), run_flink_sql(table)):
            (row,) = rows
            assert (row["rolled_back"], row["partially_committed"]) == (1, 0)

    async def test_the_classic_storage_had_the_statuses_all_along(self):
        class Order(Saga):
            saga_name = "classic"

            @action("charge", pivot=True)
            async def charge(self, ctx):
                return {}

            @action("ship", depends_on=["charge"])
            async def ship(self, ctx):
                msg = "no truck"
                raise RuntimeError(msg)

            @compensate("ship")
            async def unship(self, ctx):
                pass

        storage = InMemorySagaStorage()
        config = SagaConfig(storage=storage, metrics=False, logging=False, default_max_retries=0)
        with pytest.raises(SagaFailedError):
            await Order(config=config).run({})
        with SagaAnalyticsPipeline(storage) as pipeline:
            await pipeline.run()
            (row,) = pipeline.query(SagaQueries.FLOW_SUMMARY)
        assert (row["partially_committed"], row["compensation_rate_pct"]) == (1, 100.0)
        assert row["p50_duration_ms"] is not None

    def test_a_lifecycle_table_created_before_722_gets_the_column(self, tmp_path):
        path = str(tmp_path / "old.duckdb")
        conn = duckdb.connect(path)
        conn.execute(
            "CREATE TABLE fact_saga_lifecycle (saga_id TEXT PRIMARY KEY, created_at TIMESTAMP,"
            " started_at TIMESTAMP, completed_at TIMESTAMP, rolled_back_at TIMESTAMP,"
            " total_duration_ms DOUBLE DEFAULT 0.0, step_count INTEGER DEFAULT 0,"
            " compensation_count INTEGER DEFAULT 0)"
        )
        conn.close()
        with SagaAnalyticsPipeline(duckdb_path=path) as pipeline:
            pipeline.load_from_records(
                [
                    {
                        "saga_id": "s-1",
                        "saga_name": "order",
                        "status": "partially_committed",
                        "created_at": None,
                        "updated_at": None,
                    }
                ],
                [],
            )
            (row,) = pipeline.query(SagaQueries.FLOW_SUMMARY)
        assert row["partially_committed"] == 1
