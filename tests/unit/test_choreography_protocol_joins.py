"""Joins in a choreography's protocol, with convergent entry points (#1034).

``Role(joins=)``: checked on construction, serialized, in the digest and the release
diff, and in ``check_graph()``; a participant's ``@on_all`` is checked against its role;
two entry points that converge on a join each ``begin()`` the same correlation id.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from sagaz.choreography import (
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
from sagaz.choreography.protocol import Choreography, Role
from sagaz.choreography.state import InMemoryParticipantState
from sagaz.core.exceptions import SagaAlreadyExistsError, SagaDefinitionError
from sagaz.core.listeners import SagaListener

ORDER, PAYMENT, PACKED, SHIPPED = (
    "order.created",
    "payment.received",
    "order.packed",
    "order.shipped",
)
KEY = join_key({ORDER, PAYMENT})


def fulfilment_role(**changes: Any) -> Role:
    fields: dict[str, Any] = {
        "handles": {ORDER: {PACKED}, PAYMENT: {PACKED}},
        "joins": [{ORDER, PAYMENT}],
        "compensates": {KEY},
    }
    return Role(**{**fields, **changes})


def checkout(fulfilment: Role | None = None, version: str = "1.0.0", **roles: Role) -> Choreography:
    """Orders and payments each begin the transaction; fulfilment joins them."""
    base = {
        "orders": Role(emits={ORDER}),
        "payments": Role(emits={PAYMENT}),
        "fulfilment": fulfilment or fulfilment_role(),
        "courier": Role(handles={PACKED: {SHIPPED}}),
    }
    return Choreography(
        "checkout", version=version, roles={**base, **roles}, completion_events={SHIPPED}
    )


class TestRole:
    def test_a_role_declares_its_joins_and_compensates_one_by_name(self):
        role = fulfilment_role()
        assert role.joins == frozenset({frozenset({ORDER, PAYMENT})})
        assert role.compensates == frozenset({KEY})

    def test_it_round_trips_and_changes_the_digest(self):
        role = fulfilment_role()
        assert Role.from_dict(role.to_dict()) == role
        assert role.to_dict()["joins"] == [[ORDER, PAYMENT]]
        assert Choreography.from_dict(checkout().to_dict()) == checkout()
        unjoined = checkout(Role(handles={ORDER: {PACKED}, PAYMENT: {PACKED}}))
        assert unjoined.digest != checkout().digest

    def test_a_role_without_joins_keeps_the_layout_it_had(self):
        assert "joins" not in Role(handles={ORDER: set()}).to_dict()

    @pytest.mark.parametrize(
        ("joins", "message"),
        [
            ([{ORDER}], "two or more"),
            ([{ORDER, "refund.asked"}], "does not handle"),
            ([{ORDER, PAYMENT}, {PAYMENT, "x"}], "feed both"),
            ("order.created", "list of sets"),
            (["order.created"], "not one string"),
        ],
    )
    def test_a_malformed_join_is_refused(self, joins, message):
        handles = {ORDER: {PACKED}, PAYMENT: {PACKED}, "x": {PACKED}}
        with pytest.raises(SagaDefinitionError, match=message):
            Role(handles=handles, joins=joins)

    def test_the_event_types_of_a_join_emit_the_same_types(self):
        with pytest.raises(SagaDefinitionError, match="must emit the same types"):
            Role(handles={ORDER: {PACKED}, PAYMENT: set()}, joins=[{ORDER, PAYMENT}])

    def test_a_join_is_compensated_by_its_name_not_by_its_events(self):
        with pytest.raises(SagaDefinitionError, match="name the join"):
            fulfilment_role(compensates={ORDER})
        with pytest.raises(SagaDefinitionError, match="no handler|not handle|handles"):
            Role(handles={ORDER: {PACKED}}, compensates={KEY})

    def test_a_serialized_join_must_be_lists(self):
        data = fulfilment_role().to_dict()
        with pytest.raises(SagaDefinitionError, match="list of lists"):
            Role.from_dict({**data, "joins": "order.created"})


class TestGraph:
    def test_a_sound_choreography_with_convergent_entries_has_no_finding(self):
        assert checkout().check_graph() == ()
        assert checkout().convergent_entries == frozenset({ORDER, PAYMENT})

    def test_a_join_waiting_for_an_unreachable_event_is_reported(self):
        # Payments no longer begins: nothing produces the payment for the join.
        found = checkout(payments=Role(handles={"refund.asked": set()})).check_graph(
            external_events={"refund.asked"}
        )
        rules = [f.rule for f in found]
        assert "join_unreachable" in rules
        (join,) = [f for f in found if f.rule == "join_unreachable"]
        assert join.events == (ORDER, PAYMENT)
        assert join.roles == ("fulfilment",)
        assert "wait forever" in join.message

    def test_a_join_opens_its_emissions_only_once_complete(self):
        # Without the payment entry point, the order alone cannot reach completion.
        found = checkout(payments=Role(handles={"refund.asked": set()})).check_graph(
            external_events={"refund.asked"}
        )
        assert "completion_unreachable" in [f.rule for f in found]

    def test_alternative_entry_points_do_not_converge(self):
        # Two ways to start, each leading to completion on its own.
        alternative = Choreography(
            "checkout",
            roles={
                "web": Role(emits={ORDER}),
                "phone": Role(emits={"call.taken"}),
                "fulfilment": Role(handles={ORDER: {SHIPPED}, "call.taken": {SHIPPED}}),
            },
            completion_events={SHIPPED},
        )
        assert alternative.check_graph() == ()
        assert alternative.convergent_entries == frozenset()

    def test_a_cycle_through_a_join_is_reported(self):
        looping = checkout(courier=Role(handles={PACKED: {SHIPPED, PAYMENT}}))
        assert "cycle" in [f.rule for f in looping.check_graph()]


class TestRelease:
    def test_adding_and_removing_a_join_is_major(self):
        unjoined = checkout(Role(handles={ORDER: {PACKED}, PAYMENT: {PACKED}}))
        added = checkout(version="2.0.0").release_diff(unjoined)
        assert [(c.level, c.kind) for c in added.changes if "join" in c.kind] == [
            ("major", "join_added")
        ]
        removed = Choreography.from_dict({**unjoined.to_dict(), "version": "2.0.0"}).release_diff(
            checkout()
        )
        assert ("major", "join_removed") in [(c.level, c.kind) for c in removed.changes]


# ----------------------------------------------------------------------
# Participants bound to the protocol
# ----------------------------------------------------------------------


class Fulfilment(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="fulfilment")
        self.shipped: list[set[str]] = []

    @on_all({ORDER, PAYMENT}, within=timedelta(hours=1), emits={PACKED}, max_retries=0)
    async def ship(self, events: dict[str, Event]) -> None:
        self.shipped.append(set(events))
        await self.emit(PACKED, {})

    @compensate(KEY)
    async def recall(self, event: Event) -> None: ...


class Courier(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="courier")

    @on_event(PACKED, emits={SHIPPED}, max_retries=0)
    async def deliver(self, event: Event) -> None:
        await self.emit(SHIPPED, {})


class Starter(ChoreographedSaga):
    """A participant that only begins transactions."""


class Starts(SagaListener):
    def __init__(self) -> None:
        self.started: list[dict[str, Any]] = []

    async def on_saga_start(self, saga_name: str, saga_id: str, ctx: dict[str, Any]) -> None:
        self.started.append(ctx)


class Shop:
    def __init__(self, choreography: Choreography | None = None) -> None:
        self.choreography = choreography or checkout()
        self.bus = EventBus()
        self.state = InMemoryParticipantState()
        self.engine = ChoreographyEngine(self.bus, state=self.state, choreography=self.choreography)
        self.starts = Starts()
        self.tracker = ChoreographyTracker(
            self.bus, choreography=self.choreography, listeners=[self.starts]
        )
        self.fulfilment = Fulfilment()
        self.orders, self.payments = Starter(name="orders"), Starter(name="payments")
        for participant in (self.orders, self.payments, self.fulfilment, Courier()):
            self.engine.register(participant)

    async def __aenter__(self) -> Shop:
        await self.tracker.start()
        await self.engine.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.engine.stop()
        await self.tracker.stop()


class TestParticipants:
    async def test_convergent_entry_points_begin_one_transaction_and_it_completes(self):
        async with Shop() as shop:
            await shop.orders.begin(ORDER, {"order": 1}, correlation_id="o-1")
            await shop.payments.begin(PAYMENT, {"amount": 10}, correlation_id="o-1")
            assert shop.fulfilment.shipped == [{ORDER, PAYMENT}]
            status = await shop.tracker.status("o-1")
            assert status.status == "completed"
            assert status.initiators() == ["orders", "payments"]
            assert len(shop.starts.started) == 1  # announced once
            # Each entry point still runs once per correlation id.
            with pytest.raises(SagaAlreadyExistsError):
                await shop.orders.begin(ORDER, {"order": 1}, correlation_id="o-1")

    async def test_alternative_entry_points_keep_one_claim(self):
        alternative = Choreography(
            "checkout",
            roles={
                "orders": Role(emits={ORDER}),
                "payments": Role(emits={PAYMENT}),
                "fulfilment": Role(handles={ORDER: {SHIPPED}, PAYMENT: {SHIPPED}}),
            },
            completion_events={SHIPPED},
        )
        bus, state = EventBus(), InMemoryParticipantState()
        engine = ChoreographyEngine(bus, state=state, choreography=alternative)
        orders, payments = Starter(name="orders"), Starter(name="payments")

        class Ships(ChoreographedSaga):
            @on_event(ORDER, emits={SHIPPED})
            async def by_order(self, event: Event) -> None: ...

            @on_event(PAYMENT, emits={SHIPPED})
            async def by_payment(self, event: Event) -> None: ...

        for participant in (orders, payments, Ships(name="fulfilment")):
            engine.register(participant)
        await engine.start()
        try:
            await orders.begin(ORDER, correlation_id="o-1")
            with pytest.raises(SagaAlreadyExistsError):
                await payments.begin(PAYMENT, correlation_id="o-1")
        finally:
            await engine.stop()

    def test_a_participant_whose_joins_differ_from_its_role_is_refused(self):
        unjoined = checkout(Role(handles={ORDER: {PACKED}, PAYMENT: {PACKED}}, compensates=()))
        engine = ChoreographyEngine(EventBus(), choreography=unjoined)
        with pytest.raises(SagaDefinitionError, match="join for"):
            engine.register(Fulfilment())

    def test_a_role_join_the_participant_does_not_run_is_refused(self):
        class Plain(ChoreographedSaga):
            @on_event(ORDER, emits={PACKED})
            async def a(self, event: Event) -> None: ...

            @on_event(PAYMENT, emits={PACKED})
            async def b(self, event: Event) -> None: ...

        engine = ChoreographyEngine(
            EventBus(), choreography=checkout(fulfilment_role(compensates=()))
        )
        with pytest.raises(SagaDefinitionError, match="join missing"):
            engine.register(Plain(name="fulfilment"))
