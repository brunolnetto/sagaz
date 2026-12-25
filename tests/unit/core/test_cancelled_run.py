"""Cancelling ``saga.run()`` compensates, then raises ``CancelledError`` (#969)."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from sagaz import Saga, SagaConfig, action, compensate
from sagaz.core._cancellation import uninterrupted
from sagaz.core.exceptions import SagaCancelledError, SagaFailedError
from sagaz.core.storage.saga_log import InMemorySagaLogStore


class Order(Saga):
    """``reserve``, ``pay`` (a pivot when asked), then ``charge``, which waits to be let go."""

    saga_name = "order"

    def __init__(self, *args: Any, slow_release: float = 0.0, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.slow_release = slow_release
        self.undone: list[str] = []
        self.in_charge = asyncio.Event()
        self.releasing = asyncio.Event()

    @action("reserve")
    async def reserve(self, ctx):
        return {}

    @compensate("reserve")
    async def release(self, ctx):
        self.releasing.set()
        await asyncio.sleep(self.slow_release)
        self.undone.append("reserve")

    @action("pay", depends_on=["reserve"])
    async def pay(self, ctx):
        return {}

    @compensate("pay")
    async def refund(self, ctx):
        self.undone.append("pay")

    @action("charge", depends_on=["pay"], max_retries=0)
    async def charge(self, ctx):
        self.in_charge.set()
        await asyncio.sleep(60)

    @compensate("charge")
    async def uncharge(self, ctx):
        self.undone.append("charge")


class PivotOrder(Saga):
    """``pay`` is a pivot: once it completed, it and ``reserve`` stay done."""

    saga_name = "pivot_order"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.undone: list[str] = []
        self.in_charge = asyncio.Event()

    @action("reserve")
    async def reserve(self, ctx):
        return {}

    @compensate("reserve")
    async def release(self, ctx):
        self.undone.append("reserve")

    @action("pay", depends_on=["reserve"], pivot=True)
    async def pay(self, ctx):
        return {}

    @action("charge", depends_on=["pay"], max_retries=0)
    async def charge(self, ctx):
        self.in_charge.set()
        await asyncio.sleep(60)

    @compensate("charge")
    async def uncharge(self, ctx):
        self.undone.append("charge")


class Failing(Order):
    """``charge`` fails at once: the saga compensates, slowly."""

    saga_name = "failing"

    @action("charge", depends_on=["pay"], max_retries=0)
    async def charge(self, ctx):
        msg = "declined"
        raise ValueError(msg)


class Heard:
    def __init__(self) -> None:
        self.failed: list[BaseException] = []

    async def on_saga_failed(self, name, saga_id, ctx, error) -> None:
        self.failed.append(error)


def configured(**options: Any) -> tuple[SagaConfig, InMemorySagaLogStore]:
    log = InMemorySagaLogStore()
    return SagaConfig(saga_log=log, **options), log


async def stored(log: InMemorySagaLogStore) -> str:
    return (await log.get_transaction("o-1")).status


async def cancelled(run: asyncio.Task[Any]) -> None:
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run


class TestDuringAStep:
    @pytest.mark.parametrize("chart", [False, True])
    async def test_the_completed_steps_are_compensated(self, chart):
        config, storage = configured(use_step_statechart=chart)
        saga = Order(config=config)
        run = asyncio.create_task(saga.run({}, saga_id="o-1"))
        await asyncio.wait_for(saga.in_charge.wait(), 5)
        await cancelled(run)
        assert saga.undone == ["pay", "reserve"]  # not charge: it did not complete
        assert await stored(storage) == "rolled_back"

    async def test_the_listeners_hear_why(self):
        heard = Heard()
        config, _ = configured()
        saga = Order(config=config)
        saga._instance_listeners = [heard]
        run = asyncio.create_task(saga.run({}, saga_id="o-1"))
        await asyncio.wait_for(saga.in_charge.wait(), 5)
        await cancelled(run)
        (failure,) = heard.failed
        assert isinstance(failure, SagaFailedError)
        assert isinstance(failure.__cause__, SagaCancelledError)
        assert failure.status.value == "rolled_back"

    async def test_an_outer_timeout_raises_timeout_error(self):
        config, storage = configured()
        saga = Order(config=config)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(None) as deadline:

                async def expire_in_charge() -> None:  # not a fixed delay: slow runners (#969)
                    await saga.in_charge.wait()
                    deadline.reschedule(asyncio.get_running_loop().time())

                watcher = asyncio.create_task(expire_in_charge())
                await saga.run({}, saga_id="o-1")
        await watcher
        assert saga.undone == ["pay", "reserve"]
        assert await stored(storage) == "rolled_back"

    async def test_after_a_pivot_the_pivot_and_its_ancestors_stay(self):
        config, storage = configured()
        saga = PivotOrder(config=config)
        run = asyncio.create_task(saga.run({}, saga_id="o-1"))
        await asyncio.wait_for(saga.in_charge.wait(), 5)
        await cancelled(run)
        assert saga.undone == []
        assert await stored(storage) == "partially_committed"


class TestDuringACompensation:
    async def test_it_finishes_and_so_do_the_others(self):
        config, storage = configured()
        saga = Failing(config=config, slow_release=0.2)
        run = asyncio.create_task(saga.run({}, saga_id="o-1"))
        await asyncio.wait_for(saga.releasing.wait(), 5)
        await cancelled(run)
        assert saga.undone == ["pay", "reserve"]
        assert await stored(storage) == "rolled_back"

    async def test_a_second_cancellation_does_not_stop_it(self):
        config, storage = configured()
        saga = Failing(config=config, slow_release=0.2)
        run = asyncio.create_task(saga.run({}, saga_id="o-1"))
        await asyncio.wait_for(saga.releasing.wait(), 5)
        run.cancel()
        await asyncio.sleep(0.05)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        assert saga.undone == ["pay", "reserve"]
        assert await stored(storage) == "rolled_back"


async def test_a_deadline_still_raises_saga_failed_error():
    config, storage = configured()
    saga = Order(config=config)
    with pytest.raises(SagaFailedError):
        await saga.run({}, saga_id="o-1", deadline=0.1)
    assert await stored(storage) == "rolled_back"


class TestUninterrupted:
    async def test_it_returns_the_result(self):
        async def work() -> int:
            return 7

        assert await uninterrupted(work()) == 7

    async def test_an_error_of_the_work_is_raised(self):
        async def work() -> None:
            msg = "boom"
            raise ValueError(msg)

        with pytest.raises(ValueError, match="boom"):
            await uninterrupted(work())

    async def test_the_work_cancelling_itself(self):
        async def work() -> None:
            raise asyncio.CancelledError

        with pytest.raises(asyncio.CancelledError):
            await uninterrupted(work())


class Interruption(BaseException):
    """Not an error, as ``SystemExit``: asyncio would hand a real one to the event loop."""


async def test_an_interruption_in_a_compensation_is_not_a_compensated_step():
    """It ends the compensation: the saga is not stored as rolled back."""

    class Interrupted(Failing):
        saga_name = "interrupted"

        @compensate("pay")
        async def refund(self, ctx):
            raise Interruption

    config, storage = configured()
    saga = Interrupted(config=config)
    with pytest.raises(Interruption):
        await saga.run({}, saga_id="o-1")
    assert saga.undone == []  # reserve, after pay, was not reached
    assert await stored(storage) == "compensating"  # started, never ended: resumable
