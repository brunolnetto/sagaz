"""Arrival delay and the time axes under clock skew, over several hops (#750).

docs/reference/time-axes.md is the contract. Two clocks are injected, so no test sleeps:

- the publishers' clock, ``Event.created_at`` (``sagaz.core._bus.datetime``, where ``Event`` is defined),
  which a handler sets to its own participant's time before it emits;
- the recording clock, ``sagaz.choreography._lateness.utcnow``: when the participant
  receiving an event (and the tracker) records it.

The in-memory bus runs handlers inside ``publish``, so a handler sets the recording time
of the next hop before it emits.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from prometheus_client import REGISTRY

from sagaz.choreography import (
    COMPENSATE,
    LATE_EVENT,
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    DeadlinePolicy,
    Event,
    EventBus,
    _lateness,
)
from sagaz.choreography._arrival import ARRIVAL_DELAY_BUCKETS
from sagaz.core import _bus
from sagaz.core.storage.saga_log._model import LogEvent
from sagaz.core.tenant import TenantRegistry
from tests.unit._blueprint import ending

#: A day ahead of the real clock: the deadline watcher reads the real one, and must not
#: find an event-time deadline expired while a test runs.
T0 = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)
DELAY = "sagaz_choreography_arrival_delay_seconds"
SKEWED = "sagaz_choreography_arrivals_skewed_total"


def at(offset: float) -> datetime:
    return T0 + timedelta(seconds=offset)


def unique(name: str) -> str:
    return f"{name}-{uuid4().hex[:8]}"  # metrics are process-wide: one series per test


def delays(participant: str, event_type: str, outcome: str) -> tuple[float, float]:
    """``(count, sum)`` of the arrival-delay histogram for these labels."""
    labels = {"participant": participant, "event_type": event_type, "outcome": outcome}
    count = REGISTRY.get_sample_value(f"{DELAY}_count", labels) or 0.0
    total = REGISTRY.get_sample_value(f"{DELAY}_sum", labels) or 0.0
    return count, total


def skewed(participant: str, source: str) -> float:
    labels = {"participant": participant, "source": source}
    return REGISTRY.get_sample_value(SKEWED, labels) or 0.0


class Clocks:
    """``publishing``: the next event's ``created_at``; ``recording``: when it is recorded."""

    publishing: datetime | None = None
    recording: datetime | None = None

    def hop(self, concluded: float, recorded: float) -> None:
        """The next event concludes at *concluded* and is recorded at *recorded* (offsets)."""
        self.publishing, self.recording = at(concluded), at(recorded)


@pytest.fixture
def clocks(monkeypatch):
    fake = Clocks()

    class PublisherClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fake.publishing or datetime.now(tz)

    monkeypatch.setattr(_bus, "datetime", PublisherClock)
    monkeypatch.setattr(_lateness, "utcnow", lambda: fake.recording or datetime.now(UTC))
    return fake


class Owner(ChoreographedSaga):
    """A deadline of 30 s in event time, then 10 s of allowed lateness (#749)."""

    deadline_policy = DeadlinePolicy.event_time(allowed_lateness=10)


class Chain:
    """A → B → C → A: ``a.started`` → ``b.done`` → ``c.done`` (the completion).

    *hops* gives, per emitted event, ``(concluded, recorded)``: its event time on its
    publisher's clock and when the next participant records it. B and C undo nothing
    but count their compensations.
    """

    def __init__(self, clocks: Clocks, hops: dict[str, tuple[float, float]], *, owner=False):
        self.clocks, self.hops = clocks, hops
        self.bus = EventBus()
        self.engine = ChoreographyEngine(self.bus)
        self.tracker = ChoreographyTracker(self.bus, choreography=ending({"c.done"}))
        self.a = (Owner if owner else ChoreographedSaga)(name=unique("a"))
        self.b = ChoreographedSaga(name=unique("b"))
        self.c = ChoreographedSaga(name=unique("c"))
        self.completed: list[Event] = []
        self.undone: list[str] = []
        self.a.on("c.done", self._complete)
        self.b.on("a.started", self._emitting("b.done"), self._undo)
        self.c.on("b.done", self._emitting("c.done"), self._undo)
        for participant in (self.a, self.b, self.c):
            self.engine.register(participant)

    def _emitting(self, event_type: str):
        async def handle(event: Event, me: ChoreographedSaga) -> None:
            self.clocks.hop(*self.hops[event_type])
            await me.emit(event_type)

        return handle

    async def _complete(self, event: Event, me: ChoreographedSaga) -> None:
        self.completed.append(event)

    async def _undo(self, event: Event, me: ChoreographedSaga) -> None:
        self.undone.append(me.name)

    async def __aenter__(self) -> Chain:
        await self.tracker.start()
        await self.engine.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.engine.stop()
        await self.tracker.stop()

    async def run(self, **begin) -> Event:
        self.clocks.hop(*self.hops["a.started"])
        return await self.a.begin("a.started", **begin)

    def compensations(self) -> list[Event]:
        return [e for e in self.bus.published if e.event_type == COMPENSATE]


