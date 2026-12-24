"""The deadline a transaction's events carry, so every participant judges lateness (#817).

``begin()`` puts an event-time deadline on the first event and ``caused_by`` copies it.
Every participant then refuses a late event and holds its actions on a late completion
until the owner's compensation, which is published once across replicas. Envelopes
without it, and engines with ``shared_deadlines=False``, behave as before.

The engine's clock is ``_lateness.utcnow`` (the ``clock`` fixture of
``test_choreography_lateness``); event times are near the real clock, ahead of the
real-clock deadline watcher, which never fires during a test.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from prometheus_client import REGISTRY

from sagaz.choreography import (
    COMPENSATE,
    ChoreographedSaga,
    ChoreographyEngine,
    Event,
    EventBus,
    SharedDeadline,
    on_event,
)
from sagaz.choreography._holds import DEFAULT_HOLD
from sagaz.choreography.relay import ChoreographyRelay
from sagaz.choreography.state import InMemoryParticipantState
from sagaz.choreography.state.saga_log import SagaLogParticipantState
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from tests.unit._blueprint import blueprint
from tests.unit.test_choreography_compensation import Inventory, Orders
from tests.unit.test_choreography_lateness import (
    SHIPPED,
    Owner,
    Shop,
    clock,  # noqa: F401 - a fixture
    compensations,
    events_counted,
    seconds,
)

NOW = datetime.now(UTC)
DEADLINE = SharedDeadline("orders", NOW + seconds(30), NOW + seconds(40))


def arrivals(participant: str, event_type: str, outcome: str) -> float:
    labels = {"participant": participant, "event_type": event_type, "outcome": outcome}
    sample = "sagaz_choreography_arrival_delay_seconds_count"
    return REGISTRY.get_sample_value(sample, labels) or 0.0


def event(event_type: str, created: float, *, deadline=DEADLINE, **fields) -> Event:
    fields.setdefault("saga_id", "t-1")
    return Event(event_type, created_at=NOW + seconds(created), deadline=deadline, **fields)


class Store(Inventory):
    """Inventory, in an engine without the deadline's owner (another service)."""


class Participant:
    """One participant's engine, the owner elsewhere: it judges by the envelope alone."""

    def __init__(self, clock, **options) -> None:
        self.clock = clock
        self.bus = EventBus()
        self.state = InMemoryParticipantState()
        self.store = Store()
        protocol = blueprint([self.store], SHIPPED)
        self.engine = ChoreographyEngine(
            self.bus, choreography=protocol, state=self.state, **options
        )
        self.engine.register(self.store)

    async def __aenter__(self) -> Participant:
        await self.engine.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.engine.stop()

    async def deliver(self, sent: Event, arrives: float) -> Event:
        self.clock.at = NOW + seconds(arrives)
        await self.bus.publish(sent)
        return sent

    async def reserve(self) -> None:
        await self.deliver(event("order.created", 1, data={"order_id": "o-1"}), 2)

    async def ended(self) -> str | None:
        return await self.state.ended("inventory", "t-1")


class TestEnvelope:
    async def test_begin_puts_the_event_time_deadline_on_the_transaction(self, clock):
        async with Shop(clock) as shop:
            first = await shop.begin()
            assert first.deadline == SharedDeadline("orders", shop.at(30), shop.at(40))
            (reserved,) = [e for e in shop.bus.published if e.event_type == "inventory.reserved"]
            assert reserved.deadline == first.deadline  # caused_by copies it

    async def test_a_processing_time_deadline_does_not_travel(self, clock):
        async with Shop(clock, owner=Orders(name="orders")) as shop:
            first = await shop.begin()
            assert first.deadline is None
            assert "deadline" not in first.to_dict()  # the envelope is as before

    def test_round_trip(self):
        sent = event("order.created", 1)
        envelope = json.loads(json.dumps(sent.to_dict()))
        assert envelope["deadline"] == {
            "axis": "event",
            "owner": "orders",
            "deadline": DEADLINE.event_due_at.isoformat(),
            "allowed_lateness_until": DEADLINE.due_at.isoformat(),
        }
        assert Event.from_dict(envelope).deadline == DEADLINE

    def test_envelopes_without_it(self):
        old = event("order.created", 1, deadline=None).to_dict()
        assert "deadline" not in old
        assert Event.from_dict(old).deadline is None
        assert Event.from_dict({**old, "deadline": None}).deadline is None

    def test_keys_added_later_are_ignored(self):
        envelope = {**DEADLINE.to_dict(), "later": "x"}
        assert SharedDeadline.from_dict(envelope) == DEADLINE

    @pytest.mark.parametrize(
        "bad",
        [
            "soon",
            {"owner": "", "deadline": "2026-01-01", "allowed_lateness_until": "2026-01-01"},
            {"owner": "orders", "deadline": 5, "allowed_lateness_until": "2026-01-01"},
        ],
    )
    def test_a_malformed_deadline_is_refused(self, bad):
        envelope = {**event("order.created", 1, deadline=None).to_dict(), "deadline": bad}
        with pytest.raises(ValueError, match="deadline"):
            Event.from_dict(envelope)

    async def test_the_unified_log_publishes_it(self, clock):
        log = InMemorySagaLogStore()
        state = SagaLogParticipantState(log)
        sent = event("order.created", 1)
        await state.publish("orders", sent, EventBus().publish)
        bus = EventBus()
        await ChoreographyRelay(log.outbox_storage(), bus).relay()  # the outbox message
        (relayed,) = bus.published
        assert relayed.deadline == DEADLINE


