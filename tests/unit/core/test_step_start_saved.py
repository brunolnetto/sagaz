"""A step is stored as ``executing`` in the saga log before its action runs (#967).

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
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore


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
async def log(request, tmp_path) -> AsyncIterator[Any]:
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    async with SQLiteSagaLogStore(str(tmp_path / "log.db")) as made:
        yield made


async def inside_charge(saga: Order, log: Any) -> asyncio.Task[dict[str, Any]]:
    """Start a run and return once it waits in ``charge``, with ``ship`` stored completed."""
    run = asyncio.create_task(saga.run({}, saga_id="o-1"))
    async with asyncio.timeout(5):
        await saga.inside.wait()
        # ship, the parallel step, completes meanwhile: wait for its write, not a fixed
        # time, which a slow CI runner outlasted (it then showed ship in doubt too).
        while ("ship", "completed") not in [
            (a.name, a.status) for a in await log.activities("o-1")
        ]:
            await asyncio.sleep(0.005)
    return run


async def end(saga: Order, run: asyncio.Task[Any]) -> None:
    saga.go.set()
    await run


class TestWhatACrashLeaves:
    async def test_the_running_step_is_in_doubt(self, log):
        config = SagaConfig(saga_log=log, use_step_statechart=True)
        saga = Order(config=config)
        run = await inside_charge(saga, log)
        other = Order(config=config)
        assert await other.pending_compensations("o-1") == ["ship", "reserve"]
        assert other.get_step_states() == {
            "reserve": "completed",
            "charge": "executing",
            "ship": "completed",
        }
        assert other.in_doubt_steps() == ["charge"]
        await end(saga, run)

    async def test_a_resumed_compensation_leaves_it_alone(self, log, caplog):
        config = SagaConfig(saga_log=log, use_step_statechart=True)
        saga = Order(config=config)
        run = await inside_charge(saga, log)
        other = Order(config=config)
        with caplog.at_level(logging.WARNING):
            assert (await other.resume_compensation("o-1")).value == "rolled_back"
        assert "steps in doubt, not compensated: ['charge']" in caplog.text
        assert (other.released, other.recalled) == (1, 1)  # not charge: it is in doubt
        run.cancel()
        await asyncio.gather(run, return_exceptions=True)

    async def test_the_stored_state_moves_on_when_it_completes(self, log):
        config = SagaConfig(saga_log=log, use_step_statechart=True)
        saga = Order(config=config)
        await end(saga, await inside_charge(saga, log))
        assert (await log.get_transaction("o-1")).status == "completed"
        assert {a.name: a.status for a in await log.activities("o-1")}["charge"] == "completed"


def _starts(batch: Any) -> list[str]:
    """The steps *batch* stores as started: alone on 3.x, with the transition on the shell."""
    return [a.name for a in batch.activities if a.status == "executing"]


class _Failing(InMemorySagaLogStore):
    """Fails every write that stores the start of a step."""

    async def write(self, batch: Any) -> Any:
        if _starts(batch):
            msg = "disk full"
            raise OSError(msg)
        return await super().write(batch)


class TestWhenTheSaveFails:
    async def test_the_action_does_not_run(self):
        saga = Order(config=SagaConfig(saga_log=_Failing(), use_step_statechart=True))
        with pytest.raises((SagaFailedError, SagaPersistenceError)) as raised:
            await saga.run({}, saga_id="o-1")
        # 3.x writes the start alone, and fails the run; the kernel shell writes it with
        # SagaStarted, so the run does not start at all. Either way nothing ran.
        refused = (
            raised.value.__cause__ if isinstance(raised.value, SagaFailedError) else raised.value
        )
        assert isinstance(refused, SagaPersistenceError)
        assert "start of step reserve" in str(refused) or refused.phase == "record SagaStarted"
        assert saga.charged == 0

    async def test_tolerated_it_runs(self):
        config = SagaConfig(
            saga_log=_Failing(), use_step_statechart=True, tolerate_persistence_errors=True
        )
        saga = Order(config=config)
        saga.go.set()
        await saga.run({}, saga_id="o-1")
        assert saga.charged == 1


class _Counting(InMemorySagaLogStore):
    def __init__(self) -> None:
        super().__init__()
        self.started: list[str] = []

    async def write(self, batch: Any) -> Any:
        self.started += _starts(batch)
        return await super().write(batch)


@pytest.mark.parametrize(("chart", "started"), [(True, ["reserve", "charge", "ship"]), (False, [])])
async def test_a_start_is_written_only_under_the_step_chart(chart, started):
    log = _Counting()
    saga = Order(config=SagaConfig(saga_log=log, use_step_statechart=chart))
    saga.go.set()
    await saga.run({}, saga_id="o-1")
    assert sorted(log.started) == sorted(started)
