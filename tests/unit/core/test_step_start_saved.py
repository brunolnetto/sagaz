"""A step is stored as ``executing`` before its action runs, under the step chart (#967).

What a crash leaves is read from another instance while a real run waits inside a step:
the stored state is all a process that restarts would have.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest

from sagaz import Saga, SagaConfig, action, compensate
from sagaz.core.exceptions import SagaFailedError, SagaPersistenceError
from sagaz.core.storage.backends.sqlite import SQLiteSagaStorage
from sagaz.core.storage.memory import InMemorySagaStorage


class Order(Saga):
    """``reserve``, then ``charge`` and ``ship`` in parallel; ``charge`` waits to be let go."""

    saga_name = "order"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.inside = asyncio.Event()
        self.go = asyncio.Event()
        self.charged = 0
        self.released = 0
        self.recalled = 0

    @action("reserve")
    async def reserve(self, ctx):
        return {}

    @compensate("reserve")
    async def release(self, ctx):
        self.released += 1

    @action("charge", depends_on=["reserve"])
    async def charge(self, ctx):
        self.charged += 1
        self.inside.set()
        await self.go.wait()
        return {}

    @compensate("charge")
    async def refund(self, ctx): ...

    @action("ship", depends_on=["reserve"])
    async def ship(self, ctx):
        return {}

    @compensate("ship")
    async def recall(self, ctx):
        self.recalled += 1


@pytest.fixture(params=["memory", "sqlite"])
async def storage(request, tmp_path) -> AsyncIterator[Any]:
    if request.param == "memory":
        yield InMemorySagaStorage()
        return
    async with SQLiteSagaStorage(str(tmp_path / "sagas.db")) as made:
        yield made


async def inside_charge(saga: Order, storage: Any) -> asyncio.Task[dict[str, Any]]:
    """Start a run and return once it waits in ``charge``, with ``ship`` stored completed."""
    run = asyncio.create_task(saga.run({}, saga_id="o-1"))
    async with asyncio.timeout(5):
        await saga.inside.wait()
        # ship, the parallel step, completes meanwhile: wait for its save, not a fixed
        # time, which a slow CI runner outlasted (it then showed ship in doubt too).
        while {"name": "ship", "status": "completed"} not in [
            {"name": step["name"], "status": step["status"]}
            for step in (await storage.load_saga_state("o-1") or {}).get("steps", [])
        ]:
            await asyncio.sleep(0.005)
    return run


async def end(saga: Order, run: asyncio.Task[Any]) -> None:
    saga.go.set()
    await run


class TestWhatACrashLeaves:
    async def test_the_running_step_is_in_doubt(self, storage):
        config = SagaConfig(storage=storage, use_step_statechart=True)
        saga = Order(config=config)
        run = await inside_charge(saga, storage)
        other = Order(config=config)
        assert await other.pending_compensations("o-1") == ["ship", "reserve"]
        assert other.get_step_states() == {
            "reserve": "completed",
            "charge": "executing",
            "ship": "completed",
        }
        assert other.in_doubt_steps() == ["charge"]
        await end(saga, run)

    async def test_a_resumed_compensation_leaves_it_alone(self, storage, caplog):
        config = SagaConfig(storage=storage, use_step_statechart=True)
        saga = Order(config=config)
        run = await inside_charge(saga, storage)
        other = Order(config=config)
        with caplog.at_level(logging.WARNING):
            assert (await other.resume_compensation("o-1")).value == "rolled_back"
        assert "steps in doubt, not compensated: ['charge']" in caplog.text
        assert (other.released, other.recalled) == (1, 1)  # not charge: it is in doubt
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)

    async def test_the_stored_state_moves_on_when_it_completes(self, storage):
        config = SagaConfig(storage=storage, use_step_statechart=True)
        saga = Order(config=config)
        await end(saga, await inside_charge(saga, storage))
        assert (await storage.load_saga_state("o-1"))["status"] == "completed"


class _Failing(InMemorySagaStorage):
    """Saves the start, and fails every later save."""

    def __init__(self) -> None:
        super().__init__()
        self.saves = 0

    async def save_saga_state(self, *args: Any, **kwargs: Any) -> None:
        self.saves += 1
        msg = "disk full"
        raise OSError(msg)


class TestWhenTheSaveFails:
    async def test_the_action_does_not_run(self):
        saga = Order(config=SagaConfig(storage=_Failing(), use_step_statechart=True))
        with pytest.raises(SagaFailedError) as raised:
            await saga.run({}, saga_id="o-1")
        assert isinstance(raised.value.__cause__, SagaPersistenceError)
        assert "start of step reserve" in str(raised.value.__cause__)
        assert saga.charged == 0

    async def test_tolerated_it_runs(self):
        storage = _Failing()
        config = SagaConfig(
            storage=storage, use_step_statechart=True, tolerate_persistence_errors=True
        )
        saga = Order(config=config)
        saga.go.set()
        await saga.run({}, saga_id="o-1")
        assert saga.charged == 1


class _Counting(InMemorySagaStorage):
    def __init__(self) -> None:
        super().__init__()
        self.saved: list[str] = []

    async def save_saga_state(self, *args: Any, **kwargs: Any) -> None:
        self.saved.append(str(args[2].value))
        await super().save_saga_state(*args, **kwargs)


@pytest.mark.parametrize(
    ("chart", "saved"),
    [
        # each step's start and end, and the outcome
        (True, ["executing"] * 6 + ["completed"]),
        # the first level, and the outcome
        (False, ["executing", "completed"]),
    ],
)
async def test_what_is_saved(chart, saved):
    """Three steps in two levels (the start, an insert, is not a save)."""
    storage = _Counting()
    saga = Order(config=SagaConfig(storage=storage, use_step_statechart=chart))
    saga.go.set()
    await saga.run({}, saga_id="o-1")
    assert storage.saved == saved
