"""The forward recovery model: ``SagaResumed`` and ``SagaResolved`` (#715).

docs/reference/saga-lifecycle.md, "Forward recovery: resume and resolve". The writers
land in #716 and #717; these tests drive the events by hand through the readers: the
registry, the unified log's adapter, the summary projection, ``migrate``, a
``Publication`` and ``sagaz event-log``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest

import sagaz.core.events as events_module
from sagaz.cli.event_log import _outcome
from sagaz.core.events import (
    RESOLUTIONS,
    TERMINAL_EVENTS,
    SagaCompleted,
    SagaEvent,
    SagaResolved,
    SagaResumed,
    SagaStarted,
    SagaStoppedForRecovery,
    StepExecuted,
    event_class,
)
from sagaz.core.outbox.publication import Publication
from sagaz.core.storage.saga_log import (
    ConcurrencyError,
    EventKind,
    InMemorySagaLogStore,
    LogEvent,
    NotAwaitingRecoveryError,
    SagaLogStore,
)
from sagaz.core.storage.saga_log import _migrate_rows as migrate_rows
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.projections import build_projection

T0 = datetime(2026, 1, 1, tzinfo=UTC)
CONTEXT = {"order": 7}
STOP = {
    "failed_step": "ship",
    "error_type": "RuntimeError",
    "error_message": "no truck",
    "pivot_steps": ["charge"],
    "reason": "manual_intervention",
    "attempts": 1,
    "duration_ms": 5.0,
}
RESUME: dict[str, Any] = {
    "failed_step": "ship",
    "resumed_by": "ops",
    "skipped_steps": ["notify"],
    "context_update": {"carrier": "backup"},
    "note": "carrier down",
}
RESOLVE: dict[str, Any] = {
    "resolution": "completed",
    "resolved_by": "ops",
    "note": "shipped by hand",
    "replayed_as": "s-2",
}


def at(n: int) -> datetime:
    return T0 + timedelta(seconds=n)


def stopped(tid: str = "s-1") -> list[SagaEvent]:
    """A saga whose pivot ``charge`` completed, then stopped at ``ship``."""
    return [
        SagaStarted(tid, saga_name="order", occurred_at=at(0), initial_context=CONTEXT),
        StepExecuted(tid, saga_name="order", occurred_at=at(1), step_name="reserve"),
        StepExecuted(
            tid, saga_name="order", occurred_at=at(2), step_name="charge", step_result={"paid": 1}
        ),
        SagaStoppedForRecovery(tid, saga_name="order", occurred_at=at(3), **STOP),
    ]


def resumed(tid: str = "s-1", n: int = 4, **changes: Any) -> SagaResumed:
    return SagaResumed(tid, saga_name="order", occurred_at=at(n), **{**RESUME, **changes})


def resolved(tid: str = "s-1", n: int = 4, **changes: Any) -> SagaResolved:
    return SagaResolved(tid, saga_name="order", occurred_at=at(n), **{**RESOLVE, **changes})


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    store = SQLiteSagaLogStore(str(tmp_path / "log.db"))
    yield store
    await store.close()


async def record(log: SagaLogStore, events: list[SagaEvent]) -> SagaLogEventStore:
    store = SagaLogEventStore(log)
    for event in events:
        await store.append(event)
    return store


class TestEvents:
    @pytest.mark.parametrize("event", [resumed(), resolved()], ids=lambda e: e.event_type)
    def test_registered_with_their_payloads(self, event):
        cls = type(event)
        assert event_class(cls.__name__) is cls
        assert cls.__name__ in events_module.__all__
        back = SagaEvent.from_dict(event.to_dict())
        assert (type(back), back.payload) == (cls, event.payload)

    def test_a_resolution_ends_a_saga_and_a_resume_does_not(self):
        assert SagaResolved in TERMINAL_EVENTS
        assert SagaResumed not in TERMINAL_EVENTS
        assert RESOLUTIONS == ("completed", "partially_committed")

    def test_a_publication_selects_both(self):
        publication = Publication(
            {"SagaResumed": "order.resumed", "SagaResolved": "order.resolved"}
        )
        assert publication.public_type(resumed()) == "order.resumed"
        assert publication.public_type(resolved()) == "order.resolved"


class TestResumeOnTheLog:
    async def test_the_run_goes_on_with_the_changed_context(self, log):
        await record(log, stopped())
        # Another process resumes and ends the run: the context is read from the row.
        store = await record(log, [resumed()])
        transaction = await log.get_transaction("s-1")
        assert transaction is not None
        assert transaction.status == "executing"
        assert transaction.ended_at is None
        assert transaction.context == {**CONTEXT, "paid": 1, "carrier": "backup"}
        await store.append(
            StepExecuted(
                "s-1", saga_name="order", occurred_at=at(5), step_name="ship", step_result={"t": 9}
            )
        )
        await store.append(SagaCompleted("s-1", saga_name="order", occurred_at=at(6)))
        transaction = await log.get_transaction("s-1")
        assert transaction is not None
        assert transaction.status == "completed"
        assert transaction.ended_at == at(6)
        assert transaction.context == {**CONTEXT, "paid": 1, "carrier": "backup", "t": 9}

    async def test_a_resumed_run_may_stop_and_be_resumed_again(self, log):
        await record(log, [*stopped(), resumed()])
        again = SagaStoppedForRecovery("s-1", saga_name="order", occurred_at=at(5), **STOP)
        await record(log, [again, resumed(n=6)])
        transaction = await log.get_transaction("s-1")
        assert transaction is not None
        assert transaction.status == "executing"

    @pytest.mark.parametrize("event", [resumed(), resolved()], ids=lambda e: e.event_type)
    async def test_refused_unless_stopped_for_recovery(self, log, event):
        with pytest.raises(NotAwaitingRecoveryError):  # no transaction at all
            await record(log, [event])
        await record(log, stopped()[:2])  # executing
        with pytest.raises(NotAwaitingRecoveryError, match="executing, not forward_recovery"):
            await record(log, [event])
        assert [e.event_type for e in await log.events("s-1")] == [
            "SagaStarted",
            "StepExecuted",
        ]

    async def test_a_resolved_saga_is_not_resumed(self, log):
        await record(log, [*stopped(), resolved()])
        with pytest.raises(NotAwaitingRecoveryError):
            await record(log, [resumed(n=5)])


class TestOneOperatorWins:
    @pytest.mark.parametrize("second", [resumed(n=5), resolved(n=5)], ids=lambda e: e.event_type)
    async def test_the_second_decision_is_refused(self, log, second):
        await record(log, [*stopped(), resumed()])
        with pytest.raises(NotAwaitingRecoveryError):
            await record(log, [second])
        assert [e.event_type for e in await log.events("s-1")].count("SagaResumed") == 1

    async def test_a_decision_on_a_stale_read_loses_the_version_check(self, log):
        await record(log, stopped())
        stale = await log.get_transaction("s-1")
        await record(log, [resolved()])  # the first operator wins

        class Stale:  # the second read the row before the first wrote
            def __getattr__(self, name: str) -> Any:
                return getattr(log, name)

            async def get_transaction(self, transaction_id: str):
                return stale

        with pytest.raises(ConcurrencyError):
            await SagaLogEventStore(cast(SagaLogStore, Stale())).append(resumed(n=5))
        transaction = await log.get_transaction("s-1")
        assert transaction is not None
        assert transaction.status == "completed"
        assert [e.event_type for e in await log.events("s-1")][-1] == "SagaResolved"


class TestResolveOnTheLog:
    @pytest.mark.parametrize("resolution", RESOLUTIONS)
    async def test_ended_with_the_stored_context(self, log, resolution):
        await record(log, stopped())
        await record(log, [resolved(resolution=resolution)])
        transaction = await log.get_transaction("s-1")
        assert transaction is not None
        assert (transaction.status, transaction.ended_at) == (resolution, at(4))
        assert transaction.context == {**CONTEXT, "paid": 1}

    async def test_an_unknown_resolution_is_refused(self, log):
        await record(log, stopped())
        with pytest.raises(ValueError, match="resolution"):
            await record(log, [resolved(resolution="rolled_back")])
        transaction = await log.get_transaction("s-1")
        assert transaction is not None
        assert transaction.status == "forward_recovery"


class TestProjection:
    def test_a_resume_continues_the_same_run(self):
        projection = build_projection("s-1", [*stopped(), resumed()])
        assert (projection.status, projection.runs, projection.resumes) == ("executing", 1, 1)
        assert projection.resumed_by == "ops"
        assert projection.awaiting_recovery is False
        assert projection.stopped_at is None
        assert projection.failed_step is projection.error is projection.recovery_reason is None
        assert projection.context == {**CONTEXT, "paid": 1, "carrier": "backup"}
        assert projection.steps["notify"].status == "skipped"
        assert projection.skipped_steps == ["notify"]
        assert projection.steps["charge"].status == "completed"

    def test_the_stopped_step_runs_again(self):
        failed = events_module.StepFailed(
            "s-1", saga_name="order", occurred_at=at(3), step_name="ship", error_message="x"
        )
        events = [*stopped()[:3], failed, replace(stopped()[3], occurred_at=at(4))]
        projection = build_projection("s-1", [*events, resumed(n=5, skipped_steps=[])])
        assert (projection.steps["ship"].status, projection.steps["ship"].error) == (
            "pending",
            None,
        )
        done = StepExecuted("s-1", saga_name="order", occurred_at=at(6), step_name="ship")
        end = SagaCompleted("s-1", saga_name="order", occurred_at=at(7), duration_ms=7000.0)
        projection = build_projection("s-1", [*events, resumed(n=5), done, end])
        assert (projection.status, projection.ended) == ("completed", True)
        assert projection.failed_step is None

    def test_resolved_partially_committed_keeps_every_completed_step(self):
        projection = build_projection(
            "s-1", [*stopped(), resolved(resolution="partially_committed", replayed_as=None)]
        )
        assert (projection.status, projection.ended) == ("partially_committed", True)
        assert projection.kept_steps == ["reserve", "charge"]
        assert projection.pivot_steps == ["charge"]
        assert projection.finished_at == at(4).isoformat()
        assert projection.duration_ms == 4000.0  # from the start, the wait included
        assert (projection.resolved_by, projection.resolution_note) == ("ops", "shipped by hand")
        assert projection.replayed_as is None

    def test_resolved_completed_names_the_replay(self):
        projection = build_projection("s-1", [*stopped(), resolved()])
        assert (projection.status, projection.replayed_as) == ("completed", "s-2")
        assert projection.kept_steps == []

    @pytest.mark.parametrize(
        "events",
        [
            [*stopped()[:2], resumed()],  # executing: a resume only leaves forward_recovery
            [*stopped(), resolved(), resumed(n=5)],  # ended
            [*stopped()[:2], resolved()],
            [*stopped(), resolved(resolution="rolled_back")],  # unknown to this version
        ],
        ids=["resume-executing", "resume-ended", "resolve-executing", "unknown-resolution"],
    )
    def test_ignored_from_another_status(self, events):
        before = build_projection("s-1", events[:-1])
        after = build_projection("s-1", events)
        assert (after.status, after.resumes, after.resolved_by) == (
            before.status,
            before.resumes,
            before.resolved_by,
        )

    def test_a_new_run_clears_the_decisions(self):
        rerun = SagaStarted("s-1", saga_name="order", occurred_at=at(9), initial_context={})
        projection = build_projection("s-1", [*stopped(), resumed(), rerun])
        assert (projection.resumes, projection.skipped_steps, projection.resumed_by) == (
            0,
            [],
            None,
        )


class TestMigrateAndEventLog:
    @pytest.mark.parametrize(
        ("tail", "status"),
        [
            (["SagaStoppedForRecovery", "SagaResumed"], "executing"),
            (["SagaStoppedForRecovery", "SagaResolved"], "partially_committed"),
            (["SagaStoppedForRecovery", "SagaResumed", "SagaCompleted"], "completed"),
        ],
    )
    def test_migrate_reads_the_status_after_them(self, tail, status):
        payload = {"SagaResolved": {"resolution": "partially_committed"}}
        events = [
            LogEvent("s-1", name, EventKind.LIFECYCLE, payload=payload.get(name, {}))
            for name in ["SagaStarted", *tail]
        ]
        assert migrate_rows.status_from(events) == status

    def test_migrate_skips_an_unknown_resolution(self):
        events = [
            LogEvent("s-1", "SagaStoppedForRecovery", EventKind.LIFECYCLE),
            LogEvent("s-1", "SagaResolved", EventKind.LIFECYCLE, payload={"resolution": "x"}),
        ]
        assert migrate_rows.status_from(events) == "forward_recovery"

    def test_event_log_shows_who_decided(self):
        assert _outcome(resumed().payload) == ["skipped notify", "by ops"]
        assert _outcome(resolved().payload) == ["resolved completed", "by ops"]
