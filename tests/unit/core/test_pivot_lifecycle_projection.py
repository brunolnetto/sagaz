"""The summary projection of a saga that fails after a pivot (#721).

The contract is docs/reference/saga-lifecycle.md, "Projections and listings":
``SagaPartiallyCommitted`` ends the saga ``partially_committed``;
``SagaStoppedForRecovery`` leaves it open in ``forward_recovery``. Streams written
before #720 have neither event and keep their old reading.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from click.testing import CliRunner

from sagaz import RecoveryAction, Saga, SagaFailedError, SagaStatus, action, compensate
from sagaz import forward_recovery as recovery
from sagaz.cli.event_log import _details, _header
from sagaz.core.config import SagaConfig
from sagaz.core.events import (
    CompensationStarted,
    SagaCompleted,
    SagaFailed,
    SagaPartiallyCommitted,
    SagaRolledBack,
    SagaStarted,
    SagaStoppedForRecovery,
    StepCompensated,
    StepExecuted,
    StepFailed,
)
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.projections import SagaSummaryProjection, build_projection, load_projection

T0 = datetime(2026, 1, 1, tzinfo=UTC)


def at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


@pytest.fixture(params=["memory", "sqlite"])
async def store(request, tmp_path):
    """The event store view on a saga log: what the ADR-033 projection reads (3.0)."""
    if request.param == "memory":
        yield SagaLogEventStore(InMemorySagaLogStore())
        return
    async with SQLiteSagaLogStore(str(tmp_path / "log.db")) as log:
        yield SagaLogEventStore(log)


def order(store, answers=None, *, undo_pack_fails=False, threshold=50):
    """reserve -> charge (pivot) -> pack -> ship, recorded on *store*'s saga log."""

    class Order(Saga):
        saga_name = "order"

        class Meta:
            saga_log = store.log
            snapshot_threshold = threshold

        @action("reserve")
        async def reserve(self, ctx):
            return {"reserved": True}

        @compensate("reserve")
        async def release(self, ctx):
            pass

        @action("charge", depends_on=["reserve"], pivot=True)
        async def charge(self, ctx):
            return {"charged": True}

        @compensate("charge")
        async def refund(self, ctx):
            pass

        @action("pack", depends_on=["charge"])
        async def pack(self, ctx):
            return {"packed": True}

        @compensate("pack")
        async def unpack(self, ctx):
            if undo_pack_fails:
                msg = "conveyor jammed"
                raise RuntimeError(msg)

        @action("ship", depends_on=["pack"])
        async def ship(self, ctx):
            msg = "no truck"
            raise RuntimeError(msg)

        if answers is not None:

            @recovery("ship")
            async def recover_ship(self, ctx, error):
                return answers.pop(0) if answers else RecoveryAction.MANUAL_INTERVENTION

    config = SagaConfig(metrics=False, logging=False, default_max_retries=0)
    return Order(config=config)


async def fail(saga, saga_id="o-1", *, allow_rerun=False) -> SagaStatus:
    with pytest.raises(SagaFailedError) as raised:
        await saga.run({"order": 7}, saga_id=saga_id, allow_rerun=allow_rerun)
    return raised.value.status


