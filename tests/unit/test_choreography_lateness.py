"""Event-time deadlines, allowed lateness and late events (#749, #817).

The deadline travels with the transaction's events (#817): every participant judges
lateness, so a late completion leaves the participants' actions for the owner's
compensation to undo, and the transaction ends ``rolled_back``. The other participants
are registered before the owner, so they receive each event first, as they may on a
distributed bus.

The engine's clock is ``sagaz.choreography._lateness.utcnow``: the tests set it to a
moment relative to the first event's ``created_at``, and give each event its own
``created_at``, so no test sleeps.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import pytest
from prometheus_client import REGISTRY

from sagaz.choreography import (
    COMPENSATE,
    COMPENSATED,
    EVENT_TIME,
    LATE_EVENT,
    PROCESSING_TIME,
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    DeadlinePolicy,
    Event,
    EventBus,
    _lateness,
    on_event,
)
from sagaz.choreography._deadlines import DEADLINE_EXCEEDED
from sagaz.choreography.state import InMemoryParticipantState
from sagaz.choreography.state.sqlite import SQLiteParticipantState
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit._blueprint import blueprint
from tests.unit.test_choreography_compensation import Inventory, Orders

SHIPPED = "order.shipped"


def seconds(n: float) -> timedelta:
    return timedelta(seconds=n)


def compensations(bus: EventBus) -> list[Event]:
    return [e for e in bus.published if e.event_type == COMPENSATE]


def reports(bus: EventBus) -> dict[str, dict]:
    """Each participant's ``choreography.compensated`` report, by participant."""
    return {e.data["participant"]: e.data for e in bus.published if e.event_type == COMPENSATED}


def events_counted(participant: str, event_type: str, outcome: str) -> float:
    labels = {"participant": participant, "event_type": event_type, "outcome": outcome}
    return REGISTRY.get_sample_value("sagaz_choreography_events_total", labels) or 0.0


class Owner(ChoreographedSaga):
    """Begins transactions with an event-time deadline: 30 s, then 10 s of lateness."""

    deadline_policy = DeadlinePolicy.event_time(allowed_lateness=10)

    def __init__(self) -> None:
        super().__init__(name="orders")
        self.charged: list[str] = []

    @on_event("payment.charged")
    async def note(self, event: Event) -> None:
        self.charged.append(event.event_id)


@pytest.fixture
def clock(monkeypatch):
    """The engine's clock: ``clock.at`` (real time while it is ``None``)."""

    class Clock:
        at: datetime | None = None

    fake = Clock()
    monkeypatch.setattr(_lateness, "utcnow", lambda: fake.at or datetime.now(UTC))
    return fake


@pytest.fixture(params=["memory", "sqlite"])
async def state(request, tmp_path):
    if request.param == "memory":
        yield InMemoryParticipantState()
        return
    sqlite_state = SQLiteParticipantState(str(tmp_path / "state.db"))
    yield sqlite_state
    await sqlite_state.close()


class Shipping(ChoreographedSaga):
    """Publishes the completion: nothing to undo, it reports a compensation all the same."""

    def __init__(self) -> None:
        super().__init__(name="shipping")


class Shop:
    def __init__(
        self, clock, state=None, owner: ChoreographedSaga | None = None, **options
    ) -> None:
        self.clock = clock
        self.bus = EventBus()
        self.orders = owner or Owner()
        self.inventory = Inventory()
        # The others first: they receive the completion before the owner judges it.
        participants = (self.inventory, Shipping(), self.orders)
        protocol = blueprint(
            participants,
            SHIPPED,
            entries={self.orders.name: {"order.created"}, "shipping": {SHIPPED, "payment.charged"}},
        )
        self.engine = ChoreographyEngine(self.bus, choreography=protocol, state=state, **options)
        self.tracker = ChoreographyTracker(self.bus, choreography=protocol)
        for participant in participants:
            self.engine.register(participant)
        self.first: Event | None = None

    async def __aenter__(self) -> Shop:
        await self.tracker.start()
        await self.engine.start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.engine.stop()
        await self.tracker.stop()

    async def begin(self) -> Event:
        self.first = await self.orders.begin("order.created", {"order_id": "o-1"}, deadline=30)
        return self.first

    def at(self, offset: float) -> datetime:
        assert self.first is not None
        return self.first.created_at + seconds(offset)

    async def deliver(
        self,
        event_type: str,
        *,
        created: float,
        arrives: float,
        data: dict | None = None,
        shared: bool = True,
    ) -> Event:
        """Publish *event_type*, concluded *created* s and arriving *arrives* s after begin.

        It carries the transaction's deadline, unless *shared* is False (an envelope from
        a publisher before #817).
        """
        assert self.first is not None
        event = Event(
            event_type,
            data or {},
            saga_id=self.first.saga_id,
            created_at=self.at(created),
            source="shipping",
            deadline=self.first.deadline if shared else None,
        )
        self.clock.at = self.at(arrives)
        await self.bus.publish(event)
        return event


