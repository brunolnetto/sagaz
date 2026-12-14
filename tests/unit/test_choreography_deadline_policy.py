"""The deadline policy per transaction and per engine (#818).

``begin(deadline_policy=...)`` takes precedence, then the participant's declared
``deadline_policy``, then its engine's ``deadline_policy``, then processing time. A
per-transaction event-time policy travels with the events (#817), so participants that
did not opt in judge lateness from the envelope, without a store lookup.

The engine's clock is ``_lateness.utcnow`` (the ``clock`` fixture of
``test_choreography_lateness``); event times are near the real clock, ahead of the
real-clock deadline watcher, which never fires during a test.
"""

from __future__ import annotations

import pytest

from sagaz.choreography import (
    EVENT_TIME,
    LATE_EVENT,
    ChoreographedSaga,
    ChoreographyEngine,
    DeadlinePolicy,
    Event,
    EventBus,
    _lateness,
)
from sagaz.choreography.state import InMemoryParticipantState
from sagaz.choreography.state.sqlite import SQLiteParticipantState
from sagaz.core.exceptions import SagaDefinitionError
from tests.unit.test_choreography_compensation import Orders
from tests.unit.test_choreography_lateness import (
    SHIPPED,
    Owner,
    Shop,
    clock,  # noqa: F401 - a fixture
    compensations,
    reports,
    seconds,
)

EVENT_10 = DeadlinePolicy.event_time(allowed_lateness=10)
EVENT_5 = DeadlinePolicy.event_time(allowed_lateness=5)
EVENT_20 = DeadlinePolicy.event_time(allowed_lateness=20)
PROCESSING = DeadlinePolicy()


class Declared(ChoreographedSaga):
    """A participant whose class declares *policy*, or none (``None``)."""

    def __init__(self, policy: DeadlinePolicy | None) -> None:
        super().__init__(name="orders")
        if policy is not None:
            self.deadline_policy = policy


async def begin(shop: Shop, policy: DeadlinePolicy | None = None, **options) -> Event:
    """Begin the shop's transaction with a 30 s deadline and *policy*, if given."""
    if policy is not None:
        options["deadline_policy"] = policy
    shop.first = await shop.orders.begin(
        "order.created", {"order_id": "o-1"}, deadline=30, **options
    )
    return shop.first


class Lookups:
    """Who called ``state.deadline`` (the participant names), a spy on *state*."""

    def __init__(self, state: InMemoryParticipantState, monkeypatch) -> None:
        self.names: list[str] = []
        real = state.deadline

        async def spy(participant: str, correlation_id: str):
            self.names.append(participant)
            return await real(participant, correlation_id)

        monkeypatch.setattr(state, "deadline", spy)


class TestPrecedence:
    @pytest.mark.parametrize(
        ("given", "declared", "engine", "lateness"),
        [
            (None, None, None, None),  # the default: processing time
            (None, None, EVENT_20, 20),  # the engine's
            (None, PROCESSING, EVENT_20, None),  # a declared DeadlinePolicy() beats it
            (None, EVENT_5, None, 5),  # the participant's
            (None, EVENT_5, EVENT_20, 5),  # the participant's, over the engine's
            (EVENT_10, None, None, 10),  # the transaction's
            (EVENT_10, EVENT_5, EVENT_20, 10),  # the transaction's, over both
            (PROCESSING, EVENT_5, EVENT_20, None),  # processing time, over both
        ],
    )
    async def test_begin_then_participant_then_engine(
        self, clock, given, declared, engine, lateness
    ):
        state = InMemoryParticipantState()
        owner = Declared(declared)
        async with Shop(clock, state, owner=owner, deadline_policy=engine) as shop:
            first = await begin(shop, given)
            stored = await state.deadline("orders", first.saga_id)
            if lateness is None:
                assert stored.event_due_at is None
                assert first.deadline is None
            else:
                assert stored.event_due_at == shop.at(30)
                assert stored.due_at == shop.at(30 + lateness)
                assert first.deadline is not None
                assert (first.deadline.owner, first.deadline.due_at) == ("orders", stored.due_at)

    def test_undeclared_is_told_apart_from_a_declared_default(self):
        assert ChoreographedSaga.deadline_policy is _lateness.UNDECLARED
        assert Declared(PROCESSING).deadline_policy == _lateness.UNDECLARED
        assert Declared(PROCESSING).deadline_policy is not _lateness.UNDECLARED


