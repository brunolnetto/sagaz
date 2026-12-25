"""Redis Streams redelivers what a crashed consumer left pending (#630).

The scenarios run here on fakeredis, and on a real server in
``tests/integration/test_redis_streams_redelivery.py``.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

import sagaz.choreography.buses.redis_streams as redis_streams
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, on_event
from sagaz.choreography.buses._redis_pending import Pending
from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus
from sagaz.choreography.state import InMemoryParticipantState

GROUP = "inventory"


async def until(check: Callable[[], object], timeout: float = 5.0) -> None:
    """Wait until *check()* is true."""
    async with asyncio.timeout(timeout):
        while not check():
            await asyncio.sleep(0.01)


@dataclass
class Setup:
    """One stream on one server, and the buses started on it."""

    url: str
    stream: str = field(default_factory=lambda: f"redelivery.{uuid4().hex[:8]}")
    buses: list[RedisStreamsEventBus] = field(default_factory=list)

    def config(self, consumer: str, **options: Any) -> RedisStreamsBusConfig:
        values: dict[str, Any] = {
            "consumer_group": GROUP,
            "block_timeout_ms": 20,
            "claim_min_idle_ms": 200,
            "claim_interval_ms": 50,
        }
        values.update(options)
        return RedisStreamsBusConfig(
            url=self.url, stream_name=self.stream, consumer_name=consumer, **values
        )

    async def bus(self, consumer: str, handler: Any = None, **options: Any) -> RedisStreamsEventBus:
        bus = RedisStreamsEventBus(self.config(consumer, **options))
        if handler is not None:
            bus.subscribe("*", handler)
        self.buses.append(bus)
        await bus.start()
        return bus

    async def publish(self, *events: Event) -> None:
        publisher = await self.bus("publisher", consumer_group="publisher")
        for event in events:
            await publisher.publish(event)
        await publisher.stop()

    def client(self) -> Any:
        return redis_streams.aioredis.from_url(self.url)

    async def pending(self) -> int:
        client = self.client()
        try:
            return int((await client.xpending(self.stream, GROUP))["pending"])
        finally:
            await client.aclose()

    async def drained(self) -> bool:
        """Whether the group's pending entries list emptied within a few seconds."""
        for _ in range(500):
            if await self.pending() == 0:
                return True
            await asyncio.sleep(0.01)
        return False

    async def crash_in_handler(self, consumer: str, **options: Any) -> None:
        """A consumer receives the stream's entry and dies in its handler."""
        entered = asyncio.Event()

        async def hang(event: Event) -> None:
            entered.set()
            await asyncio.Event().wait()

        bus = await self.bus(consumer, hang, **options)
        await asyncio.wait_for(entered.wait(), 5)
        await bus.stop()  # cancelled before XACK, as a killed process

    async def close(self) -> None:
        for bus in self.buses:
            await bus.stop()
        client = self.client()
        await client.delete(self.stream, f"{self.stream}.dead")
        await client.aclose()


@pytest.fixture
async def setup() -> AsyncIterator[Setup]:
    import fakeredis

    server = fakeredis.FakeServer()

    def connect(url: str, **options: Any) -> Any:
        return fakeredis.FakeAsyncRedis(server=server, **options)

    with patch.object(redis_streams.aioredis, "from_url", connect):
        result = Setup("redis://fake/0")
        yield result
        await result.close()


# ---------------------------------------------------------------------------
# Scenarios (run on a real server too)
# ---------------------------------------------------------------------------


async def scenario_restart_under_the_same_name(setup: Setup) -> None:
    event = Event("order.created", {}, saga_id="o-1")
    await setup.publish(event)
    await setup.crash_in_handler("worker-1")
    seen: list[Event] = []
    await setup.bus("worker-1", AsyncMock(side_effect=seen.append))
    await until(lambda: seen)
    assert [e.event_id for e in seen] == [event.event_id]
    assert await setup.drained()