class TestDefault:
    def test_the_default_is_processing_time(self):
        assert ChoreographedSaga.deadline_policy == DeadlinePolicy()
        assert DeadlinePolicy().axis == PROCESSING_TIME
        assert DeadlinePolicy().lateness == timedelta(0)

    async def test_a_processing_time_deadline_keeps_its_meaning(self, clock):
        async with Shop(clock, owner=Orders(name="orders")) as shop:
            first = await shop.begin()
            deadline = await shop.orders._state.deadline("orders", first.saga_id)
            assert deadline.event_due_at is None  # stored as before #749
            # A completion concluded after the deadline still completes the transaction.
            await shop.deliver(SHIPPED, created=60, arrives=20)
            assert compensations(shop.bus) == []
            assert await shop.engine.deadlines.expire(shop.at(100)) == 0
            assert (await shop.tracker.status(first.saga_id)).status == "completed"


class TestEventTime:
    async def test_on_time_completion_arriving_within_the_lateness_completes(self, clock, state):
        async with Shop(clock, state) as shop:
            first = await shop.begin()
            deadline = await state.deadline("orders", first.saga_id)
            assert deadline.event_due_at == shop.at(30)
            assert deadline.due_at == shop.at(40)
            await shop.deliver(SHIPPED, created=20, arrives=35)  # after the deadline
            assert compensations(shop.bus) == []
            assert await shop.engine.deadlines.expire(shop.at(100)) == 0  # cleared
            assert shop.inventory.released == []
            assert (await shop.tracker.status(first.saga_id)).status == "completed"

    async def test_on_time_completion_arriving_beyond_the_lateness_compensates(self, clock, state):
        before = events_counted("orders", SHIPPED, "late")
        async with Shop(clock, state) as shop:
            first = await shop.begin()
            late = await shop.deliver(SHIPPED, created=20, arrives=45)
            (request,) = compensations(shop.bus)
            assert request.data["reason"] == LATE_EVENT
            assert request.causation_id == late.event_id
            # Inventory received the completion first and kept its action for the undo.
            assert shop.inventory.released == ["o-1"]
            assert reports(shop.bus)["inventory"]["undone"] == ["order.created"]
            assert await shop.engine.deadlines.expire(shop.at(100)) == 0  # compensated once
            status = await shop.tracker.status(first.saga_id)
            assert status.failure["reason"] == LATE_EVENT
            assert status.status == "rolled_back"
        assert events_counted("orders", SHIPPED, "late") == before + 1
        assert events_counted("inventory", SHIPPED, "late") >= 1

    async def test_an_event_concluded_after_the_deadline_compensates(self, clock, state):
        async with Shop(clock, state) as shop:
            first = await shop.begin()
            late = await shop.deliver(SHIPPED, created=30, arrives=31)  # at the deadline
            (request,) = compensations(shop.bus)
            assert request.data == {
                "participant": "orders",
                "reason": LATE_EVENT,
                "deadline": shop.at(30).isoformat(),
                "deadline_axis": EVENT_TIME,
                "late_event_id": late.event_id,
                "late_event_type": SHIPPED,
                "event_time": shop.at(30).isoformat(),
                "recorded_at": shop.at(31).isoformat(),
            }
            assert shop.inventory.released == ["o-1"]
            status = await shop.tracker.status(first.saga_id)
            assert status.failure["reason"] == LATE_EVENT
            assert status.status == "rolled_back"

    async def test_a_late_event_is_not_handled_and_compensates_once(self, clock, state):
        async with Shop(clock, state) as shop:
            await shop.begin()
            on_time = await shop.deliver("payment.charged", created=10, arrives=12)
            assert shop.orders.charged == [on_time.event_id]
            await shop.deliver("payment.charged", created=31, arrives=32)
            await shop.deliver("payment.charged", created=33, arrives=34)
            await shop.deliver(SHIPPED, created=35, arrives=36)
            assert shop.orders.charged == [on_time.event_id]  # the late ones did not run
            assert len(compensations(shop.bus)) == 1

    async def test_a_late_event_under_a_held_claim_does_not_compensate_again(self, clock, state):
        async with Shop(clock, state) as shop:
            first = await shop.begin()
            # Another replica's watcher claimed the expired deadline and is compensating.
            assert await state.claim_deadline("orders", first.saga_id, shop.at(40), seconds(60))
            await shop.deliver(SHIPPED, created=20, arrives=45)
            assert compensations(shop.bus) == []
            assert await state.deadline("orders", first.saga_id) is not None  # not cleared
            # Nobody completed it: the claimer's compensation finds every action.
            assert await state.ended("inventory", first.saga_id) is None
            assert len(shop.engine.holds) == 3

    async def test_the_watcher_waits_for_the_allowed_lateness(self, clock, state):
        async with Shop(clock, state) as shop:
            first = await shop.begin()
            assert await shop.engine.deadlines.expire(shop.at(39)) == 0
            assert await shop.engine.deadlines.expire(shop.at(40)) == 1
            (request,) = compensations(shop.bus)
            assert request.saga_id == first.saga_id
            assert request.data == {
                "participant": "orders",
                "reason": DEADLINE_EXCEEDED,
                "deadline": shop.at(30).isoformat(),
                "deadline_axis": EVENT_TIME,
                "allowed_lateness_until": shop.at(40).isoformat(),
            }
            assert shop.inventory.released == ["o-1"]

    async def test_other_participants_refuse_late_events(self, clock, state):
        """The deadline travels with the events: every participant judges (#817)."""
        before = events_counted("inventory", "order.created", "late")
        async with Shop(clock, state) as shop:
            await shop.begin()
            await shop.deliver("order.created", created=31, arrives=32, data={"order_id": "o-1"})
            assert shop.inventory.reserved == ["o-1"]  # the late one did not run
            assert compensations(shop.bus) == []  # only the owner compensates
        assert events_counted("inventory", "order.created", "late") == before + 1

    async def test_other_participants_handle_old_envelopes_as_before(self, clock, state):
        """An event without the deadline (a publisher before #817): the owner alone judges."""
        async with Shop(clock, state) as shop:
            await shop.begin()
            await shop.deliver(
                "order.created", created=31, arrives=32, data={"order_id": "o-1"}, shared=False
            )
            assert shop.inventory.reserved == ["o-1", "o-1"]
            assert compensations(shop.bus) == []