class TestPerTransaction:
    async def test_an_event_time_override_is_judged_by_every_participant(self, clock):
        async with Shop(clock, owner=Orders(name="orders")) as shop:
            first = await begin(shop, EVENT_10)
            (reserved,) = [e for e in shop.bus.published if e.event_type == "inventory.reserved"]
            assert reserved.deadline == first.deadline  # it travels
            await shop.deliver(SHIPPED, created=20, arrives=45)  # beyond the lateness
            (request,) = compensations(shop.bus)
            assert request.data["reason"] == LATE_EVENT
            assert request.data["deadline_axis"] == EVENT_TIME
            # Inventory judged the completion late and kept its action for the undo.
            assert shop.inventory.released == ["o-1"]
            assert reports(shop.bus)["inventory"]["undone"] == ["order.created"]
            assert await shop.engine.deadlines.expire(shop.at(100)) == 0  # compensated once
            assert (await shop.tracker.status(first.saga_id)).status == "rolled_back"

    async def test_an_on_time_completion_completes(self, clock):
        async with Shop(clock, owner=Orders(name="orders")) as shop:
            first = await begin(shop, EVENT_10)
            await shop.deliver(SHIPPED, created=20, arrives=35)  # within the lateness
            assert compensations(shop.bus) == []
            assert (await shop.tracker.status(first.saga_id)).status == "completed"

    async def test_a_processing_time_override_of_an_event_time_participant(self, clock):
        async with Shop(clock) as shop:  # Owner: event time, 10 s of lateness
            first = await begin(shop, PROCESSING)
            assert first.deadline is None  # it does not travel
            stored = await shop.orders._state.deadline("orders", first.saga_id)
            assert stored.event_due_at is None
            # Concluded after 30 s of event time: on time for a processing-time deadline.
            await shop.deliver(SHIPPED, created=60, arrives=20, shared=False)
            assert compensations(shop.bus) == []
            assert (await shop.tracker.status(first.saga_id)).status == "completed"

    async def test_other_transactions_keep_the_participants_policy(self, clock):
        async with Shop(clock) as shop:
            await begin(shop, PROCESSING)
            second = await begin(shop, correlation_id="t-2")
            assert second.deadline is not None
            assert second.deadline.due_at == second.created_at + seconds(40)


class TestPerEngine:
    async def test_the_engine_default_is_the_participants(self, clock):
        async with Shop(clock, owner=Orders(name="orders"), deadline_policy=EVENT_10) as shop:
            first = await begin(shop)
            assert first.deadline is not None
            assert first.deadline.due_at == shop.at(40)
            await shop.deliver(SHIPPED, created=31, arrives=32)
            (request,) = compensations(shop.bus)
            assert request.data["reason"] == LATE_EVENT

    async def test_no_policy_anywhere_is_processing_time(self, clock):
        async with Shop(clock, owner=Orders(name="orders")) as shop:
            first = await begin(shop)
            assert first.deadline is None
            assert shop.orders._deadline_scope.engine is None


class TestLookups:
    async def test_participants_not_opted_in_read_the_envelope(self, clock, monkeypatch):
        state = InMemoryParticipantState()
        lookups = Lookups(state, monkeypatch)
        async with Shop(clock, state, owner=Orders(name="orders")) as shop:
            await begin(shop, EVENT_10)
            await shop.deliver("order.created", created=31, arrives=32, data={"order_id": "x"})
            await shop.deliver(SHIPPED, created=31, arrives=33)
            assert lookups.names == []  # every event carried the deadline
            assert len(compensations(shop.bus)) == 1

    async def test_a_processing_time_participant_never_looks_up(self, clock, monkeypatch):
        state = InMemoryParticipantState()
        lookups = Lookups(state, monkeypatch)
        async with Shop(clock, state, owner=Orders(name="orders")) as shop:
            await begin(shop)
            await shop.deliver(SHIPPED, created=31, arrives=33, shared=False)
            assert lookups.names == []
            assert compensations(shop.bus) == []

    async def test_the_owner_of_an_override_judges_an_event_that_lost_it(self, clock, monkeypatch):
        state = InMemoryParticipantState()
        lookups = Lookups(state, monkeypatch)
        async with Shop(clock, state, owner=Orders(name="orders")) as shop:
            await begin(shop, EVENT_10)
            # Re-emitted by a participant before #817: the deadline is gone.
            await shop.deliver(SHIPPED, created=31, arrives=32, shared=False)
            assert set(lookups.names) == {"orders"}  # the owner alone looked it up
            (request,) = compensations(shop.bus)
            assert request.data["reason"] == LATE_EVENT

    async def test_an_engine_default_makes_the_owner_judge_from_its_state(self, clock, monkeypatch):
        state = InMemoryParticipantState()
        lookups = Lookups(state, monkeypatch)
        options = {"owner": Orders(name="orders"), "deadline_policy": EVENT_10}
        async with Shop(clock, state, shared_deadlines=False, **options) as shop:
            await begin(shop)
            await shop.deliver(SHIPPED, created=31, arrives=32)
            assert "orders" in lookups.names
            assert len(compensations(shop.bus)) == 1


