"""``@compensate(when="started")`` undoes a step that started but did not complete (#968)."""

from __future__ import annotations

import asyncio
import logging

import pytest

from sagaz import (
    RecoveryAction,
    Saga,
    SagaConfig,
    SagaFailedError,
    action,
    compensate,
    forward_recovery,
)
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage.memory import InMemorySagaStorage
from sagaz.core.types import SagaStatus

CHARTS = pytest.mark.parametrize("chart", [False, True], ids=["plain", "chart"])


def order(log: list[str], *, when: str = "started", charge=None, **charge_options):
    """reserve, then charge (which fails as given), each with a compensation."""

    async def failing_charge(self, ctx):
        log.append("charge")
        msg = "the reply was lost"
        raise ConnectionError(msg)

    class Order(Saga):
        saga_name = "order"

        @action("reserve")
        async def reserve(self, ctx):
            log.append("reserve")

        @compensate("reserve")
        async def release(self, ctx):
            log.append("release")

    options = {"depends_on": ["reserve"], "max_retries": 0, **charge_options}
    Order.charge = action("charge", **options)(charge or failing_charge)

    async def refund(self, ctx):
        log.append("refund")

    Order.refund = compensate("charge", when=when)(refund)
    return Order


async def run(saga: Saga, **kwargs) -> SagaStatus:
    with pytest.raises(SagaFailedError) as raised:
        await saga.run({}, **kwargs)
    return raised.value.status


@CHARTS
async def test_a_step_that_raised_is_undone_first(chart):
    log: list[str] = []
    status = await run(order(log)(use_step_statechart=chart))
    assert status == SagaStatus.ROLLED_BACK
    assert log == ["reserve", "charge", "refund", "release"]  # dependency order


@CHARTS
async def test_the_default_leaves_it_alone(chart):
    log: list[str] = []
    await run(order(log, when="completed")(use_step_statechart=chart))
    assert log == ["reserve", "charge", "release"]


@CHARTS
async def test_a_step_that_timed_out_is_undone(chart):
    log: list[str] = []

    async def slow(self, ctx):
        log.append("charge")
        await asyncio.sleep(5)

    await run(order(log, charge=slow, timeout_seconds=0.05)(use_step_statechart=chart))
    assert "refund" in log


async def test_a_step_cancelled_by_a_parallel_failure_is_undone():
    log: list[str] = []
    started = asyncio.Event()

    class Parallel(Saga):
        saga_name = "parallel"

        @action("charge", max_retries=0)
        async def charge(self, ctx):
            log.append("charge")
            started.set()
            await asyncio.sleep(5)

        @compensate("charge", when="started")
        async def refund(self, ctx):
            log.append("refund")

        @action("ship", max_retries=0)
        async def ship(self, ctx):
            await started.wait()
            msg = "no carrier"
            raise ValueError(msg)

    config = SagaConfig(failure_strategy="FAIL_FAST")
    await run(Parallel(config=config))
    assert log == ["charge", "refund"]


async def test_a_step_that_never_started_is_not_undone():
    log: list[str] = []

    class Order(Saga):
        saga_name = "order"

        @action("reserve", max_retries=0)
        async def reserve(self, ctx):
            msg = "out of stock"
            raise ValueError(msg)

        @action("charge", depends_on=["reserve"])
        async def charge(self, ctx):
            log.append("charge")

        @compensate("charge", when="started")
        async def refund(self, ctx):
            log.append("refund")

    await run(Order())
    assert log == []


async def test_add_step_offers_the_option():
    log: list[str] = []

    async def charge(ctx):
        log.append("charge")
        msg = "lost"
        raise ConnectionError(msg)

    async def refund(ctx):
        log.append("refund")

    saga = Saga(name="imperative")
    saga.add_step("charge", charge, refund, max_retries=0, compensation_when="started")
    await run(saga)
    assert log == ["charge", "refund"]
    with pytest.raises(SagaDefinitionError, match="when must be one of"):
        Saga(name="bad").add_step("x", charge, refund, compensation_when="always")