async def tracked(chain: Chain, first: Event) -> dict[str, dict]:
    status = await chain.tracker.status(first.saga_id or "")
    assert status is not None
    return {e["event_type"]: e for e in status.events}


class TestArrivalDelayMetric:
    async def test_each_handled_delivery_observes_its_delay(self, clocks):
        async with Chain(
            clocks, {"a.started": (0, 2), "b.done": (3, 3.5), "c.done": (4, 5)}
        ) as chain:
            await chain.run()
        assert delays(chain.b.name, "a.started", "handled") == (1, 2.0)
        assert delays(chain.c.name, "b.done", "handled") == (1, 0.5)
        assert delays(chain.a.name, "c.done", "handled") == (1, 1.0)

    async def test_a_duplicate_is_not_observed_again(self, clocks):
        bus = EventBus()
        engine = ChoreographyEngine(bus)
        seen: list[str] = []

        async def note(event: Event, me: ChoreographedSaga) -> None:
            seen.append(event.event_id)

        name = unique("p")
        engine.register(ChoreographedSaga(name=name).on("x.happened", note))
        await engine.start()
        try:
            event = Event("x.happened", saga_id="t-1", created_at=at(0), source="up")
            clocks.recording = at(1)
            await bus.publish(event)
            clocks.recording = at(9)  # redelivered later, deduplicated by event_id
            await bus.publish(event)
        finally:
            await engine.stop()
        assert seen == [event.event_id]
        assert delays(name, "x.happened", "handled") == (1, 1.0)

    async def test_a_failed_handler_is_observed_once_as_failed(self, clocks):
        bus = EventBus()
        engine = ChoreographyEngine(bus, default_max_retries=0, retry_backoff_base=0)

        async def fail(event: Event, me: ChoreographedSaga) -> None:
            msg = "declined"
            raise RuntimeError(msg)

        name = unique("p")
        engine.register(ChoreographedSaga(name=name).on("x.happened", fail))
        await engine.start()
        try:
            clocks.recording = at(4)
            await bus.publish(Event("x.happened", saga_id="t-1", created_at=at(1)))
        finally:
            await engine.stop()
        assert delays(name, "x.happened", "failed") == (1, 3.0)
        assert delays(name, "x.happened", "handled") == (0, 0.0)

    async def test_a_refused_delivery_is_observed(self, clocks):
        bus = EventBus()
        engine = ChoreographyEngine(bus, tenant_registry=TenantRegistry())

        async def never(event: Event, me: ChoreographedSaga) -> None:
            raise AssertionError

        name = unique("p")
        engine.register(ChoreographedSaga(name=name).on("x.happened", never))
        await engine.start()
        try:
            clocks.recording = at(2)
            unknown = Event("x.happened", saga_id="t-1", tenant_id="nobody", created_at=at(0))
            await bus.publish(unknown)
        finally:
            await engine.stop()
        assert delays(name, "x.happened", "tenant_refused") == (1, 2.0)

    async def test_events_not_acted_on_nor_refused_are_not_observed(self, clocks):
        async with Chain(
            clocks, {"a.started": (0, 1), "b.done": (2, 3), "c.done": (4, 5)}
        ) as chain:
            first = await chain.run()
            clocks.recording = at(6)
            await chain.bus.publish(Event(COMPENSATE, saga_id=first.saga_id, created_at=at(6)))
        for participant in (chain.a, chain.b, chain.c):
            assert delays(participant.name, COMPENSATE, "handled") == (0, 0.0)
        assert delays(chain.a.name, "a.started", "handled") == (0, 0.0)  # a does not handle it

    def test_buckets_cover_milliseconds_to_an_hour(self):
        assert ARRIVAL_DELAY_BUCKETS[0] == 0.005
        assert ARRIVAL_DELAY_BUCKETS[-1] == 3600.0
        assert list(ARRIVAL_DELAY_BUCKETS) == sorted(ARRIVAL_DELAY_BUCKETS)