class TestRecordedRuns:
    async def test_partially_committed_is_ended_with_what_stays_done(self, store):
        assert await fail(order(store)) == SagaStatus.PARTIALLY_COMMITTED
        state = await load_projection(store, "o-1")
        assert state.status == "partially_committed"
        assert state.ended
        assert not state.awaiting_recovery
        assert state.finished_at is not None
        assert state.stopped_at is None
        assert state.failed_step == "ship"
        assert state.error == "RuntimeError: no truck"
        assert state.pivot_steps == ["charge"]
        assert state.kept_steps == ["reserve", "charge"]
        assert state.recovery_reason is None
        assert state.duration_ms >= 0
        assert state.steps["pack"].status == "compensated"

    async def test_stopped_for_recovery_is_open_and_waits(self, store):
        saga = order(store, [RecoveryAction.MANUAL_INTERVENTION])
        assert await fail(saga) == SagaStatus.FORWARD_RECOVERY
        state = await load_projection(store, "o-1")
        assert state.status == "forward_recovery"
        assert not state.ended
        assert state.awaiting_recovery
        assert state.finished_at is None  # open, as the log's ended_at
        assert state.stopped_at is not None
        assert state.failed_step == "ship"
        assert state.error == "RuntimeError: no truck"
        assert state.pivot_steps == ["charge"]
        assert state.kept_steps == []
        assert (state.recovery_reason, state.recovery_attempts) == ("manual_intervention", 1)
        assert state.steps["pack"].status == "completed"  # nothing was undone

    async def test_a_failed_compensation_still_fails(self, store):
        assert await fail(order(store, undo_pack_fails=True)) == SagaStatus.FAILED
        state = await load_projection(store, "o-1")
        assert (state.status, state.ended, state.pivot_steps) == ("failed", True, [])

    async def test_a_rerun_after_a_stop_starts_over(self, store):
        await fail(order(store, [RecoveryAction.MANUAL_INTERVENTION]))
        await fail(order(store), allow_rerun=True)  # the same saga id: the stream goes on
        state = await load_projection(store, "o-1")
        assert state.runs == 2
        assert state.status == "partially_committed"
        assert state.stopped_at is None
        assert (state.recovery_reason, state.recovery_attempts) == (None, 0)

    @pytest.mark.parametrize("answers", [None, [RecoveryAction.MANUAL_INTERVENTION]])
    async def test_snapshot_plus_tail_equals_a_full_rebuild(self, store, answers):
        await fail(order(store, answers, threshold=2))
        assert await store.load_latest_snapshot("o-1") is not None
        loaded = await load_projection(store, "o-1")
        rebuilt = build_projection("o-1", await store.load_stream("o-1"))
        assert loaded == rebuilt
        assert SagaSummaryProjection.from_dict(rebuilt.to_dict()) == rebuilt

    async def test_on_the_unified_log(self):
        log = InMemorySagaLogStore()

        class Order(Saga):
            saga_name = "order"

            class Meta:
                storage_layout = "unified"
                saga_log = log

            @action("charge", pivot=True)
            async def charge(self, ctx):
                return {"charged": True}

            @action("ship", depends_on=["charge"])
            async def ship(self, ctx):
                msg = "no truck"
                raise RuntimeError(msg)

            @recovery("ship")
            async def recover_ship(self, ctx, error):
                return RecoveryAction.MANUAL_INTERVENTION

        config = SagaConfig(metrics=False, logging=False, default_max_retries=0)
        assert await fail(Order(config=config)) == SagaStatus.FORWARD_RECOVERY
        state = await load_projection(SagaLogEventStore(log), "o-1")
        assert (state.status, state.failed_step, state.pivot_steps) == (
            "forward_recovery",
            "ship",
            ["charge"],
        )


def started(sequence=1):
    return SagaStarted("h", sequence=sequence, occurred_at=at(0), saga_name="order")