async def scenario_another_consumer_takes_idle_entries(setup: Setup) -> None:
    event = Event("order.created", {}, saga_id="o-1")
    await setup.publish(event)
    await setup.crash_in_handler("worker-1")
    seen: list[Event] = []
    await setup.bus("worker-2", AsyncMock(side_effect=seen.append), claim_min_idle_ms=600)
    await asyncio.sleep(0.2)
    assert seen == []  # not before it is idle for claim_min_idle_ms
    await until(lambda: seen)
    assert [e.event_id for e in seen] == [event.event_id]
    assert await setup.drained()


async def scenario_a_slow_live_consumer_keeps_its_entries(setup: Setup) -> None:
    events = [Event("order.created", {}, saga_id=f"o-{n}") for n in range(3)]
    await setup.publish(*events)
    slow: list[Event] = []
    entered = asyncio.Event()

    async def handle_slowly(event: Event) -> None:
        entered.set()
        await asyncio.sleep(0.25)  # 0.75 s for the batch, idle limit 0.2 s
        slow.append(event)

    await setup.bus("worker-1", handle_slowly)
    await asyncio.wait_for(entered.wait(), 5)
    other: list[Event] = []
    await setup.bus("worker-2", AsyncMock(side_effect=other.append))
    await until(lambda: len(slow) == 3)
    await asyncio.sleep(0.3)
    assert other == []
    assert [e.event_id for e in slow] == [e.event_id for e in events]
    assert await setup.pending() == 0


async def scenario_max_deliveries_dead_letters(setup: Setup) -> None:
    event = Event("order.created", {"order_id": "o-1"}, saga_id="o-1")
    dead = f"{setup.stream}.dead"
    options = {"max_deliveries": 2, "dead_letter_stream": dead}
    await setup.publish(event)
    await setup.crash_in_handler("worker-1", **options)  # delivery 1
    await setup.crash_in_handler("worker-1", **options)  # delivery 2, claimed
    seen: list[Event] = []
    await setup.bus("worker-1", AsyncMock(side_effect=seen.append), **options)
    client = setup.client()
    try:
        entries: list[Any] = []
        async with asyncio.timeout(5):
            while not entries:
                entries = list(await client.xrange(dead))
                await asyncio.sleep(0.02)
    finally:
        await client.aclose()
    assert seen == []
    _, fields = entries[0]
    assert fields[b"event_type"] == b"order.created"
    assert fields[b"event_id"] == event.event_id.encode()
    assert fields[b"dead_letter_stream"] == setup.stream.encode()
    assert fields[b"dead_letter_deliveries"] == b"2"
    assert await setup.pending() == 0


class Inventory(ChoreographedSaga):
    def __init__(self, calls: list[str]) -> None:
        super().__init__(name="inventory")
        self.calls = calls

    @on_event("order.created", max_retries=0)
    async def reserve(self, event: Event) -> None:
        self.calls.append(event.event_id)


async def scenario_a_redelivered_event_is_handled_once_per_participant(setup: Setup) -> None:
    """Handled, then the process died before XACK: the redelivery is a duplicate."""
    state = InMemoryParticipantState()  # shared by both processes, as a saga log is
    calls: list[str] = []
    first = await setup.bus("worker-1")
    engine = ChoreographyEngine(first, state=state)
    engine.register(Inventory(calls))
    await engine.start()

    async def die_before_ack(*_: object) -> None:
        await asyncio.Event().wait()

    first._client.xack = die_before_ack
    event = Event("order.created", {}, saga_id="o-1")
    await setup.publish(event)
    await until(lambda: calls)
    await first.stop()
    await engine.stop()
    assert await setup.pending() == 1

    second = await setup.bus("worker-2")
    other = ChoreographyEngine(second, state=state)
    other.register(Inventory(calls))
    await other.start()
    try:
        assert await setup.drained()
        assert calls == [event.event_id]
    finally:
        await other.stop()