class TestClockSkew:
    async def test_a_publisher_clock_ahead_gives_a_negative_delay_counted_apart(self, clocks):
        # B's clock is 60 s ahead: b.done says 63, C records it at 3.5.
        async with Chain(
            clocks, {"a.started": (0, 2), "b.done": (63, 3.5), "c.done": (4, 5)}
        ) as chain:
            first = await chain.run()
            seen = await tracked(chain, first)
        # Observed as 0 (the lowest bucket), and counted as skewed for the publisher.
        assert delays(chain.c.name, "b.done", "handled") == (1, 0.0)
        bucket = {"participant": chain.c.name, "event_type": "b.done", "outcome": "handled"}
        assert REGISTRY.get_sample_value(f"{DELAY}_bucket", {**bucket, "le": "0.005"}) == 1.0
        assert skewed(chain.c.name, chain.b.name) == 1
        assert skewed(chain.a.name, chain.c.name) == 0  # C's clock is right
        # The tracker keeps the negative delay: recorded before its event time.
        recorded = datetime.fromisoformat(seen["b.done"]["recorded_at"])
        assert recorded - datetime.fromisoformat(seen["b.done"]["at"]) == timedelta(seconds=-59.5)

    async def test_a_publisher_clock_behind_keeps_the_causal_order(self, clocks):
        # B's clock is 60 s behind: its b.done says it concluded before a.started.
        async with Chain(
            clocks, {"a.started": (0, 2), "b.done": (-57, 3), "c.done": (4, 5)}
        ) as chain:
            first = await chain.run()
            status = await chain.tracker.status(first.saga_id or "")
        assert status is not None
        assert [e["event_type"] for e in status.events] == ["a.started", "b.done", "c.done"]
        assert not any(e.get("cause_pending") for e in status.events)
        assert (status.status, status.started_at) == ("completed", at(0).isoformat())
        assert status.ended_at == at(4).isoformat()
        assert delays(chain.c.name, "b.done", "handled") == (1, 60.0)  # skew inflates it


class TestMultiHop:
    async def test_each_hop_keeps_its_event_time_and_its_own_recording_time(self, clocks):
        hops = {"a.started": (0, 1), "b.done": (5, 11), "c.done": (12, 12.25)}
        async with Chain(clocks, hops) as chain:
            first = await chain.run()
            seen = await tracked(chain, first)
        for event_type, (concluded, recorded) in hops.items():
            assert seen[event_type]["at"] == at(concluded).isoformat()
            assert seen[event_type]["recorded_at"] == at(recorded).isoformat()
        # Independent per hop: B handled in 4 s, which is in neither delay.
        assert delays(chain.b.name, "a.started", "handled") == (1, 1.0)
        assert delays(chain.c.name, "b.done", "handled") == (1, 6.0)
        assert delays(chain.a.name, "c.done", "handled") == (1, 0.25)
        assert [e.causation_id for e in chain.completed] == [seen["b.done"]["event_id"]]


