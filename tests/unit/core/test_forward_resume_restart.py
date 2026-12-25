"""A resumed run picked up after its process stopped: ``Saga.continue_resumed`` (#718).

docs/reference/forward-recovery.md, "Rebuilding the run". In one process, on every layout
of ``test_forward_resume_engine`` (memory and SQLite): the process "stops" with an
exception nothing below the engine catches, and a new saga instance, as a new process
would build, picks the run up. Real process restarts, on SQLite and PostgreSQL, are in
``test_forward_resume_processes``.
"""

from __future__ import annotations

import pytest

from sagaz import SagaFailedError
from sagaz.core.decorators._execution import ExecutionEngine
from sagaz.core.decorators._idempotency import STEP_KEY_RECORD_NAME, StepKeys, record_id
from sagaz.core.exceptions import StepInDoubtError
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.saga_log import InMemorySagaLogStore, NotAwaitingRecoveryError
from sagaz.core.types import SagaStatus
from tests.unit.core.test_forward_resume_engine import (  # noqa: F401 - the fixture
    STOPPED,
    Crash,
    Layout,
    World,
    layout,
    order,
    stop,
)


async def crashed_resume(world: World, layout: Layout, **kwargs) -> None:
    with pytest.raises(Crash):
        await order(world, layout).resume_forward("o-1", resumed_by="ops", **kwargs)


def keyed(world: World, layout: Layout):
    """The order saga with ship keyed ``ship-{order}``: keys live in a saga storage (#569)."""
    saga = order(world, layout)
    saga.get_step("ship").idempotency_key = "ship-{order}"
    return saga


@pytest.fixture
def with_keys(layout):
    """*layout*, with a saga storage for the keys on the unified layout too."""
    if layout.storage is None:
        layout.storage = InMemorySagaStorage()
    return layout


class TestCrashBeforeTheFirstStep:
    @pytest.fixture
    def crash_before_steps(self, monkeypatch):
        """Arm it: the next run or resume stops once its decision is recorded."""

        async def crash(engine, name, body):
            monkeypatch.undo()  # once: the next process drives its steps
            raise Crash

        return lambda: monkeypatch.setattr(ExecutionEngine, "_drive", crash)

    async def test_the_restart_runs_each_pending_step_once(self, layout, crash_before_steps):
        world = World()
        await stop(world, layout)
        world.ship_fails = 0
        crash_before_steps()
        await crashed_resume(world, layout, context={"carrier": "backup"})
        assert await layout.status() == "executing"
        world.calls.clear()

        result = await order(world, layout).continue_resumed("o-1")

        assert world.calls == ["ship", "notify"]
        assert result["carrier_used"] == "backup"  # the decision's context
        assert await layout.status() == "completed"
        if layout.unified:
            assert (await layout.types()).count("SagaResumed") == 1

    async def test_a_second_resume_is_refused(self, layout, crash_before_steps):
        world = World()
        await stop(world, layout)
        world.ship_fails = 0
        crash_before_steps()
        await crashed_resume(world, layout)
        world.calls.clear()

        with pytest.raises(NotAwaitingRecoveryError):
            await order(world, layout).resume_forward("o-1", resumed_by="other")

        assert world.calls == []


class TestContinueResumed:
    async def test_refuses_a_saga_that_is_not_a_resumed_run(self, layout):
        world = World()
        await stop(world, layout)
        with pytest.raises(NotAwaitingRecoveryError, match="not a resumed run"):
            await order(world, layout).continue_resumed("o-1")
        assert await layout.status() == STOPPED.value

    async def test_an_unknown_saga_is_a_value_error(self, layout):
        with pytest.raises(ValueError, match="no stored state"):
            await order(World(), layout).continue_resumed("nope")

    async def test_a_run_that_stops_again_is_resumable_again(self, layout):
        world = World()
        await stop(world, layout)
        world.ship_fails, world.crash_in = 1, "ship"
        await crashed_resume(world, layout)

        with pytest.raises(SagaFailedError) as again:  # ship fails again: its handler stops
            await order(world, layout).continue_resumed("o-1")
        assert again.value.status == STOPPED

        world.calls.clear()
        await order(world, layout).resume_forward("o-1", resumed_by="ops")
        assert world.calls == ["ship", "notify"]
        assert await layout.status() == "completed"

    async def test_as_the_tenant_given(self):
        layout = Layout("unified-memory", log=InMemorySagaLogStore())
        world = World()
        with pytest.raises(SagaFailedError):
            await order(world, layout).run({"order": 7}, saga_id="o-1", tenant="acme")
        world.ship_fails, world.crash_in = 0, "notify"
        with pytest.raises(Crash):
            await order(world, layout).resume_forward("o-1", resumed_by="ops", tenant="acme")

        result = await order(world, layout).continue_resumed("o-1", tenant="acme")

        assert result["tenant_id"] == "acme"


class TestIdempotencyKeysOnEveryLayout:
    async def test_a_completed_key_reuses_its_result(self, with_keys, monkeypatch):
        layout, world = with_keys, World()
        await stop(world, layout)
        world.ship_fails = 0
        save = StepKeys._save

        async def crash_after_saving(keys, step, key, status, result):
            await save(keys, step, key, status, result)
            if status == SagaStatus.COMPLETED:
                raise Crash

        monkeypatch.setattr(StepKeys, "_save", crash_after_saving)
        with pytest.raises(Crash):
            await keyed(world, layout).resume_forward("o-1", resumed_by="ops")
        monkeypatch.undo()
        world.calls.clear()

        result = await keyed(world, layout).continue_resumed("o-1")

        assert world.calls == ["notify"]  # ship's effect happened once
        assert result["carrier_used"] == "truck"

    async def test_a_key_in_doubt_raises_through_the_handler(self, with_keys):
        layout, world = with_keys, World()
        await stop(world, layout)
        world.ship_fails, world.crash_in = 0, "ship"
        with pytest.raises(Crash):
            await keyed(world, layout).resume_forward("o-1", resumed_by="ops")
        world.calls.clear()
        world.asked = 0

        with pytest.raises(SagaFailedError) as again:
            await keyed(world, layout).continue_resumed("o-1")

        assert isinstance(again.value.__cause__, StepInDoubtError)
        assert again.value.status == STOPPED  # the handler was asked, and stopped
        assert world.asked == 1
        assert world.calls == []
        record = await layout.storage.load_saga_state(record_id("ship-7"))
        assert record["saga_name"] == STEP_KEY_RECORD_NAME  # still in doubt, for a person
