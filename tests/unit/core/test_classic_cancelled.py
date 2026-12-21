"""Cancelling the classic ``Saga.execute()`` compensates, then raises (#988)."""

from __future__ import annotations

import asyncio
import warnings

import pytest

from sagaz.core.execution.graph import SagaExecutionGraph
from sagaz.core.types import SagaStatus

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    from sagaz.core.saga import Saga as ClassicSaga

pytestmark = pytest.mark.filterwarnings("ignore:sagaz.core.saga.Saga is deprecated")


class Order:
    """``reserve`` then ``charge``, or both in parallel; ``charge`` waits to be let go."""

    def __init__(self, *, slow_release: float = 0.0, charge_fails: bool = False) -> None:
        self.slow_release = slow_release
        self.charge_fails = charge_fails
        self.undone: list[str] = []
        self.in_charge = asyncio.Event()
        self.releasing = asyncio.Event()
        self.reserved = asyncio.Event()

    async def reserve(self, ctx):
        self.reserved.set()
        return "reserved"

    async def release(self, result, ctx):
        self.releasing.set()
        await asyncio.sleep(self.slow_release)
        self.undone.append("reserve")

    async def charge(self, ctx):
        self.in_charge.set()
        if self.charge_fails:
            msg = "declined"
            raise ValueError(msg)
        await asyncio.sleep(60)

    async def uncharge(self, result, ctx):
        self.undone.append("charge")

    async def saga(self, *, parallel: bool = False) -> ClassicSaga:
        saga = ClassicSaga(name="order")
        if not parallel:
            await saga.add_step("reserve", self.reserve, self.release)
            await saga.add_step("charge", self.charge, self.uncharge, max_retries=0)
            return saga

        async def start(ctx):
            return None

        await saga.add_step("start", start, depends_on=[])
        await saga.add_step("reserve", self.reserve, self.release, depends_on=["start"])
        await saga.add_step(
            "charge", self.charge, self.uncharge, max_retries=0, depends_on=["start"]
        )
        return saga


async def cancelled(run: asyncio.Task) -> None:
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run


class TestDuringAStep:
    async def test_sequential(self):
        order = Order()
        saga = await order.saga()
        run = asyncio.create_task(saga.execute())
        await asyncio.wait_for(order.in_charge.wait(), 5)
        await cancelled(run)
        assert order.undone == ["reserve"]  # not charge: it did not complete
        assert saga.status == SagaStatus.ROLLED_BACK

    async def test_parallel_the_step_that_completed_is_compensated(self):
        order = Order()
        saga = await order.saga(parallel=True)
        run = asyncio.create_task(saga.execute())
        await asyncio.wait_for(order.in_charge.wait(), 5)
        await asyncio.wait_for(order.reserved.wait(), 5)
        await asyncio.sleep(0.01)
        await cancelled(run)
        assert order.undone == ["reserve"]
        assert saga.status == SagaStatus.ROLLED_BACK


class TestDuringACompensation:
    async def test_it_finishes(self):
        order = Order(slow_release=0.2, charge_fails=True)
        saga = await order.saga()
        run = asyncio.create_task(saga.execute())
        await asyncio.wait_for(order.releasing.wait(), 5)
        await cancelled(run)
        assert order.undone == ["reserve"]
        assert saga.status == SagaStatus.ROLLED_BACK

    async def test_a_second_cancellation_does_not_stop_it(self):
        order = Order(slow_release=0.2, charge_fails=True)
        saga = await order.saga()
        run = asyncio.create_task(saga.execute())
        await asyncio.wait_for(order.releasing.wait(), 5)
        run.cancel()
        await asyncio.sleep(0.05)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert order.undone == ["reserve"]


async def test_an_outer_timeout_raises_timeout_error():
    order = Order()
    saga = await order.saga()
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await saga.execute()
    assert order.undone == ["reserve"]


class Interruption(BaseException):
    """Not an error, as ``SystemExit``: asyncio would hand a real one to the event loop."""


async def test_the_graph_runner_does_not_take_an_interruption_for_success():
    graph = SagaExecutionGraph()

    async def interrupted(ctx, comp_results=None):
        raise Interruption

    graph.register_compensation("a", interrupted)
    graph.mark_step_executed("a")
    with pytest.raises(Interruption):
        await graph.execute_compensations({})