class TestDurable:
    async def test_a_restart_keeps_the_overrides_effect(self, clock, tmp_path):
        path = str(tmp_path / "state.db")
        state = SQLiteParticipantState(path)
        async with Shop(clock, state, owner=Orders(name="orders")) as shop:
            first = await begin(shop, EVENT_10)
        await state.close()

        state = SQLiteParticipantState(path)
        try:
            async with Shop(clock, state, owner=Orders(name="orders")) as restarted:
                restarted.first = first
                stored = await state.deadline("orders", first.saga_id)
                assert (stored.event_due_at, stored.due_at) == (shop.at(30), shop.at(40))
                await restarted.deliver(SHIPPED, created=31, arrives=32)
                (request,) = compensations(restarted.bus)
                assert request.data["reason"] == LATE_EVENT
                assert restarted.inventory.released == ["o-1"]
        finally:
            await state.close()

    async def test_a_restart_keeps_a_processing_time_override(self, clock, tmp_path):
        path = str(tmp_path / "state.db")
        state = SQLiteParticipantState(path)
        async with Shop(clock, state) as shop:  # Owner: event time
            first = await begin(shop, PROCESSING)
        await state.close()

        state = SQLiteParticipantState(path)
        try:
            async with Shop(clock, state) as restarted:
                restarted.first = first
                assert (await state.deadline("orders", first.saga_id)).event_due_at is None
                # The owner looks it up (its policy is event time): processing time.
                await restarted.deliver(SHIPPED, created=60, arrives=20, shared=False)
                assert compensations(restarted.bus) == []
        finally:
            await state.close()


class Legacy(InMemoryParticipantState):
    """A state that predates #749: it cannot keep event-time deadlines."""

    deadline = _lateness.ParticipantState.deadline
    claim_deadline = _lateness.ParticipantState.claim_deadline


class TestValidation:
    async def test_a_policy_that_is_not_a_deadline_policy_is_refused(self, clock):
        wrong: dict[str, object] = {"deadline_policy": "event"}
        async with Shop(clock, owner=Orders(name="orders")) as shop:
            with pytest.raises(TypeError, match="deadline_policy"):
                await begin(shop, **wrong)
            assert shop.bus.published == []

    async def test_a_policy_without_a_deadline_is_refused(self, clock):
        async with Shop(clock, owner=Orders(name="orders")) as shop:
            with pytest.raises(SagaDefinitionError, match="deadline="):
                await shop.orders.begin("order.created", deadline_policy=EVENT_10)
            assert shop.bus.published == []

    async def test_a_state_without_event_time_deadlines_refuses_an_override(self, clock):
        async with Shop(clock, Legacy(), owner=Orders(name="orders")) as shop:
            with pytest.raises(SagaDefinitionError, match="event-time deadlines"):
                await begin(shop, EVENT_10)
            assert shop.bus.published == []

    async def test_a_state_without_event_time_deadlines_refuses_the_engine_default(self, clock):
        options = {"owner": Orders(name="orders"), "deadline_policy": EVENT_10}
        async with Shop(clock, Legacy(), **options) as shop:
            with pytest.raises(SagaDefinitionError, match="event-time deadlines"):
                await begin(shop)

    async def test_a_processing_time_override_needs_no_event_time_state(self, clock):
        async with Shop(clock, Legacy(), owner=Owner()) as shop:
            first = await begin(shop, PROCESSING)
            assert first.deadline is None

    @pytest.mark.parametrize("bad", ["event", EVENT_TIME, 10, {"axis": "event"}])
    def test_an_engine_policy_that_is_not_a_deadline_policy_is_refused(self, bad):
        with pytest.raises(TypeError, match="deadline_policy"):
            ChoreographyEngine(EventBus(), deadline_policy=bad)

    def test_bad_values_are_refused_by_the_policy(self):
        with pytest.raises(SagaDefinitionError, match="allowed_lateness"):
            DeadlinePolicy.event_time(allowed_lateness=-1)