class TestEveryParticipantJudges:
    async def test_a_late_event_is_refused_counted_and_observed(self, clock, caplog):
        counted = events_counted("inventory", "order.created", "late")
        observed = arrivals("inventory", "order.created", "late")
        async with Participant(clock) as one:
            await one.deliver(event("order.created", 31, data={"order_id": "o-1"}), 32)
            assert one.store.reserved == []
            assert compensations(one.bus) == []  # the owner compensates, not this one
        assert events_counted("inventory", "order.created", "late") == counted + 1
        assert arrivals("inventory", "order.created", "late") == observed + 1
        assert f"event time {(NOW + seconds(31)).isoformat()}" in caplog.text
        assert f"recorded at {(NOW + seconds(32)).isoformat()}" in caplog.text

    async def test_an_event_arriving_after_the_allowed_lateness_is_refused(self, clock):
        async with Participant(clock) as one:
            await one.deliver(event("order.created", 20, data={"order_id": "o-1"}), 40)
            assert one.store.reserved == []

    async def test_an_on_time_event_is_handled(self, clock):
        async with Participant(clock) as one:
            await one.reserve()
            assert one.store.reserved == ["o-1"]

    async def test_a_deadline_on_an_axis_added_later_is_not_judged(self, clock):
        later = SharedDeadline("orders", NOW, NOW, axis="session")
        async with Participant(clock) as one:
            await one.deliver(
                event("order.created", 31, deadline=later, data={"order_id": "o"}), 32
            )
            assert one.store.reserved == ["o"]


class TestLateCompletion:
    async def test_it_keeps_the_actions_for_the_compensation(self, clock):
        async with Participant(clock) as one:
            await one.reserve()
            await one.deliver(event(SHIPPED, 31), 32)
            assert await one.ended() is None  # neither forgotten nor tombstoned completed
            await one.deliver(event(COMPENSATE, 33, data={"participant": "orders"}), 34)
            assert one.store.released == ["o-1"]
            assert await one.ended() == "compensated"
            assert await one.engine.holds.settle(NOW + seconds(1000)) == 0

    async def test_with_no_compensation_it_settles_after_the_hold(self, clock, caplog):
        async with Participant(clock, late_completion_hold=60) as one:
            await one.reserve()
            await one.deliver(event(SHIPPED, 31), 32)
            assert one.engine.holds.running
            assert await one.engine.holds.settle(NOW + seconds(91)) == 0  # not yet
            assert await one.engine.holds.settle(NOW + seconds(92)) == 1
            assert await one.ended() == "completed"  # as the owner judged it on time
            assert one.store.released == []
        assert "no compensation came for its late completion" in caplog.text

    async def test_an_on_time_completion_settles_it(self, clock):
        async with Participant(clock) as one:
            await one.reserve()
            await one.deliver(event(SHIPPED, 31), 32)
            await one.deliver(event(SHIPPED, 20), 33)  # concluded before the deadline
            assert await one.ended() == "completed"
            assert await one.engine.holds.settle(NOW + seconds(1000)) == 0

    async def test_without_a_hold_it_waits_for_the_compensation(self, clock):
        async with Participant(clock, late_completion_hold=None) as one:
            await one.reserve()
            await one.deliver(event(SHIPPED, 31), 32)
            assert len(one.engine.holds) == 0
            assert await one.engine.holds.settle(NOW + timedelta(days=30)) == 0
            assert await one.ended() is None

    def test_the_default_hold(self):
        engine = ChoreographyEngine(EventBus())
        assert engine.holds.hold == seconds(DEFAULT_HOLD)


class InFlight(EventBus):
    """Records compensation requests without delivering them: still in flight."""

    async def publish(self, event: Event) -> None:
        if event.event_type == COMPENSATE:
            self._published.append(event)
            return
        await super().publish(event)