class TestAfterTheEnd:
    async def test_a_late_event_after_rollback_is_recorded_not_acted_on(self, clock, state, caplog):
        before = events_counted("inventory", "order.created", "after_compensation")
        async with Shop(clock, state) as shop:
            await shop.begin()
            assert await shop.engine.deadlines.expire(shop.at(40)) == 1
            late = await shop.deliver(
                "order.created", created=25, arrives=50, data={"order_id": "o-1"}
            )
            assert shop.inventory.reserved == ["o-1"]  # not acted on
            # Recorded: the participant's delivery record holds it (its recording time).
            assert not await state.first_delivery("inventory", late.event_id)
        assert events_counted("inventory", "order.created", "after_compensation") == before + 1
        assert (
            f"(event time {shop.at(25).isoformat()}, recorded at {shop.at(50).isoformat()})"
            in caplog.text
        )


class TestDurable:
    async def test_an_event_time_deadline_survives_a_restart(self, clock, tmp_path):
        path = str(tmp_path / "state.db")
        state = SQLiteParticipantState(path)
        async with Shop(clock, state) as shop:
            first = await shop.begin()
        await state.close()

        state = SQLiteParticipantState(path)
        try:
            async with Shop(clock, state) as restarted:
                restarted.first = first
                deadline = await state.deadline("orders", first.saga_id)
                assert (deadline.event_due_at, deadline.due_at) == (shop.at(30), shop.at(40))
                await restarted.deliver(SHIPPED, created=31, arrives=32)
                (request,) = compensations(restarted.bus)
                assert request.data["reason"] == LATE_EVENT
        finally:
            await state.close()

    async def test_a_deadline_stored_before_749_reads_as_processing_time(self, tmp_path):
        path = str(tmp_path / "old.db")
        due = datetime(2026, 1, 1, tzinfo=UTC)
        with (
            closing(sqlite3.connect(path)) as conn,
            conn,
        ):  # the table as releases before #749 made it
            conn.execute(
                "CREATE TABLE choreography_deadlines (tenant_id TEXT NOT NULL,"
                " participant TEXT NOT NULL, correlation_id TEXT NOT NULL,"
                " due_at TEXT NOT NULL, claimed_until TEXT,"
                " PRIMARY KEY (tenant_id, participant, correlation_id))"
            )
            conn.execute(
                "INSERT INTO choreography_deadlines VALUES ('default', 'orders', 't-1', ?, NULL)",
                (due.isoformat(),),
            )
        state = SQLiteParticipantState(path)
        try:
            deadline = await state.deadline("orders", "t-1")
            assert (deadline.due_at, deadline.event_due_at) == (due, None)
            await state.set_deadline("orders", "t-2", due, due - seconds(10))
            assert (await state.deadline("orders", "t-2")).event_due_at == due - seconds(10)
        finally:
            await state.close()
        await SQLiteParticipantState(path).close()  # the migration runs once

    async def test_a_log_deadline_stored_before_749_reads_as_processing_time(self, tmp_path):
        path = str(tmp_path / "log.db")
        due = datetime(2026, 1, 1, tzinfo=UTC)
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "CREATE TABLE saga_deadline (tenant_id TEXT NOT NULL,"
                " transaction_id TEXT NOT NULL, owner TEXT NOT NULL,"
                " due_at TEXT NOT NULL, claimed_until TEXT,"
                " PRIMARY KEY (tenant_id, transaction_id, owner))"
            )
            conn.execute(
                "INSERT INTO saga_deadline VALUES ('default', 't-1', 'orders', ?, NULL)",
                (due.isoformat(),),
            )
        store = SQLiteSagaLogStore(path)
        try:
            deadline = await store.deadline("orders", "t-1")
            assert (deadline.due_at, deadline.event_due_at) == (due, None)
        finally:
            await store.close()

    @pytest.mark.parametrize("kind", ["memory", "sqlite"])
    async def test_event_time_deadlines_on_the_unified_saga_log(self, clock, tmp_path, kind):
        log = (
            InMemorySagaLogStore()
            if kind == "memory"
            else SQLiteSagaLogStore(str(tmp_path / "log.db"))
        )
        bus = EventBus()
        orders = Owner()
        protocol = blueprint([orders], SHIPPED, entries={"orders": {"order.created", SHIPPED}})
        engine = ChoreographyEngine(bus, choreography=protocol, saga_log=log, relay_interval=3600)
        engine.register(orders)
        await engine.start()
        try:
            first = await orders.begin("order.created", deadline=30)
            await engine.relay.relay()
            deadline = await log.deadline("orders", first.saga_id)
            assert deadline.event_due_at == first.created_at + seconds(30)
            clock.at = first.created_at + seconds(32)
            late = Event(SHIPPED, saga_id=first.saga_id, created_at=first.created_at + seconds(31))
            await bus.publish(late)
            await engine.relay.relay()
            (request,) = compensations(bus)
            assert request.data["reason"] == LATE_EVENT
            assert await log.deadline("orders", first.saga_id) is None  # compensated
        finally:
            await engine.stop()
            await log.close()


