"""A choreography participant waits for several events of a transaction: joins (#629).

``@on_all`` and ``on_all()``: once, in any order, durable, within a window, per tenant.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sagaz.choreography import (
    COMPENSATE,
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
    compensate,
    join_key,
    on_all,
    on_event,
)
from sagaz.choreography._joins import JOIN_INCOMPLETE
from sagaz.choreography.state import InMemoryParticipantState
from sagaz.choreography.state.sqlite import SQLiteParticipantState
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage.saga_log import InMemorySagaLogStore
from tests.unit._blueprint import ending

pytestmark = pytest.mark.filterwarnings("ignore:.*completion_events.*:DeprecationWarning")

ORDER, PAYMENT = "order.created", "payment.received"
KEY = join_key({ORDER, PAYMENT})


class Fulfilment(ChoreographedSaga):
    def __init__(self, fail: bool = False) -> None:
        super().__init__(name="fulfilment")
        self.shipped: list[dict[str, Any]] = []
        self.recalled: list[dict[str, Any]] = []
        self.fail = fail

    @on_all({ORDER, PAYMENT}, within=timedelta(hours=4), max_retries=0)
    async def ship(self, events: dict[str, Event]) -> None:
        self.shipped.append({kind: dict(e.data) for kind, e in events.items()})
        await self.emit("order.packed", {"order": events[ORDER].data["order"]})

    @compensate(KEY)
    async def recall(self, event: Event) -> None:
        self.recalled.append(dict(event.data))


class Courier(ChoreographedSaga):
    def __init__(self, fail: bool = False) -> None:
        super().__init__(name="courier")
        self.fail = fail

    @on_event("order.packed", max_retries=0)
    async def deliver(self, event: Event) -> None:
        if self.fail:
            msg = "no courier"
            raise RuntimeError(msg)
        await self.emit("order.shipped", dict(event.data))


class Shop:
    def __init__(
        self, *, state: Any = None, fulfilment: ChoreographedSaga | None = None, fail: bool = False
    ) -> None:
        self.bus = EventBus()
        self.engine = ChoreographyEngine(self.bus, state=state)
        self.tracker = ChoreographyTracker(self.bus, choreography=ending({"order.shipped"}))
        self.fulfilment = fulfilment or Fulfilment()
        self.courier = Courier(fail)
        for participant in (self.fulfilment, self.courier):
            self.engine.register(participant)

    async def __aenter__(self) -> Shop:
        await self.tracker.start()
        await self.engine.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.engine.stop()
        await self.tracker.stop()

    async def send(self, kind: str, tenant: str = "default", saga_id: str = "o-1") -> Event:
        event = Event(kind, {"order": saga_id}, saga_id=saga_id, tenant_id=tenant, source="web")
        await self.bus.publish(event)
        return event

    def types(self) -> list[str]:
        return [e.event_type for e in self.bus.published]


class TestOnce:
    @pytest.mark.parametrize("order", [(ORDER, PAYMENT), (PAYMENT, ORDER)])
    async def test_it_runs_once_all_arrived_in_any_order(self, order):
        async with Shop() as shop:
            await shop.send(order[0])
            assert shop.fulfilment.shipped == []
            await shop.send(order[1])
            assert shop.fulfilment.shipped == [{ORDER: {"order": "o-1"}, PAYMENT: {"order": "o-1"}}]
            assert (await shop.tracker.status("o-1")).status == "completed"

    async def test_a_duplicate_counts_once(self):
        async with Shop() as shop:
            first = await shop.send(ORDER)
            await shop.bus.publish(first)
            assert shop.fulfilment.shipped == []
            await shop.send(PAYMENT)
            await shop.send(PAYMENT)
            assert len(shop.fulfilment.shipped) == 1

    async def test_two_transactions_join_apart(self):
        async with Shop() as shop:
            await shop.send(ORDER, saga_id="o-1")
            await shop.send(PAYMENT, saga_id="o-2")
            assert shop.fulfilment.shipped == []
            await shop.send(PAYMENT, saga_id="o-1")
            assert [s[ORDER]["order"] for s in shop.fulfilment.shipped] == ["o-1"]

    async def test_events_of_two_tenants_never_join(self):
        async with Shop() as shop:
            await shop.send(ORDER, tenant="acme")
            await shop.send(PAYMENT, tenant="globex")
            assert shop.fulfilment.shipped == []
            await shop.send(PAYMENT, tenant="acme")
            assert len(shop.fulfilment.shipped) == 1

    async def test_replicas_on_one_state_run_it_once(self, tmp_path):
        state = SQLiteParticipantState(str(tmp_path / "state.db"))
        one, two = Shop(state=state), Shop(state=state)
        async with one, two:
            order = Event(ORDER, {"order": "o-1"}, saga_id="o-1", source="web")
            payment = Event(PAYMENT, {"order": "o-1"}, saga_id="o-1", source="pay")
            await asyncio.gather(one.bus.publish(order), two.bus.publish(payment))
            await asyncio.gather(one.bus.publish(payment), two.bus.publish(order))
        await state.close()
        assert len(one.fulfilment.shipped) + len(two.fulfilment.shipped) == 1


class TestDurable:
    async def test_a_restart_keeps_the_contributions(self, tmp_path):
        path = str(tmp_path / "state.db")
        state = SQLiteParticipantState(path)
        async with Shop(state=state) as before:
            await before.send(ORDER)
        await state.close()
        state = SQLiteParticipantState(path)
        async with Shop(state=state) as after:
            await after.send(PAYMENT)
            assert len(after.fulfilment.shipped) == 1
        await state.close()


class Flaky(Fulfilment):
    """Fails its first run: the delivery is retried, and the join runs once more."""

    def __init__(self) -> None:
        super().__init__()
        self.runs = 0

    @on_all({ORDER, PAYMENT}, within=timedelta(hours=4), max_retries=1)
    async def ship(self, events: dict[str, Event]) -> None:
        self.runs += 1
        if self.runs == 1:
            msg = "the warehouse is busy"
            raise RuntimeError(msg)
        self.shipped.append({kind: dict(e.data) for kind, e in events.items()})
        await self.emit("order.packed", {"order": events[ORDER].data["order"]})


class TestRedelivery:
    """Joins under redelivery, retries, concurrency and restart (#745)."""

    async def test_a_contribution_redelivered_after_it_fired_does_not_rerun_it(self):
        async with Shop() as shop:
            await shop.send(ORDER)
            payment = await shop.send(PAYMENT)
            await shop.bus.publish(payment)
            await shop.send(ORDER)
            assert len(shop.fulfilment.shipped) == 1
            assert shop.types().count("order.packed") == 1

    async def test_a_failed_run_is_retried_and_ships_once(self):
        async with Shop(fulfilment=Flaky()) as shop:
            await shop.send(ORDER)
            await shop.send(PAYMENT)
            assert shop.fulfilment.runs == 2
            assert len(shop.fulfilment.shipped) == 1
            assert (await shop.tracker.status("o-1")).status == "completed"

    async def test_both_contributions_at_once_run_it_once(self):
        async with Shop() as shop:
            order = Event(ORDER, {"order": "o-1"}, saga_id="o-1", source="web")
            payment = Event(PAYMENT, {"order": "o-1"}, saga_id="o-1", source="pay")
            await asyncio.gather(shop.bus.publish(order), shop.bus.publish(payment))
            assert len(shop.fulfilment.shipped) == 1

    async def test_a_redelivery_after_a_restart_does_not_rerun_a_fired_join(self, tmp_path):
        path = str(tmp_path / "state.db")
        state = SQLiteParticipantState(path)
        async with Shop(state=state) as before:
            await before.send(ORDER)
            payment = await before.send(PAYMENT)
            assert len(before.fulfilment.shipped) == 1
        await state.close()
        state = SQLiteParticipantState(path)
        async with Shop(state=state) as after:
            await after.bus.publish(payment)
            await after.send(ORDER)
            assert after.fulfilment.shipped == []
        await state.close()

    async def test_a_late_contribution_after_the_window_compensated_is_ignored(self):
        async with Shop() as shop:
            await shop.send(PAYMENT)
            later = datetime.now(UTC) + timedelta(hours=5)
            assert await shop.engine.deadlines.expire(later) == 1
            await shop.send(ORDER)
            assert shop.fulfilment.shipped == []
            assert shop.fulfilment.recalled == []  # it never ran: nothing to undo


class TestCompensation:
    async def test_its_action_is_undone_with_the_transaction(self):
        async with Shop(fail=True) as shop:
            await shop.send(ORDER)
            await shop.send(PAYMENT)
            assert COMPENSATE in shop.types()
        assert shop.fulfilment.recalled == [{ORDER: {"order": "o-1"}, PAYMENT: {"order": "o-1"}}]

    async def test_a_contribution_after_compensation_is_ignored(self):
        async with Shop() as shop:
            await shop.send(ORDER)
            await shop.bus.publish(Event(COMPENSATE, {"reason": "test"}, saga_id="o-1"))
            await shop.send(PAYMENT)
            assert shop.fulfilment.shipped == []


class TestWindow:
    async def test_an_incomplete_join_compensates_when_its_window_ends(self):
        async with Shop() as shop:
            await shop.send(ORDER)
            now = datetime.now(UTC)
            assert await shop.engine.deadlines.expire(now) == 0  # not yet
            assert await shop.engine.deadlines.expire(now + timedelta(hours=5)) == 1
            (request,) = [e for e in shop.bus.published if e.event_type == COMPENSATE]
            assert {k: request.data[k] for k in ("participant", "reason", "join")} == {
                "participant": "fulfilment",
                "reason": JOIN_INCOMPLETE,
                "join": KEY,
            }
            assert "deadline" in request.data
            await shop.send(PAYMENT)
            assert shop.fulfilment.shipped == []
            assert await shop.engine.deadlines.expire(now + timedelta(hours=10)) == 0

    async def test_a_join_that_fired_does_not_expire(self):
        async with Shop() as shop:
            await shop.send(ORDER)
            await shop.send(PAYMENT)
            later = datetime.now(UTC) + timedelta(hours=5)
            assert await shop.engine.deadlines.expire(later) == 0


class TestImperative:
    async def test_on_all(self):
        got: list[set[str]] = []
        undone: list[str] = []

        async def ship(events, participant):
            got.append(set(events))
            await participant.emit("order.packed", {"order": "o-1"})

        async def recall(event, participant):
            undone.append(event.event_type)

        fulfilment = ChoreographedSaga(name="fulfilment").on_all(
            [ORDER, PAYMENT], ship, recall, max_retries=0
        )
        async with Shop(fulfilment=fulfilment, fail=True) as shop:
            await shop.send(PAYMENT)
            await shop.send(ORDER)
        assert got == [{ORDER, PAYMENT}]
        assert undone == [KEY]


class TestDefinition:
    def test_it_takes_two_or_more_event_types(self):
        with pytest.raises(SagaDefinitionError, match="set of event types"):
            on_all(ORDER)
        with pytest.raises(SagaDefinitionError, match="two or more"):
            on_all({ORDER})
        with pytest.raises(SagaDefinitionError, match="within"):
            on_all({ORDER, PAYMENT}, within=-1)

    def test_an_event_type_has_one_handler(self):
        class Both(ChoreographedSaga):
            @on_event(ORDER)
            async def note(self, event: Event) -> None: ...

            @on_all({ORDER, PAYMENT})
            async def ship(self, events: dict[str, Event]) -> None: ...

        with pytest.raises(SagaDefinitionError, match="two handlers"):
            Both()

    def test_an_event_type_feeds_one_join(self):
        async def ship(events, participant): ...

        saga = ChoreographedSaga(name="f").on_all([ORDER, PAYMENT], ship)
        with pytest.raises(SagaDefinitionError, match="already feeds"):
            saga.on_all([ORDER, "stock.reserved"], ship)

    def test_the_key_is_stable(self):
        assert join_key([PAYMENT, ORDER]) == "order.created & payment.received"


async def test_memory_state_is_the_default():
    assert isinstance(Shop().fulfilment._state, InMemoryParticipantState)


def test_a_state_that_reads_no_actions_back_is_refused():
    class Forgetful(InMemoryParticipantState):
        actions = InMemoryParticipantState.__mro__[1].actions

    engine = ChoreographyEngine(EventBus(), state=Forgetful())
    with pytest.raises(SagaDefinitionError, match="joins"):
        engine.register(Fulfilment())


@pytest.fixture(params=["memory", "sqlite", "log-memory", "log-sqlite", "postgresql"])
def where(request, tmp_path) -> dict[str, Any]:
    """Where participants keep their state; the same for every process of a test."""
    if request.param == "postgresql":
        url = os.environ.get("SAGAZ_TEST_POSTGRES_URL")
        if not url:
            pytest.skip("SAGAZ_TEST_POSTGRES_URL is not set")
        return {"state": url}
    return {
        "memory": lambda: {"state": InMemoryParticipantState()},
        "sqlite": lambda: {"state": f"sqlite://{tmp_path / 'state.db'}"},
        "log-memory": lambda: {"saga_log": InMemorySagaLogStore()},
        "log-sqlite": lambda: {"saga_log": f"sqlite://{tmp_path / 'log.db'}"},
    }[request.param]()


async def process(where: dict[str, Any], *events: Event) -> Fulfilment:
    """A fresh engine and participant on *where*, which handle *events*."""
    engine = ChoreographyEngine(EventBus(), relay_interval=3600, **where)
    fulfilment = Fulfilment()
    engine.register(fulfilment)
    await engine.start()
    try:
        for event in events:
            await engine._bus.publish(event)
    finally:
        await engine.stop()
        if isinstance(where.get("saga_log"), str):
            await engine._state.log.close()
        elif isinstance(where.get("state"), str):
            await engine._state.close()
    return fulfilment


class TestBackends:
    async def test_contributions_of_two_processes_join_once(self, where):
        saga_id = f"o-{uuid.uuid4()}"
        order = Event(ORDER, {"order": saga_id}, saga_id=saga_id, source="web")
        payment = Event(PAYMENT, {"order": saga_id}, saga_id=saga_id, source="pay")
        first = await process(where, order)
        second = await process(where, payment, order, payment)
        assert first.shipped == []
        assert len(second.shipped) == 1