class TestLatenessEndToEnd:
    """The owner A begins with a 30 s event-time deadline and 10 s of lateness (#749)."""

    async def test_an_on_time_completion_delayed_in_transit_completes(self, clocks):
        hops = {"a.started": (0, 1), "b.done": (20, 21), "c.done": (28, 38)}
        async with Chain(clocks, hops, owner=True) as chain:
            first = await chain.run(deadline=30)
            status = await chain.tracker.status(first.saga_id or "")
        assert chain.compensations() == []
        assert status is not None
        assert status.status == "completed"
        assert delays(chain.a.name, "c.done", "handled") == (1, 10.0)  # past the deadline

    async def test_an_on_time_completion_beyond_the_lateness_is_late(self, clocks):
        hops = {"a.started": (0, 1), "b.done": (20, 21), "c.done": (28, 45)}
        async with Chain(clocks, hops, owner=True) as chain:
            await chain.run(deadline=30)
        (request,) = chain.compensations()
        assert request.data["reason"] == LATE_EVENT
        assert chain.completed == []  # not acted on
        assert delays(chain.a.name, "c.done", "late") == (1, 17.0)

    async def test_a_publisher_clock_ahead_makes_an_on_time_event_look_late(self, clocks):
        # C really concludes at 28, but its clock is 5 s ahead: c.done says 33.
        hops = {"a.started": (0, 1), "b.done": (20, 21), "c.done": (33, 29)}
        async with Chain(clocks, hops, owner=True) as chain:
            await chain.run(deadline=30)
        (request,) = chain.compensations()
        assert (request.data["reason"], request.data["event_time"]) == (
            LATE_EVENT,
            at(33).isoformat(),
        )
        assert request.data["recorded_at"] == at(29).isoformat()  # before the deadline
        assert sorted(chain.undone) == sorted([chain.b.name, chain.c.name])
        assert delays(chain.a.name, "c.done", "late") == (1, 0.0)
        assert skewed(chain.a.name, chain.c.name) == 1

    async def test_a_publisher_clock_behind_makes_a_late_event_look_on_time(self, clocks):
        # The documented risk: C concludes at 33, after the deadline, but says 28.
        hops = {"a.started": (0, 1), "b.done": (20, 21), "c.done": (28, 34)}
        async with Chain(clocks, hops, owner=True) as chain:
            first = await chain.run(deadline=30)
            status = await chain.tracker.status(first.saga_id or "")
        assert chain.compensations() == []
        assert status is not None
        assert status.status == "completed"

    async def test_a_skewed_initiator_moves_the_deadline_with_its_clock(self, clocks):
        # A's clock is 20 s behind: the deadline runs from its created_at, so it ends at 10
        # by the others' clocks, and a completion concluded at 15 is late.
        hops = {"a.started": (-20, 1), "b.done": (5, 6), "c.done": (15, 16)}
        async with Chain(clocks, hops, owner=True) as chain:
            await chain.run(deadline=30)
        (request,) = chain.compensations()
        assert (request.data["reason"], request.data["deadline"]) == (
            LATE_EVENT,
            at(10).isoformat(),
        )
        assert chain.completed == []


class TestFields:
    def test_an_event_has_an_arrival_delay_once_recorded(self):
        event = Event("x.happened", created_at=at(0))
        assert event.arrival_delay is None
        assert Event("x", created_at=at(0), recorded_at=at(2)).arrival_delay == timedelta(seconds=2)
        assert Event("x", created_at=at(3), recorded_at=at(2)).arrival_delay == timedelta(
            seconds=-1
        )

    def test_a_log_event_has_an_arrival_delay_once_recorded(self):
        entry = LogEvent("t-1", "x.happened", "business", occurred_at=at(0))
        assert entry.arrival_delay is None  # being written, or stored before #747
        recorded = LogEvent("t-1", "x.happened", "business", occurred_at=at(0), recorded_at=at(1))
        assert recorded.arrival_delay == timedelta(seconds=1)

    async def test_a_tracker_on_the_saga_log_keeps_the_logs_recording_time(self):
        from sagaz.core.storage.saga_log import InMemorySagaLogStore
        from tests.unit.test_choreography_unified import shop

        log = InMemorySagaLogStore()
        service, orders, _ = shop(log)
        async with service:
            start = await orders.begin("order.created", {"order_id": "o-1", "amount": 40})
            await service.settle()
            status = await service.tracker.status(start.saga_id or "")
        assert status is not None
        logged = {e.event_id: e for e in await log.events(start.saga_id or "")}
        assert len(status.events) == 4
        for seen in status.events:
            entry = logged[seen["event_id"]]
            assert entry.recorded_at is not None
            assert seen["recorded_at"] == entry.recorded_at.isoformat()  # the log's clock

    def test_a_status_stored_before_750_loads_without_recording_times(self):
        from sagaz.choreography.tracker import TransactionStatus

        old = {
            "correlation_id": "t-1",
            "events": [{"event_type": "x", "event_id": "e1", "at": at(0).isoformat()}],
        }
        (seen,) = TransactionStatus.from_dict(old).events
        assert "recorded_at" not in seen
