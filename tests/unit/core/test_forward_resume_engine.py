"""The engine resumes a saga stopped for forward recovery, in the same run (#716).

docs/reference/saga-lifecycle.md, "Forward recovery: resume and resolve". Each test
builds a new saga instance for each call, as a new process would, on both layouts: the
classic saga storage and the unified saga log, in memory and on SQLite.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any

import pytest

from sagaz import RecoveryAction, Saga, SagaFailedError, SagaStatus, action, compensate
from sagaz import forward_recovery as recovery
from sagaz.core.config import SagaConfig
from sagaz.core.decorators._idempotency import STEP_KEY_RECORD_NAME, record_id
from sagaz.core.exceptions import StepInDoubtError
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.backends.sqlite.saga import SQLiteSagaStorage
from sagaz.core.storage.event_store._summary import load_projection
from sagaz.core.storage.saga_log import (
    ConcurrencyError,
    InMemorySagaLogStore,
    NotAwaitingRecoveryError,
)
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.core.types import ParallelFailureStrategy
from tests.unit._redis_log import redis_log

STOPPED = SagaStatus.FORWARD_RECOVERY


class Crash(BaseException):  # noqa: N818 - a process that stops, not an error a step raises
    """The process stops in the middle of a step: nothing below the engine catches it."""


@dataclass
class World:
    """What the steps do, and what they did."""

    calls: list[str] = field(default_factory=list)
    ship_fails: int = 1_000  # times ship raises before it succeeds
    answers: list[Any] = field(default_factory=list)  # ship's handler, in turn
    asked: int = 0
    crash_in: str | None = None  # the step whose next call stops the process
    notify_fails: bool = False
    notify_handler: bool = False  # notify stops for a person when it fails
    seen_status: list[str] = field(default_factory=list)  # ship's view of the stored status
    probe: Any = None


@dataclass
class Layout:
    name: str
    storage: Any = None
    log: Any = None

    @property
    def unified(self) -> bool:
        return self.log is not None

    async def status(self, saga_id: str = "o-1") -> str:
        if self.unified:
            transaction = await self.log.get_transaction(saga_id)
            return transaction.status
        state = await self.storage.load_saga_state(saga_id)
        return str(state["status"])

    async def types(self, saga_id: str = "o-1") -> list[str]:
        return [e.event_type for e in await self.log.events(saga_id)]


@pytest.fixture(
    params=["classic-memory", "classic-sqlite", "unified-memory", "unified-sqlite", "unified-redis"]
)
async def layout(request, tmp_path):
    kind, backend = request.param.split("-")
    if kind == "classic":
        if backend == "memory":
            yield Layout(request.param, storage=InMemorySagaStorage())
            return
        storage = SQLiteSagaStorage(str(tmp_path / "sagas.db"))
        yield Layout(request.param, storage=storage)
        await storage.close()
        return
    if backend == "memory":
        yield Layout(request.param, log=InMemorySagaLogStore())
        return
    log = redis_log() if backend == "redis" else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    yield Layout(request.param, log=log)
    await log.close()


def order(world: World, layout: Layout, *, handler: bool = True, **saga_config: Any) -> Saga:
    """reserve -> charge (pivot) -> pack -> ship -> notify; ship's handler answers *answers*."""

    class Order(Saga):
        saga_name = "order"

        if layout.unified:

            class Meta:
                storage_layout = "unified"
                saga_log = layout.log

        async def _call(self, name: str) -> None:
            world.calls.append(name)
            if world.crash_in == name:
                world.crash_in = None
                raise Crash

        @action("reserve")
        async def reserve(self, ctx):
            await self._call("reserve")
            return {"reserved": True}

        @compensate("reserve")
        async def release(self, ctx):
            world.calls.append("undo reserve")

        @action("charge", depends_on=["reserve"], pivot=True)
        async def charge(self, ctx):
            await self._call("charge")
            return {"charged": True}

        @action("pack", depends_on=["charge"])
        async def pack(self, ctx):
            await self._call("pack")
            return {"packed": True}

        @compensate("pack")
        async def unpack(self, ctx):
            world.calls.append("undo pack")

        @action("ship", depends_on=["pack"])
        async def ship(self, ctx):
            await self._call("ship")
            if world.probe is not None:
                world.seen_status.append(await world.probe())
            if world.ship_fails > 0:
                world.ship_fails -= 1
                msg = "no truck"
                raise RuntimeError(msg)
            return {"carrier_used": ctx.get("carrier", "truck")}

        @compensate("ship")
        async def unship(self, ctx):
            world.calls.append("undo ship")

        @action("notify", depends_on=["ship"])
        async def notify(self, ctx):
            await self._call("notify")
            if world.notify_fails:
                msg = "mail down"
                raise RuntimeError(msg)
            return {"notified": True}

        if handler:

            @recovery("ship", max_retries=1)
            async def recover_ship(self, ctx, error):
                world.asked += 1
                return world.answers.pop(0) if world.answers else RecoveryAction.MANUAL_INTERVENTION

        if world.notify_handler:

            @recovery("notify")
            async def recover_notify(self, ctx, error):
                return RecoveryAction.MANUAL_INTERVENTION

    config = SagaConfig(
        metrics=False,
        logging=False,
        tracing=False,
        storage=layout.storage,
        default_max_retries=0,
        **saga_config,
    )
    return Order(config=config)


