"""A resumed or resolved saga reads the same in every report (#873).

docs/reference/saga-lifecycle.md, "Forward recovery: resume and resolve": ``SagaResumed``
moves a saga from ``forward_recovery`` to ``executing``, ``SagaResolved`` to its
``resolution`` (``completed`` or ``partially_committed``), and only from
``forward_recovery``. ``SagaSummaryProjection``, the embedded flow summary, the Iceberg
summary and the Flink SQL summary agree on it.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from sagaz import RecoveryAction, SagaFailedError
from sagaz.core.events import (
    SagaCompleted,
    SagaEvent,
    SagaResolved,
    SagaResumed,
    SagaRolledBack,
    SagaStarted,
    SagaStoppedForRecovery,
)
from sagaz.core.storage.event_store._summary import build_projection, load_projection
from sagaz.core.storage.saga_log import ExportedEvent, InMemorySagaLogStore
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore, _to_log_event
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")
pytest.importorskip("sqldim")
pytest.importorskip("pyiceberg")

from sagaz.integrations.fluss import _arrow_schema, fluss_row  # noqa: E402
from sagaz.integrations.iceberg_metrics import flow_summary  # noqa: E402
from tests.unit.analytics.test_pivot_outcomes_analytics import (  # noqa: E402
    _counts,
    lakehouse_table,
    run_flink_sql,
)
from tests.unit.analytics.test_unified_analytics import reports  # noqa: E402
from tests.unit.core.test_pivot_lifecycle_recording import order  # noqa: E402

STATUSES = ("completed", "rolled_back", "partially_committed", "forward_recovery", "failed")
SAGAS = ("r-done", "r-again", "r-open", "r-completed", "r-partial")


async def stop(log, saga_id: str) -> None:
    with pytest.raises(SagaFailedError):
        await order(log, [RecoveryAction.MANUAL_INTERVENTION]).run({"order": 1}, saga_id=saga_id)


async def append(log, event: SagaEvent) -> None:
    await SagaLogEventStore(log).append(event)


async def leave_forward_recovery(log) -> None:
    """Five stopped sagas, each leaving ``forward_recovery`` its own way."""
    for saga_id in SAGAS:
        await stop(log, saga_id)
    manual = [RecoveryAction.MANUAL_INTERVENTION]
    # Resumed without ship: the run completes.
    await order(log, manual)._resume_forward("r-done", skip=["ship"], resumed_by="ops")
    # Resumed as it was: ship fails again and the saga stops again.
    with pytest.raises(SagaFailedError):
        await order(log, manual)._resume_forward("r-again", resumed_by="ops")
    # Resumed, and the run has not ended yet (a process stopped after the event).
    await append(log, SagaResumed("r-open", saga_name="order", failed_step="ship"))
    for saga_id, resolution in (("r-completed", "completed"), ("r-partial", "partially_committed")):
        event = SagaResolved(saga_id, saga_name="order", resolution=resolution, resolved_by="ops")
        await append(log, event)


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    store = (
        InMemorySagaLogStore()
        if request.param == "memory"
        else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    )
    await leave_forward_recovery(store)
    yield store
    await store.close()


def statuses(row: dict) -> dict:
    return {name: row[name] for name in (*STATUSES, "in_flight")}


class TestTheReportsAgree:
    async def test_every_engine_gives_the_same_summary(self, log):
        table = await lakehouse_table(log)
        (embedded,) = (await reports(log, "FLOW_SUMMARY")).values()
        iceberg, flink = flow_summary(table), run_flink_sql(table)
        assert _counts(iceberg) == _counts(embedded)
        assert _counts(flink) == _counts(embedded)
        for lakehouse in (iceberg, flink):
            for row, reference in zip(lakehouse, embedded, strict=True):
                for column in ("p50_duration_ms", "p95_duration_ms"):
                    assert row[column] == pytest.approx(reference[column], abs=1.0)

    async def test_each_saga_counts_under_the_status_it_left_for(self, log):
        (row,) = flow_summary(await lakehouse_table(log))
        assert statuses(row) == {
            "completed": 2,  # r-done (resumed, then completed) and r-completed (resolved)
            "rolled_back": 0,
            "partially_committed": 1,  # r-partial (resolved)
            "forward_recovery": 1,  # r-again (resumed, then stopped again)
            "failed": 0,
            "in_flight": 1,  # r-open (resumed)
        }

    async def test_the_projection_agrees(self, log):
        store = SagaLogEventStore(log)
        projected = Counter()
        for saga_id in SAGAS:
            projection = await load_projection(store, saga_id)
            assert projection is not None
            projected[projection.status] += 1
        (row,) = flow_summary(await lakehouse_table(log))
        projected["in_flight"] = projected.pop("executing", 0)
        assert statuses(row) == {name: projected[name] for name in statuses(row)}


T0 = datetime(2026, 1, 1, tzinfo=UTC)

#: Streams the writers refuse to record, as an import or a hand-made table can hold them:
#: a resume or a resolution of a saga that is not in ``forward_recovery`` changes nothing.
STREAMS: dict[str, list[type[SagaEvent] | tuple[type[SagaEvent], str]]] = {
    "resumed-after-completed": [SagaStarted, SagaCompleted, SagaResumed],
    "resolved-after-rolled-back": [SagaStarted, SagaRolledBack, (SagaResolved, "completed")],
    "resolved-twice": [
        SagaStarted,
        SagaStoppedForRecovery,
        (SagaResolved, "partially_committed"),
        (SagaResolved, "completed"),
    ],
    "resolved-after-resumed": [
        SagaStarted,
        SagaStoppedForRecovery,
        SagaResumed,
        (SagaResolved, "completed"),
    ],
    "resumed-after-resolved": [
        SagaStarted,
        SagaStoppedForRecovery,
        (SagaResolved, "completed"),
        SagaResumed,
    ],
    "unknown-resolution": [SagaStarted, SagaStoppedForRecovery, (SagaResolved, "done")],
    "resumed-twice": [SagaStarted, SagaStoppedForRecovery, SagaResumed, SagaResumed],
}


def stream(saga_id: str, kinds) -> list[SagaEvent]:
    events = []
    for n, kind in enumerate(kinds, start=1):
        cls, resolution = kind if isinstance(kind, tuple) else (kind, None)
        extra = {"resolution": resolution} if resolution else {}
        at = T0 + timedelta(seconds=n)
        events.append(cls(saga_id, saga_name="order", occurred_at=at, sequence=n, **extra))
    return events


def rows(events: list[SagaEvent]) -> list[dict]:
    return [
        fluss_row(
            ExportedEvent(
                replace(_to_log_event(e, "order"), sequence=e.sequence), "orchestrated", "order"
            )
        )
        for e in events
    ]


class TestOnlyFromForwardRecovery:
    @pytest.mark.parametrize("name", sorted(STREAMS))
    def test_the_lakehouse_follows_the_projection(self, name):
        events = stream(name, STREAMS[name])
        table = pa.Table.from_pylist(rows(events), schema=_arrow_schema())
        status = build_projection(name, events).status
        expected = "in_flight" if status == "executing" else status
        for (row,) in (flow_summary(table), run_flink_sql(table)):
            assert row["transactions"] == row[expected] == 1
