"""Choreography handlers retry as orchestrated steps do (#1021).

A ``RetryPolicy`` per handler, the engine's cap on every wait, a compensation's own
waits, and ``@compensate(when="started")``.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from prometheus_client import REGISTRY

import sagaz.choreography._attempts as _attempts
import sagaz.choreography._compensation as _compensation
from sagaz import PermanentError, RetryPolicy
from sagaz.choreography import (
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
    compensate,
    on_event,
)
from sagaz.choreography._dispatch import LEASE_MARGIN, RetryDefaults
from sagaz.core.exceptions import SagaDefinitionError


class DeclinedError(Exception):
    """A card that will stay declined."""


class ThrottledError(Exception):
    def __init__(self, after: float) -> None:
        super().__init__("slow down")
        self.retry_after = after


class Orders(ChoreographedSaga):
    """Starts transactions; nothing to undo."""


class Inventory(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="inventory")
        self.released: list[str] = []

    @on_event("order.created")
    async def reserve(self, event: Event) -> None:
        await self.emit("inventory.reserved", dict(event.data))

    @compensate("order.created")
    async def release(self, event: Event) -> None:
        self.released.append(event.data["order_id"])


class Payments(ChoreographedSaga):
    """Charges; raises what ``errors`` holds, one per attempt, then succeeds."""

    def __init__(self, errors: list[Exception]) -> None:
        super().__init__(name="payments")
        self.errors = errors
        self.calls = 0
        self.refunded: list[str] = []

    @on_event(
        "inventory.reserved",
        max_retries=1,
        retry=RetryPolicy(max_retries=4, permanent=(DeclinedError,)),
    )
    async def charge(self, event: Event) -> None:
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        await self.emit("order.shipped", event.data)

    @compensate("inventory.reserved")
    async def refund(self, event: Event) -> None:
        self.refunded.append(event.data["order_id"])


class Stack:
    def __init__(
        self, payments: ChoreographedSaga, inventory: Inventory | None = None, **engine: Any
    ) -> None:
        self.bus = EventBus()
        self.engine = ChoreographyEngine(
            self.bus, completion_events={"order.shipped"}, retry_backoff_base=0, **engine
        )
        self.tracker = ChoreographyTracker(self.bus, completion_events={"order.shipped"})
        self.orders, self.payments = Orders(name="orders"), payments
        self.inventory = inventory or Inventory()
        for participant in (self.orders, self.inventory, self.payments):
            self.engine.register(participant)

    async def __aenter__(self) -> Stack:
        await self.tracker.start()
        await self.engine.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.engine.stop()
        await self.tracker.stop()

    async def run(self) -> str:
        first = await self.orders.begin("order.created", {"order_id": "o-1"})
        return (await self.tracker.status(first.saga_id)).status


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """The seconds each retry waited, without waiting."""
    seen: list[float] = []

    class Clock:
        @staticmethod
        async def sleep(seconds: float) -> None:
            seen.append(seconds)

        wait_for = staticmethod(_attempts.asyncio.wait_for)

    monkeypatch.setattr(_attempts, "asyncio", Clock)
    return seen


def retries(participant: str, event_type: str) -> float:
    labels = {"participant": participant, "event_type": event_type}
    return REGISTRY.get_sample_value("sagaz_choreography_handler_retries_total", labels) or 0.0


class TestHandlerPolicy:
    async def test_its_max_retries_wins_and_retries_are_counted(self, waits):
        before = retries("payments", "inventory.reserved")
        payments = Payments([RuntimeError("timeout")] * 3)
        async with Stack(payments) as stack:
            assert await stack.run() == "completed"
        assert payments.calls == 4  # the policy's 4 retries, not the handler's 1
        assert retries("payments", "inventory.reserved") - before == 3

    async def test_a_permanent_error_is_not_retried(self, waits):
        payments = Payments([DeclinedError("declined")])
        async with Stack(payments) as stack:
            assert await stack.run() != "completed"
        assert payments.calls == 1
        assert waits == []
        assert stack.inventory.released == ["o-1"]  # the transaction was compensated

    @pytest.mark.parametrize(
        "error", [PermanentError("gone"), type("Fatal", (Exception,), {"retryable": False})()]
    )
    async def test_without_a_policy_permanent_errors_still_count(self, waits, error):
        class Plain(Payments):
            @on_event("inventory.reserved", max_retries=3)
            async def charge(self, event: Event) -> None:
                await Payments.charge(self, event)

        payments = Plain([error])
        async with Stack(payments) as stack:
            await stack.run()
        assert payments.calls == 1

    async def test_retry_after_sets_the_wait_and_the_cap_bounds_it(self, waits):
        payments = Payments([ThrottledError(7), ThrottledError(90)])
        async with Stack(payments, retry_max_delay=20) as stack:
            assert await stack.run() == "completed"
        assert waits == [7, 20]

    async def test_the_slow_phase(self, waits):
        class Slow(Payments):
            @on_event(
                "inventory.reserved",
                retry=RetryPolicy(max_retries=4, base=1, fast_retries=1, slow_interval=5),
            )
            async def charge(self, event: Event) -> None:
                await Payments.charge(self, event)

        async with Stack(Slow([RuntimeError()] * 3)) as stack:
            assert await stack.run() == "completed"
        assert waits == [1, 5, 5]

    async def test_the_imperative_style_takes_a_policy(self, waits):
        calls: list[int] = []

        async def charge(event: Event, participant: ChoreographedSaga) -> None:
            calls.append(1)
            raise DeclinedError

        payments = ChoreographedSaga(name="payments").on(
            "inventory.reserved",
            charge,
            retry=RetryPolicy(max_retries=5, permanent=(DeclinedError,)),
        )
        async with Stack(payments) as stack:
            await stack.run()
        assert calls == [1]


class TestCap:
    async def test_engine_cap_bounds_backoff(self, waits):
        class Steep(Payments):
            @on_event("inventory.reserved", retry=RetryPolicy(max_retries=3, base=10))
            async def charge(self, event: Event) -> None:
                await Payments.charge(self, event)

        async with Stack(Steep([RuntimeError()] * 3), retry_max_delay=15) as stack:
            assert await stack.run() == "completed"
        assert waits == [10, 15, 15]

    def test_the_cap_must_be_a_number(self):
        with pytest.raises(ValueError, match="retry_max_delay"):
            ChoreographyEngine(EventBus(), retry_max_delay=-1)

    def test_a_policy_makes_the_delivery_lease_long_enough(self):
        defaults = RetryDefaults(timeout_seconds=10, retry_max_delay=20)
        assert defaults.lease(4, 10, longest=20) == timedelta(
            seconds=5 * 10 + 4 * 20 + LEASE_MARGIN
        )


class TestCompensationWaits:
    @pytest.fixture
    def seen(self, monkeypatch) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = []
        real = _compensation.attempt

        async def spy(run, **kwargs):
            calls.append(kwargs)
            return await real(run, **kwargs)

        monkeypatch.setattr(_compensation, "attempt", spy)
        return calls

    async def test_its_own_base_and_cap(self, waits, seen):
        class Inv(Inventory):
            @compensate("order.created", retry_backoff_base=2, retry_max_delay=9)
            async def release(self, event: Event) -> None:
                await Inventory.release(self, event)

        async with Stack(Payments([DeclinedError()]), Inv(), retry_max_delay=25) as stack:
            await stack.run()
        mine = [c for c in seen if "compensating 'order.created'" in c["what"]]
        assert [(c["retry_backoff_base"], c["max_delay"]) for c in mine] == [(2, 9)]

    async def test_otherwise_the_engines(self, waits, seen):
        async with Stack(Payments([DeclinedError()]), retry_max_delay=25) as stack:
            await stack.run()
        mine = [c for c in seen if "compensating 'order.created'" in c["what"]]
        assert [(c["retry_backoff_base"], c["max_delay"]) for c in mine] == [(None, 25)]

    def test_they_are_checked(self):
        with pytest.raises(SagaDefinitionError, match="retry_max_delay"):
            compensate("x", retry_max_delay=-1)
        with pytest.raises(SagaDefinitionError, match="when"):
            compensate("x", when="maybe")
        with pytest.raises(SagaDefinitionError, match="RetryPolicy"):
            on_event("x", retry=3)


class TestStarted:
    async def test_a_handler_that_raised_is_undone(self, waits):
        class Charging(Payments):
            @on_event("inventory.reserved", max_retries=0)
            async def charge(self, event: Event) -> None:
                self.calls += 1
                msg = "the bank timed out after taking the money"
                raise RuntimeError(msg)

            @compensate("inventory.reserved", when="started")
            async def refund(self, event: Event) -> None:
                self.refunded.append(event.data["order_id"])

        payments = Charging([])
        async with Stack(payments) as stack:
            assert await stack.run() != "completed"
        assert payments.refunded == ["o-1"]
        assert stack.inventory.released == ["o-1"]

    async def test_by_default_it_is_not(self, waits):
        class Charging(Payments):
            @on_event("inventory.reserved", max_retries=0)
            async def charge(self, event: Event) -> None:
                raise RuntimeError

        payments = Charging([])
        async with Stack(payments) as stack:
            await stack.run()
        assert payments.refunded == []
        assert stack.inventory.released == ["o-1"]

    async def test_the_imperative_style(self, waits):
        refunded: list[str] = []

        async def charge(event: Event, participant: ChoreographedSaga) -> None:
            raise RuntimeError

        async def refund(event: Event, participant: ChoreographedSaga) -> None:
            refunded.append(event.data["order_id"])

        payments = ChoreographedSaga(name="payments").on(
            "inventory.reserved", charge, refund, max_retries=0, compensation_when="started"
        )
        async with Stack(payments) as stack:
            await stack.run()
        assert refunded == ["o-1"]

    def test_on_checks_before_registering(self):
        saga = ChoreographedSaga(name="p")

        async def handler(event: Event, participant: ChoreographedSaga) -> None: ...

        with pytest.raises(SagaDefinitionError, match="when"):
            saga.on("x", handler, handler, compensation_when="later")
        assert not saga.handles("x")