class TestStreams:
    def test_a_resumed_compensation_has_no_error_type(self):
        events = [
            started(),
            StepExecuted("h", sequence=2, step_name="charge"),
            StepFailed("h", sequence=3, step_name="ship", error_type="E", error_message="x"),
            CompensationStarted(
                "h", sequence=4, failed_step="ship", error_type="E", error_message="x"
            ),
            # the process died; resume_compensation records the end without a type
            SagaPartiallyCommitted(
                "h",
                sequence=5,
                occurred_at=at(9),
                failed_step="ship",
                error_message="no truck",
                pivot_steps=["charge"],
                kept_steps=["charge"],
            ),
        ]
        state = build_projection("h", events)
        assert state.status == "partially_committed"
        assert state.error == "no truck"
        assert state.finished_at == at(9).isoformat()

    def test_an_empty_error_keeps_the_one_seen_before(self):
        events = [
            started(),
            CompensationStarted(
                "h", sequence=2, failed_step="ship", error_type="E", error_message="x"
            ),
            SagaPartiallyCommitted("h", sequence=3),
        ]
        state = build_projection("h", events)
        assert (state.failed_step, state.error) == ("ship", "E: x")

    def test_a_type_without_a_message(self):
        state = build_projection(
            "h", [started(), SagaStoppedForRecovery("h", sequence=2, error_type="E")]
        )
        assert state.error == "E"
        assert state.recovery_reason is None  # an empty reason reads as unknown

    @pytest.mark.parametrize(
        ("end", "status"),
        [
            (SagaRolledBack("h", sequence=4, duration_ms=3.0), "rolled_back"),
            (SagaFailed("h", sequence=4, error_message="E: x"), "failed"),
        ],
    )
    def test_a_stream_from_before_720_keeps_its_reading(self, end, status):
        # A saga that failed after a pivot before #720: no new event, old status.
        events = [
            started(),
            StepExecuted("h", sequence=2, step_name="charge"),
            CompensationStarted(
                "h", sequence=3, failed_step="ship", error_type="E", error_message="x"
            ),
            end,
        ]
        state = build_projection("h", events)
        assert state.status == status
        assert state.ended
        assert (state.pivot_steps, state.kept_steps, state.stopped_at) == ([], [], None)

    def test_a_snapshot_from_before_721_loads(self):
        old = build_projection("h", [started(), SagaCompleted("h", sequence=2)]).to_dict()
        for added in ("stopped_at", "pivot_steps", "kept_steps"):
            del old[added]
        del old["recovery_reason"], old["recovery_attempts"]
        state = SagaSummaryProjection.from_dict(old)
        assert (state.status, state.stopped_at, state.pivot_steps) == ("completed", None, [])
        state.apply(SagaStoppedForRecovery("h", sequence=3, reason="handler_error", attempts=2))
        assert (state.status, state.recovery_attempts) == ("forward_recovery", 2)

    def test_incremental_equals_rebuilt(self):
        events = [
            started(),
            StepExecuted("h", sequence=2, step_name="charge"),
            StepFailed("h", sequence=3, step_name="ship", error_type="E", error_message="x"),
            SagaStoppedForRecovery(
                "h",
                sequence=4,
                occurred_at=at(5),
                failed_step="ship",
                error_type="E",
                error_message="x",
                pivot_steps=["charge"],
                reason="retries_exhausted",
                attempts=3,
                duration_ms=5000.0,
            ),
        ]
        incremental = build_projection("h", events[:2])
        incremental = SagaSummaryProjection.from_dict(incremental.to_dict())
        for event in events:  # the first two are skipped as already applied
            incremental.apply(event)
        assert incremental == build_projection("h", events)
        assert incremental.stopped_at == at(5).isoformat()
        assert incremental.duration_ms == 5000.0


class TestEventLogCli:
    def test_details_and_header(self):
        stopped = SagaStoppedForRecovery(
            "h",
            sequence=2,
            failed_step="ship",
            error_type="E",
            error_message="x",
            pivot_steps=["charge"],
            reason="manual_intervention",
            attempts=1,
            duration_ms=2.0,
        )
        assert _details(stopped) == (
            "ship  E: x  pivots charge  manual_intervention after 1 attempt(s)  2.0 ms"
        )
        state = build_projection("h", [started(), stopped])
        assert _header("h", state) == (
            "Saga h (order, tenant default): forward_recovery "
            "(stopped at ship, waiting for a person)"
        )
        state = build_projection("h", [started(), SagaPartiallyCommitted("h", sequence=2)])
        assert _header("h", state).endswith(": partially_committed")

    def test_the_command_shows_the_status(self, tmp_path):
        from sagaz.cli.app import cli

        async def record():
            async with SQLiteSagaLogStore(str(tmp_path / "log.db")) as log:
                await fail(order(SagaLogEventStore(log), [RecoveryAction.MANUAL_INTERVENTION]))

        asyncio.run(record())  # the command runs its own event loop
        url = f"sqlite://{tmp_path / 'log.db'}"
        result = CliRunner().invoke(cli, ["event-log", "o-1", "--saga-log-url", url])
        assert result.exit_code == 0, result.output
        assert "forward_recovery (stopped at ship, waiting for a person)" in result.output
        assert "SagaStoppedForRecovery" in result.output
