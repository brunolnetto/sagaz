"""SagaAnalyticsPipeline(saga_log).run(): transactions of the saga log → Gold layer.

3.0 removed the 2.x saga storage source: a storage is refused, naming the saga log.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

from sagaz.core.exceptions import SagaFailedError

pytest.importorskip("duckdb")
pytest.importorskip("sqldim")

from sagaz import Saga, action, compensate  # noqa: E402
from sagaz.analytics import SagaAnalyticsPipeline, SagaQueries  # noqa: E402
from sagaz.analytics.sources import read_saga_log  # noqa: E402
from sagaz.core.config import SagaConfig  # noqa: E402
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage  # noqa: E402
from sagaz.core.storage.saga_log import InMemorySagaLogStore  # noqa: E402
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore  # noqa: E402


class Checkout(Saga):
    saga_name = "checkout"

    @action("reserve")
    async def reserve(self, ctx):
        return {"reserved": True}

    @compensate("reserve")
    async def release(self, ctx):
        return None

    @action("charge", depends_on=["reserve"])
    async def charge(self, ctx):
        if ctx.get("declined"):
            msg = "card declined"
            raise RuntimeError(msg)
        return {"charged": True}


async def _checkout(log, saga_id: str, *, declined: bool = False) -> None:
    saga = Checkout(config=SagaConfig(saga_log=log))
    if not declined:
        await saga.run({"order": saga_id}, saga_id=saga_id)
        return
    with pytest.raises(SagaFailedError):
        await saga.run({"order": saga_id, "declined": True}, saga_id=saga_id)


async def _run_checkouts(log) -> None:
    await _checkout(log, "c-1")
    await _checkout(log, "c-2")
    await _checkout(log, "c-3", declined=True)


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    store = (
        InMemorySagaLogStore()
        if request.param == "memory"
        else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    )
    yield store
    await store.close()


class TestRunFromTheLog:
    async def test_real_runs_reach_the_gold_layer(self, log):
        await _run_checkouts(log)

        with SagaAnalyticsPipeline(log) as pipeline:
            stats = await pipeline.run()
            summary = pipeline.query(SagaQueries.SAGA_SUMMARY)
            latency = {r["step_name"]: r for r in pipeline.query(SagaQueries.STEP_LATENCY)}
            compensations = pipeline.query(SagaQueries.COMPENSATION_EVENTS)

        assert stats.ok, stats.quality_errors
        assert (stats.sagas_loaded, stats.facts_loaded) == (3, 6)
        assert summary[0]["total_sagas"] == 3
        assert summary[0]["completed"] == 2
        assert summary[0]["compensated"] == 1
        assert latency["charge"]["error_rate_pct"] == pytest.approx(100 / 3, abs=0.01)
        assert latency["reserve"]["p95_ms"] is not None
        assert compensations[0]["step_name"] == "reserve"

    async def test_run_refreshes_instead_of_duplicating(self, log):
        await _run_checkouts(log)
        with SagaAnalyticsPipeline(log) as pipeline:
            await pipeline.run()
            await _checkout(log, "c-4")
            stats = await pipeline.run()
            total = pipeline.query("SELECT COUNT(*) AS n FROM fact_execution")[0]["n"]

        assert stats.sagas_loaded == 4
        assert total == 8


class TestRunErrors:
    async def test_run_without_a_saga_log_explains_how_to_fix_it(self):
        with SagaAnalyticsPipeline() as pipeline, pytest.raises(ValueError, match="saga log"):
            await pipeline.run()

    @pytest.mark.parametrize(
        "storage",
        [InMemorySagaStorage(), SimpleNamespace(saga=InMemorySagaStorage())],
        ids=["saga storage", "storage manager"],
    )
    def test_a_saga_storage_is_refused_naming_the_saga_log(self, storage):
        """3.0: a saga storage holds no saga runs (docs/releases/migrating-to-3.0.md)."""
        with pytest.raises(TypeError, match="SagaLogStore") as refused:
            SagaAnalyticsPipeline(storage)
        assert "migrating-to-3.0.md" in str(refused.value)
        assert "sagaz migrate unify" in str(refused.value)

    def test_another_object_is_rejected(self):
        with pytest.raises(TypeError, match="reads a SagaLogStore, not object"):
            SagaAnalyticsPipeline(object())


class TestBronzeExtraction:
    async def test_log_activities_become_step_records(self, log):
        await _checkout(log, "c-3", declined=True)

        (saga,), steps, choreography = await read_saga_log(log)

        assert (saga["saga_id"], saga["saga_name"], saga["status"]) == (
            "c-3",
            "checkout",
            "rolled_back",
        )
        assert saga["created_at"].tzinfo is None
        assert saga["updated_at"] >= saga["created_at"]
        assert choreography == []
        by_step = {step["step_name"]: step for step in steps}
        assert set(by_step) == {"reserve", "charge"}
        assert set(by_step["reserve"]) == {
            "saga_id",
            "saga_name",
            "step_name",
            "action",
            "outcome",
            "duration_ms",
            "attempt",
            "executed_at",
        }
        assert (by_step["reserve"]["outcome"], by_step["charge"]["outcome"]) == (
            "compensated",
            "failed",
        )
        assert by_step["reserve"]["attempt"] == 1
        assert by_step["reserve"]["duration_ms"] is not None
        assert isinstance(by_step["charge"]["executed_at"], datetime)
        assert by_step["charge"]["executed_at"].tzinfo is None


def _saga(saga_id, status="completed"):
    return {"saga_id": saga_id, "saga_name": "Synthetic", "status": status}


def _step(saga_id, duration_ms, outcome="completed"):
    return {
        "saga_id": saga_id,
        "saga_name": "Synthetic",
        "step_name": "work",
        "outcome": outcome,
        "duration_ms": duration_ms,
    }


class TestGoldCorrectness:
    def test_p95_matches_linear_interpolation_on_synthetic_data(self):
        # Durations 1..100 ms: PERCENTILE_CONT(0.95) = 95 + 0.05 * (96 - 95) = 95.05.
        sagas = [_saga(f"s{i}") for i in range(1, 101)]
        steps = [_step(f"s{i}", float(i)) for i in range(1, 101)]
        with SagaAnalyticsPipeline() as pipeline:
            pipeline.load_from_records(sagas, steps)
            row = pipeline.query(SagaQueries.STEP_LATENCY)[0]

        assert row["executions"] == 100
        assert row["p50_ms"] == pytest.approx(50.5)
        assert row["p95_ms"] == pytest.approx(95.05)
        assert row["p99_ms"] == pytest.approx(99.01)

    def test_unknown_duration_does_not_drag_percentiles_down(self):
        sagas = [_saga("a"), _saga("b"), _saga("c")]
        steps = [_step("a", 100.0), _step("b", 100.0), _step("c", None)]
        with SagaAnalyticsPipeline() as pipeline:
            pipeline.load_from_records(sagas, steps)
            row = pipeline.query(SagaQueries.STEP_LATENCY)[0]

        assert row["p50_ms"] == pytest.approx(100.0)


class TestQualityGates:
    def test_unknown_saga_status_is_rejected(self):
        with SagaAnalyticsPipeline() as pipeline:
            stats = pipeline.load_from_records([_saga("s1", status="exploded")], [])

        assert stats.sagas_loaded == 0
        assert "unknown status 'exploded'" in stats.quality_errors[0]

    def test_unknown_step_outcome_is_rejected(self):
        with SagaAnalyticsPipeline() as pipeline:
            stats = pipeline.load_from_records([_saga("s1")], [_step("s1", 5.0, "teleported")])

        assert stats.facts_loaded == 0
        assert "unknown outcome 'teleported'" in stats.quality_errors[0]

    def test_status_case_is_normalised_before_the_gate(self):
        with SagaAnalyticsPipeline() as pipeline:
            stats = pipeline.load_from_records(
                [_saga("s1", status="ROLLED_BACK")], [_step("s1", 1.0, "Success")]
            )

        assert stats.ok, stats.quality_errors