async def stop(world: World, layout: Layout, **kwargs: Any) -> SagaFailedError:
    with pytest.raises(SagaFailedError) as raised:
        await order(world, layout, **kwargs).run({"order": 7}, saga_id="o-1")
    return raised.value


class TestResume:
    async def test_runs_the_stopped_step_and_the_rest_not_the_completed_ones(self, layout):
        world = World()
        assert (await stop(world, layout)).status == STOPPED
        world.calls.clear()
        world.ship_fails = 0

        result = await order(world, layout)._resume_forward(
            "o-1", context_update={"carrier": "backup"}, resumed_by="ops"
        )

        assert world.calls == ["ship", "notify"]  # reserve, charge and pack stay done
        assert result["carrier_used"] == "backup"  # the alternative is data in the context
        assert result["charged"] is result["packed"] is True  # the stored results
        assert await layout.status() == "completed"

    async def test_records_the_resume_and_executing_before_the_first_step(self, layout):
        world = World()
        await stop(world, layout)
        world.ship_fails = 0
        world.probe = layout.status
        await order(world, layout)._resume_forward("o-1", resumed_by="ops", note="truck back")
        assert world.seen_status == ["executing"]  # out of forward_recovery first
        if layout.unified:
            types = await layout.types()
            resumed = types.index("SagaResumed")
            assert types[resumed - 1] == "SagaStoppedForRecovery"
            assert types[resumed + 1 :] == ["StepExecuted", "StepExecuted", "SagaCompleted"]
            assert "SagaStarted" not in types[resumed:]  # the same run
            transaction = await layout.log.get_transaction("o-1")
            assert transaction.context["notified"] is True  # the whole context at the end

    async def test_the_stopped_step_gets_a_fresh_retry_budget_and_may_stop_again(self, layout):
        world = World(answers=[RecoveryAction.RETRY] * 10)
        failure = await stop(world, layout)
        assert failure.status == STOPPED
        assert (world.calls.count("ship"), world.asked) == (2, 2)  # 1 retry, then stopped

        world.calls.clear()
        with pytest.raises(SagaFailedError) as again:
            await order(world, layout)._resume_forward("o-1")
        assert again.value.status == STOPPED  # stopped again: resumable again
        assert (world.calls.count("ship"), world.asked) == (2, 4)  # the same budget again
        assert await layout.status() == "forward_recovery"

        world.ship_fails = 0
        world.calls.clear()
        await order(world, layout)._resume_forward("o-1")
        assert world.calls == ["ship", "notify"]
        assert await layout.status() == "completed"

    async def test_a_resumed_run_that_fails_without_recovery_compensates_as_a_run_does(
        self, layout
    ):
        world = World()
        await stop(world, layout)
        world.ship_fails, world.notify_fails = 0, True
        world.calls.clear()
        with pytest.raises(SagaFailedError) as raised:
            await order(world, layout)._resume_forward("o-1")
        assert raised.value.status == SagaStatus.PARTIALLY_COMMITTED
        # pack ran in the first run, ship in the resumed one: both are undone, the pivot
        # and its ancestor stay done.
        assert world.calls == ["ship", "notify", "undo ship", "undo pack"]
        assert await layout.status() == "partially_committed"


class TestRefused:
    async def test_a_second_resume_of_the_same_stop(self, layout):
        world = World()
        await stop(world, layout)
        world.ship_fails = 0
        await order(world, layout)._resume_forward("o-1")
        world.calls.clear()
        with pytest.raises(NotAwaitingRecoveryError):
            await order(world, layout)._resume_forward("o-1")
        assert world.calls == []

    async def test_a_partially_committed_saga(self, layout):
        world = World()
        failure = await stop(world, layout, handler=False)
        assert failure.status == SagaStatus.PARTIALLY_COMMITTED
        world.calls.clear()
        with pytest.raises(NotAwaitingRecoveryError, match="partially_committed"):
            await order(world, layout, handler=False)._resume_forward("o-1")
        assert world.calls == []

    async def test_an_unknown_saga(self, layout):
        with pytest.raises(ValueError, match="no stored state"):
            await order(World(), layout)._resume_forward("nope")

    async def test_a_skip_of_a_completed_or_unknown_step_before_recording(self, layout):
        world = World()
        await stop(world, layout)
        world.calls.clear()
        for skip, reason in (("pack", "not pending"), ("nope", "no such step")):
            with pytest.raises(ValueError, match=reason):
                await order(world, layout)._resume_forward("o-1", skip=[skip])
        assert world.calls == []
        assert await layout.status() == "forward_recovery"
        if layout.unified:
            assert "SagaResumed" not in await layout.types()

    async def test_a_context_update_that_changes_the_saga_id(self, layout):
        world = World()
        await stop(world, layout)
        with pytest.raises(ValueError, match="saga_id"):
            await order(world, layout)._resume_forward("o-1", context_update={"saga_id": "x"})


