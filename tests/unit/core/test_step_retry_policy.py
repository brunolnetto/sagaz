"""A step's retry policy: permanent errors, the error's own delay, a slow phase, a metric (#973)."""

from __future__ import annotations

import asyncio

import pytest

from sagaz import (
    PermanentError,
    RecoveryAction,
    RetryPolicy,
    Saga,
    SagaFailedError,
    action,
    compensate,
    forward_recovery,
)
from sagaz.core import retry as retry_module
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.types import SagaStatus


@pytest.fixture
def waits(monkeypatch):
    seen: list[float] = []
    sleep = asyncio.sleep

    async def record(seconds, *args, **kwargs):
        seen.append(seconds)
        await sleep(0)

    monkeypatch.setattr(asyncio, "sleep", record)
    return seen


class CardDeclinedError(PermanentError): ...


class DeclinedError(ValueError): ...


class NotRetryableError(Exception):
    retryable = False


class TooManyRequestsError(Exception):
    def __init__(self, retry_after):
        super().__init__("slow down")
        self.retry_after = retry_after


def failing(errors, **step_options):
    """A saga whose only step raises *errors* in turn, the last one ever after; ``None``
    is an attempt that succeeds."""
    attempts: list[int] = []
    queue = list(errors)

    class Order(Saga):
        saga_name = "order"

        @action("charge", **step_options)
        async def charge(self, ctx):
            attempts.append(1)
            error = queue.pop(0) if len(queue) > 1 else queue[0]
            if error is not None:
                raise error

    return Order, attempts


@pytest.mark.parametrize(
    ("error", "options"),
    [
        (CardDeclinedError("declined"), {}),
        (NotRetryableError("no"), {}),
        (DeclinedError("declined"), {"retry": RetryPolicy(permanent=(DeclinedError,))}),
    ],
)
async def test_a_permanent_error_is_not_retried(error, options, waits):
    saga, attempts = failing([error], **(options or {"max_retries": 3}))
    with pytest.raises(SagaFailedError) as raised:
        await saga().run({})
    assert raised.value.status == SagaStatus.ROLLED_BACK
    assert len(attempts) == 1
    assert waits == []


async def test_a_permanent_error_goes_to_forward_recovery_at_once(waits):
    asked: list[str] = []

    class Order(Saga):
        saga_name = "order"

        @action("reserve")
        async def reserve(self, ctx): ...

        @compensate("reserve")
        async def release(self, ctx): ...

        @action("charge", depends_on=["reserve"], pivot=True)
        async def charge(self, ctx): ...

        @action("ship", depends_on=["charge"], max_retries=5)
        async def ship(self, ctx):
            msg = "no carrier"
            raise CardDeclinedError(msg)

        @forward_recovery("ship")
        async def handle(self, ctx, error):
            asked.append(type(error).__name__)
            return RecoveryAction.MANUAL_INTERVENTION

    with pytest.raises(SagaFailedError):
        await Order().run({})
    assert asked == ["CardDeclinedError"]
    assert waits == []


async def test_the_error_sets_the_next_wait_only(waits):
    saga, attempts = failing(
        [TooManyRequestsError(2), ConnectionError("down"), ConnectionError("down"), None],
        max_retries=3,
    )
    saga.retry_backoff_base = 0.1
    await saga().run({})
    assert waits == [2, 0.2, 0.4]  # Retry-After, then the backoff resumes (0.1 * 2**n)
    assert len(attempts) == 4


async def test_the_error_delay_never_exceeds_the_cap_nor_the_attempts(waits):
    saga, attempts = failing(
        [TooManyRequestsError(120)], retry=RetryPolicy(max_retries=2, max_delay=5)
    )
    with pytest.raises(SagaFailedError):
        await saga().run({})
    assert waits == [5, 5]
    assert len(attempts) == 3


async def test_a_slow_phase_follows_the_fast_one(waits):
    policy = RetryPolicy(max_retries=5, base=0.1, fast_retries=2, slow_interval=10)
    saga, _ = failing([ConnectionError("down")], retry=policy)
    with pytest.raises(SagaFailedError):
        await saga().run({})
    assert waits == [0.1, 0.2, 10, 10, 10]


async def test_the_policy_base_and_cap_override_the_saga(waits):
    saga, _ = failing(
        [ConnectionError("down")], retry=RetryPolicy(max_retries=4, base=1, max_delay=3)
    )
    with pytest.raises(SagaFailedError):
        await saga().run({})
    assert waits == [1, 2, 3, 3]


async def test_each_retry_is_counted(waits):
    pytest.importorskip("prometheus_client")
    counter = retry_module.STEP_RETRIES
    assert counter is not None
    before = counter.labels(saga_name="order", step_name="charge")._value.get()
    saga, _ = failing([ConnectionError("down"), ConnectionError("down"), None], max_retries=3)
    await saga().run({})
    assert counter.labels(saga_name="order", step_name="charge")._value.get() == before + 2


async def test_add_step_takes_a_policy(waits):
    attempts: list[int] = []

    async def charge(ctx):
        attempts.append(1)
        msg = "declined"
        raise DeclinedError(msg)

    saga = Saga(name="imperative")
    saga.add_step("charge", charge, retry=RetryPolicy(max_retries=3, permanent=(DeclinedError,)))
    with pytest.raises(SagaFailedError):
        await saga.run({})
    assert attempts == [1]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"max_retries": -1}, "RetryPolicy.max_retries"),
        ({"base": -1}, "RetryPolicy.base"),
        ({"max_delay": -1}, "RetryPolicy.max_delay"),
        ({"fast_retries": 2}, "fast_retries and slow_interval go together"),
        ({"slow_interval": 2}, "fast_retries and slow_interval go together"),
        ({"permanent": (ValueError, "nope")}, "must be exception types"),
    ],
)
def test_an_invalid_policy_is_refused(options, message):
    with pytest.raises(SagaDefinitionError, match=message):
        RetryPolicy(**options)


def test_max_retries_is_given_once():
    async def charge(self, ctx): ...

    with pytest.raises(SagaDefinitionError, match="not both"):
        action("charge", max_retries=2, retry=RetryPolicy(max_retries=3))(charge)
    with pytest.raises(SagaDefinitionError, match="retry"):
        action("charge", retry="fast")(charge)

    async def step(ctx): ...

    with pytest.raises(SagaDefinitionError, match="not both"):
        Saga(name="x").add_step("a", step, max_retries=1, retry=RetryPolicy(max_retries=2))


async def test_the_policy_max_retries_applies(waits):
    saga, attempts = failing([ConnectionError("down")], retry=RetryPolicy(max_retries=1))
    with pytest.raises(SagaFailedError):
        await saga().run({})
    assert len(attempts) == 2


def test_a_bool_or_negative_retry_after_is_ignored():
    policy = RetryPolicy()
    for value in (True, -1, "2"):
        error = TooManyRequestsError(value)
        assert policy.wait(0, error, 0.5, 30) == 0.5