async def scenario_a_redelivery_after_the_lease_is_handled(setup: Setup) -> None:
    """Died in the handler: once the delivery's lease ran out, the redelivery runs it."""
    state = InMemoryParticipantState()
    entered = asyncio.Event()

    class Hangs(ChoreographedSaga):
        @on_event("order.created", max_retries=0, timeout_seconds=None)
        async def reserve(self, event: Event) -> None:
            entered.set()
            await asyncio.Event().wait()

    first = await setup.bus("worker-1")
    engine = ChoreographyEngine(first, state=state, delivery_lease=0.1)
    engine.register(Hangs(name="inventory"))
    await engine.start()
    await setup.publish(Event("order.created", {}, saga_id="o-1"))
    await asyncio.wait_for(entered.wait(), 5)
    await first.stop()
    await engine.stop()

    calls: list[str] = []
    second = await setup.bus("worker-2", claim_min_idle_ms=300)  # above the lease
    other = ChoreographyEngine(second, state=state, delivery_lease=0.1)
    other.register(Inventory(calls))
    await other.start()
    try:
        await until(lambda: calls)
        assert len(calls) == 1
    finally:
        await other.stop()


#: Each scenario's test name, here and in the integration tests.
SCENARIOS = {
    "test_a_restart_under_the_same_consumer_name_handles_what_was_left_pending": scenario_restart_under_the_same_name,
    "test_another_consumer_takes_entries_left_idle": scenario_another_consumer_takes_idle_entries,
    "test_a_slow_live_consumer_keeps_its_entries": scenario_a_slow_live_consumer_keeps_its_entries,
    "test_an_entry_over_max_deliveries_is_dead_lettered": scenario_max_deliveries_dead_letters,
    "test_a_redelivered_event_is_handled_once_per_participant": scenario_a_redelivered_event_is_handled_once_per_participant,
    "test_a_redelivery_after_the_delivery_lease_is_handled": scenario_a_redelivery_after_the_lease_is_handled,
}


async def test_a_restart_under_the_same_consumer_name_handles_what_was_left_pending(
    setup: Setup,
) -> None:
    await scenario_restart_under_the_same_name(setup)


async def test_another_consumer_takes_entries_left_idle(setup: Setup) -> None:
    await scenario_another_consumer_takes_idle_entries(setup)


async def test_a_slow_live_consumer_keeps_its_entries(setup: Setup) -> None:
    await scenario_a_slow_live_consumer_keeps_its_entries(setup)


async def test_an_entry_over_max_deliveries_is_dead_lettered(setup: Setup) -> None:
    await scenario_max_deliveries_dead_letters(setup)


async def test_a_redelivered_event_is_handled_once_per_participant(setup: Setup) -> None:
    await scenario_a_redelivered_event_is_handled_once_per_participant(setup)


async def test_a_redelivery_after_the_delivery_lease_is_handled(setup: Setup) -> None:
    await scenario_a_redelivery_after_the_lease_is_handled(setup)


# ---------------------------------------------------------------------------
# Details
# ---------------------------------------------------------------------------