class TestValidation:
    @pytest.mark.parametrize(
        ("options", "match"),
        [
            ({"axis": "wall"}, "deadline axis"),
            ({"axis": True}, "deadline axis"),
            ({"axis": EVENT_TIME, "allowed_lateness": -1}, "allowed_lateness"),
            ({"axis": EVENT_TIME, "allowed_lateness": seconds(-1)}, "allowed_lateness"),
            ({"axis": EVENT_TIME, "allowed_lateness": "10"}, "allowed_lateness"),
            ({"axis": EVENT_TIME, "allowed_lateness": True}, "allowed_lateness"),
            ({"allowed_lateness": 5}, "event-time deadline"),
        ],
    )
    def test_bad_policies_are_refused(self, options, match):
        with pytest.raises(SagaDefinitionError, match=match):
            DeadlinePolicy(**options)

    def test_good_policies(self):
        assert DeadlinePolicy.event_time(seconds(10)).lateness == seconds(10)
        assert DeadlinePolicy(EVENT_TIME, 2.5).lateness == seconds(2.5)
        assert DeadlinePolicy.event_time().lateness == timedelta(0)

    async def test_a_policy_that_is_not_a_deadline_policy_is_refused(self, clock):
        owner = Owner()
        owner.deadline_policy = "event"
        async with Shop(clock, owner=owner) as shop:
            with pytest.raises(TypeError, match="deadline_policy"):
                await shop.begin()
            assert shop.bus.published == []

    async def test_a_state_without_event_time_deadlines_is_refused(self, clock):
        class Legacy(InMemoryParticipantState):
            deadline = _lateness.ParticipantState.deadline
            claim_deadline = _lateness.ParticipantState.claim_deadline

        async with Shop(clock, Legacy()) as shop:
            with pytest.raises(SagaDefinitionError, match="event-time deadlines"):
                await shop.begin()
            assert shop.bus.published == []