async def test_a_skip_of_a_step_no_completed_pivot_precedes(tmp_path):
    """audit runs beside ship, after prep only: the stop cancels it, and it is not skippable."""
    storage, calls = InMemorySagaStorage(), []

    class Branches(Saga):
        saga_name = "branches"

        @action("charge", pivot=True)
        async def charge(self, ctx):
            calls.append("charge")

        @action("prep")
        async def prep(self, ctx):
            calls.append("prep")

        @action("ship", depends_on=["charge"])
        async def ship(self, ctx):
            raise RuntimeError

        @action("audit", depends_on=["prep"])
        async def audit(self, ctx):
            await asyncio.sleep(10)

        @recovery("ship")
        async def stop_ship(self, ctx, error):
            return RecoveryAction.MANUAL_INTERVENTION

    config = SagaConfig(
        metrics=False,
        logging=False,
        tracing=False,
        storage=storage,
        default_max_retries=0,
        failure_strategy=ParallelFailureStrategy.FAIL_FAST,
    )
    with pytest.raises(SagaFailedError):
        await Branches(config=config).run({}, saga_id="b-1")
    assert sorted(await Branches(config=config)._pending_steps("b-1")) == ["audit", "ship"]
    with pytest.raises(ValueError, match="no completed pivot"):
        await Branches(config=config)._resume_forward("b-1", skip=["audit"])


class TestSkip:
    async def test_a_skipped_step_does_not_run_and_the_steps_after_it_do(self, layout):
        world = World()
        await stop(world, layout)
        world.calls.clear()
        result = await order(world, layout)._resume_forward(
            "o-1", skip=["ship"], context_update={"carrier_used": "by hand"}
        )
        assert world.calls == ["notify"]
        assert result["carrier_used"] == "by hand"
        assert await layout.status() == "completed"
        if layout.unified:
            projection = await load_projection(SagaLogEventStore(layout.log), "o-1")
            assert projection is not None
            assert projection.steps["ship"].status == "skipped"
            assert projection.skipped_steps == ["ship"]
        else:
            state = await layout.storage.load_saga_state("o-1")
            steps = {s["name"]: s["status"] for s in state["steps"]}
            assert steps["ship"] == "skipped"

    async def test_a_skipped_step_is_not_compensated(self, layout):
        world = World(notify_fails=True)
        await stop(world, layout)
        world.calls.clear()
        with pytest.raises(SagaFailedError):
            await order(world, layout)._resume_forward("o-1", skip=["ship"])
        assert world.calls == ["notify", "undo pack"]  # no "undo ship"

    async def test_a_skip_is_kept_by_a_later_resume(self, layout):
        world = World(notify_fails=True, notify_handler=True)
        await stop(world, layout)
        with pytest.raises(SagaFailedError) as raised:
            await order(world, layout)._resume_forward("o-1", skip=["ship"])
        assert raised.value.status == STOPPED  # notify stopped, after the pivot
        assert await order(world, layout)._pending_steps("o-1") == ["notify"]
        world.notify_fails = False
        world.calls.clear()
        await order(world, layout)._resume_forward("o-1")
        assert world.calls == ["notify"]  # ship stays skipped
        assert await layout.status() == "completed"


class TestPendingSteps:
    async def test_the_stopped_step_and_those_after_it(self, layout):
        world = World()
        await stop(world, layout)
        assert await order(world, layout)._pending_steps("o-1") == ["ship", "notify"]

    async def test_a_step_its_handler_skipped_is_not_pending(self, layout):
        world = World(answers=[RecoveryAction.SKIP], notify_fails=True)

        saga = order(world, layout)
        # ship's handler skips it; notify then fails with no handler after the pivot.
        with pytest.raises(SagaFailedError) as raised:
            await saga.run({"order": 7}, saga_id="o-1")
        assert raised.value.status == SagaStatus.PARTIALLY_COMMITTED
        pending = await order(world, layout)._pending_steps("o-1")
        assert "ship" not in pending