async def test_over_max_deliveries_without_a_dead_letter_stream_is_logged_and_acknowledged(
    setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    await setup.publish(Event("order.created", {}, saga_id="o-1"))
    await setup.crash_in_handler("worker-1", max_deliveries=1)
    seen: list[Event] = []
    with caplog.at_level(logging.ERROR, logger="sagaz.choreography.buses._redis_pending"):
        await setup.bus("worker-1", AsyncMock(side_effect=seen.append), max_deliveries=1)
        assert await setup.drained()
    assert seen == []
    assert "delivered 1 times" in caplog.text
    assert "acknowledged" in caplog.text


async def test_an_observer_takes_nothing_from_the_group(setup: Setup) -> None:
    bus = await setup.bus("watcher", observer=True)
    assert bus._pending is None
    assert bus._keeper_task is None


async def test_an_entry_deleted_from_the_stream_is_acknowledged() -> None:
    client = MagicMock()
    client.xpending_range = AsyncMock(return_value=[{"message_id": b"1-0", "times_delivered": 1}])
    client.xclaim = AsyncMock(return_value=[(b"1-0", None)])
    client.xack = AsyncMock()
    pending = Pending(client, RedisStreamsBusConfig(), "g")
    assert await pending.claim("s") == []
    client.xack.assert_awaited_once_with("s", "g", b"1-0")


async def test_touch_reports_entries_acknowledged_elsewhere() -> None:
    client = MagicMock()
    client.xclaim = AsyncMock(return_value=[b"1-0"])
    pending = Pending(client, RedisStreamsBusConfig(consumer_name="me"), "g")
    assert await pending.touch("s", [b"1-0", b"2-0"]) == {b"1-0"}
    client.xclaim.assert_awaited_once_with("s", "g", "me", 0, [b"1-0", b"2-0"], justid=True)
    assert await pending.touch("s", []) == set()


async def test_the_keeper_logs_a_failed_touch_and_goes_on(setup: Setup) -> None:
    bus = await setup.bus("worker-1")
    calls = 0

    async def fail(_: object, stream: object, ids: object) -> set[bytes]:
        nonlocal calls
        calls += 1
        raise ConnectionError

    bus._inflight["s"] = {b"1-0"}
    with patch.object(Pending, "touch", fail):
        await until(lambda: calls >= 2)
    bus._inflight.clear()


async def test_an_entry_acknowledged_elsewhere_is_skipped(setup: Setup) -> None:
    bus = await setup.bus("worker-1")
    handler = AsyncMock()
    bus.subscribe("*", handler)
    fields = redis_streams._event_to_fields(Event("order.created", {}))
    encoded = {k.encode(): v.encode() for k, v in fields.items()}

    async def handle_first(event: Event) -> None:
        bus._inflight["s"].discard(b"2-0")  # as the keeper finds it acknowledged

    bus.unsubscribe("*", handler)
    bus.subscribe("*", handle_first)
    bus.subscribe("*", handler)
    bus._client.xack = AsyncMock()
    await bus._handle("s", [(b"1-0", encoded), (b"2-0", encoded)])
    assert handler.await_count == 1
    assert "s" not in bus._inflight


async def test_more_pending_than_read_count_continues_next_round(setup: Setup) -> None:
    bus = await setup.bus("worker-1", read_count=1)
    entry = (b"1-0", {})
    with (
        patch.object(Pending, "claim", AsyncMock(return_value=[entry])),
        patch.object(bus, "_handle", AsyncMock()),
    ):
        bus._next_claim = 0.0
        await bus._claim_due()
    assert bus._next_claim == 0.0


class TestConfig:
    def test_defaults_outlast_the_default_delivery_lease(self) -> None:
        from sagaz.choreography._retry_defaults import RetryDefaults

        config = RedisStreamsBusConfig()
        lease = RetryDefaults().lease(3, 60.0).total_seconds()
        assert config.claim_min_idle_ms / 1000 > lease
        assert config.claim_interval_ms < config.claim_min_idle_ms
        assert config.max_deliveries == 5
        assert config.dead_letter_stream is None

    @pytest.mark.parametrize(
        "options",
        [
            {"claim_min_idle_ms": 0},
            {"claim_interval_ms": 0},
            {"max_deliveries": 0},
            {"claim_min_idle_ms": 1000, "claim_interval_ms": 1000},
        ],
    )
    def test_refused(self, options: dict[str, int]) -> None:
        with pytest.raises(ValueError):
            RedisStreamsBusConfig(**options)

    def test_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("SAGAZ_BUS_REDIS_CLAIM_MIN_IDLE_MS", "120000")
        monkeypatch.setenv("SAGAZ_BUS_REDIS_CLAIM_INTERVAL_MS", "10000")
        monkeypatch.setenv("SAGAZ_BUS_REDIS_MAX_DELIVERIES", "3")
        monkeypatch.setenv("SAGAZ_BUS_REDIS_DEAD_LETTER_STREAM", "orders.dead")
        config = RedisStreamsBusConfig.from_env()
        assert (config.claim_min_idle_ms, config.claim_interval_ms) == (120_000, 10_000)
        assert (config.max_deliveries, config.dead_letter_stream) == (3, "orders.dead")
