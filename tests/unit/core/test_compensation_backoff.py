"""Compensations wait longer between retries than steps, and no wait exceeds a cap (#970)."""

from __future__ import annotations

import asyncio
import time

import pytest

import sagaz.core._backoff as _backoff
from sagaz import Saga, SagaConfig, SagaFailedError, action, compensate
from sagaz.choreography._attempts import attempt
from sagaz.choreography._dispatch import RetryDefaults
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.tenant import TenantContext, TenantQuotas
from sagaz.core.types import SagaStatus


@pytest.fixture
def library_defaults(monkeypatch):
    """The real 0.5 s compensation base; tests/conftest.py lowers it for every other test."""
    monkeypatch.setattr(_backoff, "COMPENSATION_BASE", 0.5)


@pytest.fixture
def waits(monkeypatch):
    """The seconds each retry waits, without waiting."""
    seen: list[float] = []
    sleep = asyncio.sleep

    async def record(seconds, *args, **kwargs):
        seen.append(seconds)
        await sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record)
    return seen


def failing_release(failures: int, calls: list[float]):
    async def release(self, ctx):
        calls.append(time.monotonic())
        if len(calls) <= failures:
            msg = "inventory is down"
            raise ConnectionError(msg)

    return release


def order(release, **compensate_options):
    class Order(Saga):
        saga_name = "order"

        @action("reserve")
        async def reserve(self, ctx): ...

        @action("charge", depends_on=["reserve"], max_retries=0)
        async def charge(self, ctx):
            msg = "declined"
            raise ValueError(msg)

    Order.release = compensate("reserve", **compensate_options)(release)
    return Order


async def test_the_default_outlasts_a_one_second_outage(library_defaults):
    calls: list[float] = []

    async def release(self, ctx):
        calls.append(time.monotonic())
        if calls[-1] - calls[0] < 1:  # down for the first second
            msg = "inventory is down"
            raise ConnectionError(msg)

    with pytest.raises(SagaFailedError) as raised:
        await order(release)().run({})
    assert raised.value.status == SagaStatus.ROLLED_BACK  # it was failed with 10 ms waits
    assert [round(b - a, 1) for a, b in zip(calls, calls[1:], strict=False)] == [0.5, 1.0]


async def test_compensation_waits_double_from_their_own_base(library_defaults, waits):
    calls: list[float] = []
    with pytest.raises(SagaFailedError):
        await order(failing_release(3, calls))().run({})
    assert waits == [0.5, 1.0, 2.0]
    assert len(calls) == 4


async def test_the_config_sets_the_base_and_the_cap(waits):
    calls: list[float] = []
    config = SagaConfig(compensation_backoff_base=0.1, compensation_max_delay=0.15)
    with pytest.raises(SagaFailedError):
        await order(failing_release(3, calls))(config=config).run({})
    assert waits == [0.1, 0.15, 0.15]


async def test_a_compensation_overrides_the_config(waits):
    calls: list[float] = []
    config = SagaConfig(compensation_backoff_base=0.1, compensation_max_delay=0.15)
    saga = order(failing_release(3, calls), retry_backoff_base=2, retry_max_delay=3)
    with pytest.raises(SagaFailedError):
        await saga(config=config).run({})
    assert waits == [2, 3, 3]


async def test_no_step_wait_exceeds_the_cap(waits):
    class Flaky(Saga):
        saga_name = "flaky"
        retry_backoff_base = 1

        @action("call", max_retries=4)
        async def call(self, ctx):
            msg = "down"
            raise ConnectionError(msg)

    with pytest.raises(SagaFailedError):
        await Flaky(config=SagaConfig(retry_max_delay=2)).run({})
    assert waits == [1, 2, 2, 2]


def test_the_cap_holds_however_many_attempts():
    assert _backoff.delay(0.01, 5000) == _backoff.MAX_DELAY
    assert _backoff.delay(0.01, 5000, 2) == 2


async def test_the_tenant_quota_still_caps_compensation_retries(waits):
    calls: list[float] = []
    tenant = TenantContext("acme", quotas=TenantQuotas(max_retries=1))
    with pytest.raises(SagaFailedError):
        await order(failing_release(5, calls), max_retries=5)().run({}, tenant=tenant)
    assert len(calls) == 2  # one retry, not five


@pytest.mark.parametrize("setting", ["retry_backoff_base", "retry_max_delay"])
def test_a_negative_wait_is_refused_where_it_is_declared(setting):
    async def release(self, ctx): ...

    with pytest.raises(SagaDefinitionError, match=f"@compensate\\('reserve'\\): {setting}"):
        compensate("reserve", **{setting: -1})(release)


@pytest.mark.parametrize(
    "setting", ["retry_max_delay", "compensation_backoff_base", "compensation_max_delay"]
)
def test_a_negative_config_wait_is_refused(setting):
    with pytest.raises(ValueError, match=f"SagaConfig.{setting}"):
        SagaConfig(**{setting: -1})


async def test_add_step_takes_the_same_options(waits):
    calls: list[float] = []

    async def reserve(ctx): ...

    async def charge(ctx):
        msg = "declined"
        raise ValueError(msg)

    async def release(ctx):
        calls.append(time.monotonic())
        if len(calls) <= 2:
            msg = "down"
            raise ConnectionError(msg)

    saga = Saga(name="imperative")
    saga.add_step(
        "reserve", reserve, release, compensation_backoff_base=0.2, compensation_max_delay=0.3
    )
    saga.add_step("charge", charge, depends_on=["reserve"], max_retries=0)
    with pytest.raises(SagaFailedError):
        await saga.run({})
    assert waits == [0.2, 0.3]
    with pytest.raises(SagaDefinitionError, match="compensation_max_delay"):
        Saga(name="bad").add_step("x", reserve, compensation_max_delay=-1)


async def test_choreography_compensations_have_the_longer_base(library_defaults, waits):
    async def failing():
        msg = "down"
        raise ConnectionError(msg)

    with pytest.raises(ConnectionError):
        await attempt(
            failing, max_retries=3, timeout_seconds=None, retry_backoff_base=None, what="undo"
        )
    assert waits == [0.5, 1.0, 2.0]
    waits.clear()
    with pytest.raises(ConnectionError):
        await attempt(
            failing, max_retries=2, timeout_seconds=None, retry_backoff_base=40, what="handler"
        )
    assert waits == [30, 30]  # capped
    assert RetryDefaults().undo[2] is None  # the compensation default, resolved when waiting
    assert RetryDefaults(compensation_backoff_base=1).undo[2] == 1
    with pytest.raises(ValueError, match="compensation_backoff_base"):
        RetryDefaults(compensation_backoff_base=-1)
