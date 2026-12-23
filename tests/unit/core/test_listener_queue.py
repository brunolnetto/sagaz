"""Listeners called off the hot path through a bounded queue (#851, after #740)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from sagaz import Saga, action
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, EventBus
from sagaz.core.config import SagaConfig
from sagaz.core.listeners import ListenerQueue, drain_listeners
from sagaz.core.listeners._notify import Listeners, notify

pytestmark = pytest.mark.filterwarnings("ignore:.*completion_events.*:DeprecationWarning")


class Slow:
    """A listener that takes *delay* seconds per call and records each one."""

    def __init__(self, delay: float = 0.05) -> None:
        self.delay, self.calls = delay, []

    def __getattr__(self, hook: str) -> Any:
        if not hook.startswith("on_"):
            raise AttributeError(hook)

        async def record(*args: Any) -> None:
            await asyncio.sleep(self.delay)
            self.calls.append((hook, args))

        return record


class TestQueue:
    async def test_calls_run_in_order_once(self):
        queue = ListenerQueue("test")
        done: list[int] = []

        async def call(n: int) -> None:
            await asyncio.sleep(0.001)
            done.append(n)

        for n in range(5):
            await queue.put(f"call {n}", lambda n=n: call(n))
        await queue.drain()
        assert done == [0, 1, 2, 3, 4]
        assert await queue.stop() == 0

    async def test_a_full_queue_makes_the_caller_wait(self):
        queue = ListenerQueue("test", queue_size=1)
        gate = asyncio.Event()

        async def blocked() -> None:
            await gate.wait()

        await queue.put("a", blocked)
        await asyncio.sleep(0)  # the worker takes it
        await queue.put("b", blocked)  # pending: 1, room
        third = asyncio.create_task(queue.put("c", blocked))
        await asyncio.sleep(0.01)
        assert not third.done()  # waits for room
        gate.set()
        await third
        await queue.stop()

    async def test_stop_discards_what_it_cannot_drain_and_says_so(self, caplog):
        queue = ListenerQueue("test", drain_timeout=0.01)

        async def forever() -> None:
            await asyncio.sleep(10)

        await queue.put("first", forever)
        await queue.put("second", forever)
        assert await queue.stop() == 2
        assert "test stopped with 2 listener call(s) not made" in caplog.text
        assert "second" in caplog.text

    async def test_notify_copies_dict_arguments_when_it_queues(self):
        listener = Slow(0)
        listeners = Listeners([listener], queue=ListenerQueue("test"))
        ctx = {"step": 1}
        await notify(listeners, "on_step_enter", "saga", "a", ctx)
        ctx["step"] = 2
        await listeners.queue.drain()
        assert listener.calls == [("on_step_enter", ("saga", "a", {"step": 1}))]


class TestEngine:
    @staticmethod
    def engine(dispatch: str, listener: Slow) -> tuple[EventBus, ChoreographyEngine, list[float]]:
        bus = EventBus()
        engine = ChoreographyEngine(
            bus, listeners=[listener], listener_dispatch=dispatch, completion_events={"done"}
        )
        handled: list[float] = []

        async def handle(event: Event, me: ChoreographedSaga) -> None:
            handled.append(time.monotonic())

        engine.register(ChoreographedSaga(name="worker").on("job", handle))
        return bus, engine, handled

    async def test_a_slow_listener_does_not_hold_up_handlers_when_queued(self):
        listener = Slow(0.05)
        bus, engine, handled = self.engine("queued", listener)
        await engine.start()
        started = time.monotonic()
        for n in range(5):
            await bus.publish(Event("job", {}, saga_id=f"t-{n}"))
        assert len(handled) == 5
        assert time.monotonic() - started < 0.2  # inline: five calls of 0.05 s, twice
        await engine.stop()  # drains them
        hooks = [hook for hook, _ in listener.calls]
        assert hooks.count("on_step_enter") == 5
        assert hooks.count("on_step_success") == 5
        saga_ids = [args[2]["saga_id"] for hook, args in listener.calls if hook == "on_step_enter"]
        assert saga_ids == [f"t-{n}" for n in range(5)]  # in order

    async def test_inline_stays_the_default(self):
        listener = Slow(0.02)
        bus, engine, _ = self.engine("inline", listener)
        await engine.start()
        await bus.publish(Event("job", {}, saga_id="t"))
        assert len(listener.calls) == 2  # made before publish returned
        await engine.stop()

    def test_the_mode_is_checked(self):
        with pytest.raises(ValueError, match="listener_dispatch"):
            ChoreographyEngine(EventBus(), listener_dispatch="later")


class TestOrchestrated:
    @staticmethod
    def saga(config: SagaConfig, listener: Slow) -> Saga:
        class Job(Saga):
            saga_name = "job"
            listeners = [listener]

            @action("a")
            async def a(self, ctx: dict[str, Any]) -> None: ...

            @action("b", depends_on=["a"])
            async def b(self, ctx: dict[str, Any]) -> None: ...

        return Job(config=config)

    async def test_a_slow_listener_does_not_hold_up_steps_when_queued(self):
        listener = Slow(0.05)
        config = SagaConfig(listener_dispatch="queued")
        started = time.monotonic()
        await self.saga(config, listener).run({}, saga_id="j-1")
        assert time.monotonic() - started < 0.2  # inline: six calls of 0.05 s
        await drain_listeners(config)
        hooks = [hook for hook, _ in listener.calls]
        assert hooks == [
            "on_saga_start",
            "on_step_enter",
            "on_step_success",
            "on_step_enter",
            "on_step_success",
            "on_saga_complete",
        ]
        assert await drain_listeners(config, stop=True) == 0

    async def test_inline_by_default(self):
        listener = Slow(0)
        await self.saga(SagaConfig(), listener).run({})
        assert len(listener.calls) == 6
        assert await drain_listeners(SagaConfig()) == 0

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("listener_dispatch", "later"),
            ("listener_queue_size", 0),
            ("listener_drain_timeout", -1),
        ],
    )
    def test_the_settings_are_checked(self, field, value):
        with pytest.raises((ValueError, TypeError), match=field):
            SagaConfig(**{field: value})