class TestOwnerReplicas:
    async def test_the_compensation_is_published_once(self, clock):
        """Each replica judges a late event; the claim lets one of them compensate."""
        state = InMemoryParticipantState()  # shared by the replicas
        buses = [InFlight(), InFlight()]
        owners = [Owner(), Owner()]
        protocol = blueprint(owners[:1], SHIPPED, entries={"orders": {"order.created"}})
        engines = [ChoreographyEngine(b, choreography=protocol, state=state) for b in buses]
        for engine, owner in zip(engines, owners, strict=True):
            engine.register(owner)
            await engine.start()
        try:
            first = await owners[0].begin("order.created", deadline=30)
            for n, bus in enumerate(buses):  # one late event reaches each replica
                clock.at = first.created_at + seconds(33 + n)
                late = Event(
                    "payment.charged",
                    saga_id=first.saga_id,
                    created_at=first.created_at + seconds(31 + n),
                ).caused_by(first)
                await bus.publish(late)
            assert sum(len(compensations(bus)) for bus in buses) == 1
            assert owners[0].charged == owners[1].charged == []
            assert await state.deadline("orders", first.saga_id) is not None  # claimed
        finally:
            for engine in engines:
                await engine.stop()


class TestNotOptedIn:
    async def test_shared_deadlines_false_judges_as_before(self, clock):
        async with Participant(clock, shared_deadlines=False) as one:
            await one.deliver(event("order.created", 31, data={"order_id": "o-1"}), 32)
            await one.deliver(event(SHIPPED, 31), 33)
            assert one.store.reserved == ["o-1"]
            assert await one.ended() == "completed"  # forgotten, as before #817

    async def test_the_owner_still_judges_from_its_state(self, clock):
        async with Shop(clock, shared_deadlines=False) as shop:
            await shop.begin()
            await shop.deliver(SHIPPED, created=31, arrives=32)
            assert len(compensations(shop.bus)) == 1

    async def test_an_old_envelope_is_judged_by_the_owner_alone(self, clock):
        async with Participant(clock) as one:
            await one.deliver(event("order.created", 31, deadline=None, data={"order_id": "o"}), 32)
            assert one.store.reserved == ["o"]

    @pytest.mark.parametrize(
        ("options", "match"),
        [
            ({"shared_deadlines": "maybe"}, "shared_deadlines"),
            ({"late_completion_hold": -1}, "late_completion_hold"),
        ],
    )
    def test_bad_options_are_refused(self, options, match):
        with pytest.raises((TypeError, ValueError), match=match):
            ChoreographyEngine(EventBus(), **options)


class TestOrderOfChecks:
    """Dedup, then the compensation tombstone, then lateness, then the completion one."""

    async def test_a_duplicate_late_event_is_a_duplicate(self, clock):
        async with Participant(clock) as one:
            late = await one.deliver(event("order.created", 31, data={"order_id": "o"}), 32)
            before = events_counted("inventory", "order.created", "late")
            await one.deliver(late, 33)
        assert events_counted("inventory", "order.created", "late") == before

    async def test_after_a_compensation_a_late_event_is_after_compensation(self, clock):
        before = events_counted("inventory", "order.created", "after_compensation")
        async with Participant(clock) as one:
            await one.reserve()
            await one.deliver(event(COMPENSATE, 10, data={"participant": "orders"}), 11)
            await one.deliver(event("order.created", 31, data={"order_id": "o-2"}), 32)
            assert one.store.reserved == ["o-1"]
        assert events_counted("inventory", "order.created", "after_compensation") == before + 1

    async def test_after_a_completion_a_late_event_is_late(self, clock):
        late = events_counted("inventory", "order.created", "late")
        after = events_counted("inventory", "order.created", "after_completion")
        async with Participant(clock) as one:
            await one.reserve()
            await one.deliver(event(SHIPPED, 10), 11)  # on time: completed
            await one.deliver(event("order.created", 31, data={"order_id": "o-2"}), 32)
            await one.deliver(event("order.created", 12, data={"order_id": "o-3"}), 13)
            assert one.store.reserved == ["o-1"]
        assert events_counted("inventory", "order.created", "late") == late + 1
        assert events_counted("inventory", "order.created", "after_completion") == after + 1


class TestHandlersOfCompletions:
    async def test_a_participant_handling_the_completion_does_not_run_a_late_one(self, clock):
        class Notifier(ChoreographedSaga):
            def __init__(self) -> None:
                super().__init__(name="notifier")
                self.notified: list[str] = []

            @on_event(SHIPPED)
            async def notify(self, event: Event) -> None:
                self.notified.append(event.event_id)

        bus = EventBus()
        notifier = Notifier()
        engine = ChoreographyEngine(bus, choreography=blueprint([notifier], SHIPPED))
        engine.register(notifier)
        await engine.start()
        try:
            clock.at = NOW + seconds(32)
            await bus.publish(event(SHIPPED, 31))
            assert notifier.notified == []
        finally:
            await engine.stop()
