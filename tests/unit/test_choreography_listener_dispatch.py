"""The tracker's listeners off the observation path, through a bounded queue (#740)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from sagaz.choreography import Event, EventBus
from sagaz.choreography._listener_dispatch import QUEUED, ListenerDispatch
from sagaz.choreography.events import COMPENSATE, COMPENSATED
from sagaz.choreography.tracker import ChoreographyTracker
from sagaz.core.listeners import SagaListener
from tests.unit._blueprint import ending

DONE = "order.shipped"


class Recorder(SagaListener):
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def on_saga_start(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        self.calls.append(("start", saga_id))

    async def on_saga_complete(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        self.calls.append(("complete", saga_id))

    async def on_saga_failed(
        self, saga_name: str, saga_id: str, ctx: dict[str, Any], error: Exception
    ) -> None:
        self.calls.append(("failed", saga_id))


class Gate(Recorder):
    """Blocks in every hook until released; says when a call has begun."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def on_saga_start(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        self.entered.set()
        await self.release.wait()
        await super().on_saga_start(saga_name, saga_id, ctx)

    async def on_saga_complete(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        await self.release.wait()
        await super().on_saga_complete(saga_name, saga_id, ctx)


def queued(*listeners: SagaListener, **options: Any) -> ChoreographyTracker:
    options.setdefault("listener_timeout", None)
    return ChoreographyTracker(
        EventBus(),
        choreography=ending({DONE}),
        listeners=listeners,
        listener_dispatch=QUEUED,
        **options,
    )


def started(saga_id: str) -> Event:
    return Event("order.created", saga_id=saga_id, source="orders")


def shipped(saga_id: str) -> Event:
    return Event(DONE, saga_id=saga_id, source="shipping")


async def test_a_slow_listener_does_not_hold_up_observe():
    gate = Gate()
    tracker = queued(gate)
    await tracker.observe(started("t-1"))  # returns while the listener is blocked
    await tracker.observe(shipped("t-1"))
    assert (await tracker.status("t-1")).status == "completed"
    await asyncio.wait_for(gate.entered.wait(), 5)
    assert gate.calls == []
    gate.release.set()
    await tracker.stop()
    assert gate.calls == [("start", "t-1"), ("complete", "t-1")]


async def test_the_inline_mode_calls_the_listeners_inside_observe():
    recorder = Recorder()
    tracker = ChoreographyTracker(EventBus(), choreography=ending({DONE}), listeners=[recorder])
    await tracker.observe(started("t-1"))
    assert recorder.calls == [("start", "t-1")]
    await tracker.observe(shipped("t-1"))
    assert recorder.calls == [("start", "t-1"), ("complete", "t-1")]
    await tracker.stop()  # nothing queued, nothing to drain


async def test_a_full_queue_makes_observe_wait_until_there_is_room(caplog):
    gate = Gate()
    tracker = queued(gate, listener_queue_size=1)
    await tracker.observe(started("t-1"))  # taken by the worker, which blocks
    await asyncio.wait_for(gate.entered.wait(), 5)
    await tracker.observe(started("t-2"))  # queued: the queue is now full
    third = asyncio.create_task(tracker.observe(started("t-3")))
    await asyncio.sleep(0.05)
    assert not third.done()  # waits for room, nothing is dropped
    gate.release.set()
    await asyncio.wait_for(third, 5)
    await tracker.stop()
    assert gate.calls == [("start", "t-1"), ("start", "t-2"), ("start", "t-3")]


async def test_each_transaction_starts_before_it_ends_and_is_announced_once():
    recorder = Recorder()
    tracker = queued(recorder, listener_queue_size=2)
    ids = [f"t-{n}" for n in range(20)]
    await asyncio.gather(*(tracker.observe(started(i)) for i in ids))
    await asyncio.gather(*(tracker.observe(shipped(i)) for i in ids))
    await asyncio.gather(*(tracker.observe(started(i)) for i in ids))  # redelivered
    await asyncio.gather(*(tracker.observe(shipped(i)) for i in ids))
    await tracker.stop()
    for saga_id in ids:
        assert [hook for hook, sid in recorder.calls if sid == saga_id] == ["start", "complete"]
    assert len(recorder.calls) == 2 * len(ids)


async def test_a_failure_is_announced_after_the_start():
    recorder = Recorder()
    tracker = queued(recorder)
    await tracker.observe(started("t-1"))
    failure = {"participant": "orders", "reason": "no stock"}
    await tracker.observe(Event(COMPENSATE, data=failure, saga_id="t-1", source="orders"))
    await tracker.observe(Event(COMPENSATED, data={}, saga_id="t-1", source="orders"))
    await tracker.stop()
    assert recorder.calls == [("start", "t-1"), ("failed", "t-1")]


async def test_stop_reports_what_it_could_not_drain_in_time(caplog):
    gate = Gate()
    tracker = queued(gate, listener_drain_timeout=0.05)
    await tracker.observe(started("t-1"))
    await tracker.observe(shipped("t-1"))
    await asyncio.wait_for(gate.entered.wait(), 5)
    with caplog.at_level(logging.WARNING, logger="sagaz.choreography"):
        await tracker.stop()
    assert "2 listener announcement(s) not made" in caplog.text
    assert "on_saga_complete" in caplog.text
    assert gate.calls == []


async def test_stop_releases_an_observe_waiting_for_room():
    gate = Gate()
    tracker = queued(gate, listener_queue_size=1, listener_drain_timeout=0)
    await tracker.observe(started("t-1"))
    await asyncio.wait_for(gate.entered.wait(), 5)
    await tracker.observe(started("t-2"))
    waiting = asyncio.create_task(tracker.observe(started("t-3")))
    await asyncio.sleep(0.05)
    assert await tracker._dispatch.stop() == 3
    await asyncio.wait_for(waiting, 5)


async def test_one_listener_failing_or_timing_out_does_not_affect_the_others(caplog):
    class Raises(SagaListener):
        async def on_saga_start(self, *args: Any) -> None:
            msg = "boom"
            raise RuntimeError(msg)

    class Slow(SagaListener):
        async def on_saga_start(self, *args: Any) -> None:
            await asyncio.sleep(60)

    recorder = Recorder()
    tracker = queued(Raises(), Slow(), recorder, listener_timeout=0.01)
    with caplog.at_level(logging.WARNING, logger="sagaz.listeners"):
        await tracker.observe(started("t-1"))
        await tracker.observe(shipped("t-1"))
        await tracker.stop()
    assert recorder.calls == [("start", "t-1"), ("complete", "t-1")]
    assert "boom" in caplog.text
    assert "took longer than 0.01s" in caplog.text


async def test_a_listener_s_own_events_do_not_wait_for_it():
    """A listener that publishes, observed while it runs, would deadlock if it waited."""
    bus = EventBus()
    done = asyncio.Event()

    class Publishes(Recorder):
        async def on_saga_start(self, saga_name: str, saga_id: str, ctx: dict[str, Any]):
            await super().on_saga_start(saga_name, saga_id, ctx)
            if len(self.calls) == 6:
                done.set()
            if saga_id == "t-1":
                for n in range(5):
                    await bus.publish(started(f"t-1-{n}"))

    listener = Publishes()
    tracker = ChoreographyTracker(
        bus, listeners=[listener], listener_dispatch=QUEUED, listener_queue_size=1
    )
    await tracker.start()
    await bus.publish(started("t-1"))
    await asyncio.wait_for(done.wait(), 5)  # with a size of 1, they did not wait
    await tracker.stop()
    assert len(listener.calls) == 6


async def test_the_tracker_runs_on_the_bus_with_queued_listeners():
    recorder = Recorder()
    bus = EventBus()
    tracker = ChoreographyTracker(
        bus, choreography=ending({DONE}), listeners=[recorder], listener_dispatch=QUEUED
    )
    await tracker.start()
    await bus.publish(started("t-1"))
    await bus.publish(shipped("t-1"))
    await tracker.stop()
    assert recorder.calls == [("start", "t-1"), ("complete", "t-1")]


@pytest.mark.parametrize(
    ("options", "message"),
    [
        ({"listener_dispatch": "threads"}, "listener_dispatch must be"),
        ({"listener_queue_size": 0}, "listener_queue_size must be an integer > 0"),
        ({"listener_queue_size": 1.5}, "listener_queue_size must be an integer"),
        ({"listener_queue_size": True}, "listener_queue_size must be an integer"),
        ({"listener_drain_timeout": -1}, "listener_drain_timeout must be a number >= 0"),
    ],
)
def test_invalid_options_are_refused(options: dict[str, Any], message: str):
    with pytest.raises(ValueError, match=message):
        ChoreographyTracker(EventBus(), **options)


def test_the_defaults_keep_the_inline_behaviour():
    dispatch = ChoreographyTracker(EventBus())._dispatch
    assert isinstance(dispatch, ListenerDispatch)
    assert (dispatch.mode, dispatch.queue_size, dispatch.drain_timeout) == ("inline", 1000, 10.0)