def test_an_unknown_when_is_refused():
    async def refund(self, ctx): ...

    with pytest.raises(SagaDefinitionError, match=r"@compensate\('charge'\): when"):
        compensate("charge", when="always")(refund)


@CHARTS
async def test_a_pivot_that_failed_is_undone(chart):
    """It did not complete, so it is no point of no return yet."""
    log: list[str] = []
    saga = order(log, pivot=True)(use_step_statechart=chart)
    assert await run(saga) == SagaStatus.ROLLED_BACK
    assert log == ["reserve", "charge", "refund", "release"]


async def test_a_step_forward_recovery_skipped_is_not_undone():
    log: list[str] = []

    class Order(Saga):
        saga_name = "order"

        @action("reserve", pivot=True)
        async def reserve(self, ctx):
            log.append("reserve")

        @action("notify", depends_on=["reserve"], max_retries=0)
        async def notify(self, ctx):
            log.append("notify")
            msg = "mail server down"
            raise ConnectionError(msg)

        @compensate("notify", when="started")
        async def unnotify(self, ctx):
            log.append("unnotify")

        @forward_recovery("notify")
        async def skip_it(self, ctx, error):
            return RecoveryAction.SKIP

        @action("close", depends_on=["notify"], max_retries=0)
        async def close(self, ctx):
            msg = "ledger down"
            raise ValueError(msg)

        @forward_recovery("close")
        async def undo_all(self, ctx, error):
            return RecoveryAction.COMPENSATE_PIVOT

    await run(Order())
    assert "unnotify" not in log  # SKIP leaves the step without a compensation


async def test_a_key_left_in_doubt_is_not_undone():
    """The step never ran here: what happened belongs to the run holding the key."""
    log: list[str] = []
    storage = InMemorySagaStorage()
    holding = asyncio.Event()
    release = asyncio.Event()

    def charge_saga(name):
        class Charge(Saga):
            saga_name = name

            @action("charge", idempotency_key="charge-{order}", max_retries=0)
            async def charge(self, ctx):
                log.append(f"charge by {name}")
                holding.set()
                await release.wait()

            @compensate("charge", when="started")
            async def refund(self, ctx):
                log.append(f"refund by {name}")

        return Charge

    config = SagaConfig(storage=storage)
    first = asyncio.create_task(charge_saga("first")(config=config).run({"order": 1}))
    await holding.wait()
    with pytest.raises(SagaFailedError):
        await charge_saga("second")(config=config).run({"order": 1})
    release.set()
    await first
    assert "refund by second" not in log


async def test_a_resumed_compensation_undoes_a_covered_step_left_executing(caplog):
    """After a crash the step chart says executing; a covered step is undone, not in doubt."""
    log: list[str] = []
    inside, go = asyncio.Event(), asyncio.Event()

    class Order(Saga):
        saga_name = "order"

        @action("reserve")
        async def reserve(self, ctx):
            log.append("reserve")

        @compensate("reserve")
        async def release(self, ctx):
            log.append("release")

        @action("charge", depends_on=["reserve"], max_retries=0)
        async def charge(self, ctx):
            inside.set()
            await go.wait()

        @compensate("charge", when="started")
        async def refund(self, ctx):
            log.append("refund")

    config = SagaConfig(storage=InMemorySagaStorage(), use_step_statechart=True)
    crashed = asyncio.create_task(Order(config=config).run({}, saga_id="o-1"))
    await inside.wait()  # the process dies here; another one resumes
    other = Order(config=config)
    assert await other.pending_compensations("o-1") == ["charge", "reserve"]
    with caplog.at_level(logging.WARNING):
        assert (await other.resume_compensation("o-1")).value == "rolled_back"
    assert "steps in doubt" not in caplog.text
    assert log == ["reserve", "refund", "release"]
    crashed.cancel()
    await asyncio.gather(crashed, return_exceptions=True)