class TestIdempotencyKeys:
    async def test_a_completed_key_reuses_its_result(self):
        storage = InMemorySagaStorage()
        layout = Layout("classic-memory", storage=storage)
        world = World()
        await stop(world, layout)
        # ship took effect in another saga with the same key: its result was stored.
        key = "ship-7"
        await storage.save_saga_state(
            record_id(key),
            STEP_KEY_RECORD_NAME,
            SagaStatus.COMPLETED,
            [],
            {"key": key, "saga_id": "other", "step": "ship", "result": {"carrier_used": "x"}},
        )
        saga = order(world, layout)
        saga.get_step("ship").idempotency_key = "ship-{order}"
        world.calls.clear()
        result = await saga._resume_forward("o-1")
        assert world.calls == ["notify"]  # ship did not run
        assert result["carrier_used"] == "x"

    async def test_a_key_in_doubt_fails_the_step_and_its_handler_stops_again(self):
        storage = InMemorySagaStorage()
        layout = Layout("classic-memory", storage=storage)
        world = World()
        await stop(world, layout)
        key = "ship-7"
        await storage.create_saga_state(
            record_id(key),
            STEP_KEY_RECORD_NAME,
            SagaStatus.EXECUTING,
            [],
            {"key": key, "saga_id": "other", "step": "ship", "result": None},
        )
        saga = order(world, layout)
        saga.get_step("ship").idempotency_key = "ship-{order}"
        world.calls.clear()
        world.asked = 0
        with pytest.raises(SagaFailedError) as raised:
            await saga._resume_forward("o-1")
        assert raised.value.status == STOPPED  # the handler decided, as for any failure
        assert isinstance(raised.value.__cause__, StepInDoubtError)
        assert world.calls == []
        assert world.asked == 1


class TestRestart:
    async def test_a_resumed_run_stopped_by_a_restart_is_picked_up(self, layout):
        world = World()
        await stop(world, layout)
        world.ship_fails, world.crash_in = 0, "notify"
        with pytest.raises(Crash):
            await order(world, layout)._resume_forward("o-1", context_update={"carrier": "b"})
        assert await layout.status() == "executing"

        world.calls.clear()
        result = await order(world, layout)._continue_resumed("o-1")
        assert world.calls == ["notify"]  # ship completed before the restart
        assert result["carrier_used"] == "b"
        assert result["notified"] is True
        assert await layout.status() == "completed"
        if layout.unified:
            types = await layout.types()
            assert types.count("SagaResumed") == 1  # the decision is not recorded again
            transaction = await layout.log.get_transaction("o-1")
            assert transaction.context["carrier_used"] == "b"  # results before the restart
            assert transaction.context["notified"] is True

    async def test_a_step_running_at_the_restart_runs_again(self, layout):
        world = World()
        await stop(world, layout)
        world.ship_fails, world.crash_in = 0, "ship"
        with pytest.raises(Crash):
            await order(world, layout)._resume_forward("o-1")
        world.calls.clear()
        await order(world, layout)._continue_resumed("o-1")
        assert world.calls == ["ship", "notify"]

    async def test_only_a_resumed_run_is_picked_up(self, layout):
        world = World()
        await stop(world, layout)
        with pytest.raises(NotAwaitingRecoveryError, match="not a resumed run"):
            await order(world, layout)._continue_resumed("o-1")
        world.ship_fails = 0
        await order(world, layout)._resume_forward("o-1")
        with pytest.raises(NotAwaitingRecoveryError):  # it completed
            await order(world, layout)._continue_resumed("o-1")


class TestOneOperatorWins:
    async def test_two_resumes_at_once_on_the_unified_log(self):
        log = InMemorySagaLogStore()
        layout = Layout("unified-memory", log=log)
        world = World()
        await stop(world, layout)
        world.ship_fails = 0
        world.calls.clear()
        outcomes = await asyncio.gather(
            order(world, layout)._resume_forward("o-1", resumed_by="a"),
            order(world, layout)._resume_forward("o-1", resumed_by="b"),
            return_exceptions=True,
        )
        errors = [o for o in outcomes if isinstance(o, BaseException)]
        assert len(errors) == 1
        assert isinstance(errors[0], ConcurrencyError)
        assert world.calls == ["ship", "notify"]  # the steps ran once
        assert (await layout.types()).count("SagaResumed") == 1


class TestStepChart:
    async def test_a_saga_on_the_step_chart_resumes(self):
        storage = InMemorySagaStorage()
        layout = Layout("classic-memory", storage=storage)
        world = World()
        await stop(world, layout, use_step_statechart=True)
        world.ship_fails = 0
        world.calls.clear()
        saga = order(world, layout, use_step_statechart=True)
        await saga._resume_forward("o-1")
        assert world.calls == ["ship", "notify"]
        state = await storage.load_saga_state("o-1")
        assert state["configuration"] == ["completed"]
