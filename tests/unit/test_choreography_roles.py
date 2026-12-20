"""An engine with ``choreography=`` enforces each participant's role (#757)."""

from __future__ import annotations

import logging
import types
from typing import Any

import pytest
from prometheus_client import REGISTRY

from sagaz.choreography import (
    COMPENSATE,
    ChoreographedSaga,
    Choreographer,
    Choreography,
    ChoreographyEngine,
    ContractViolationError,
    Event,
    EventBus,
    Role,
    RoleScript,
    compensate,
    compensates,
    handles,
    on_event,
)
from sagaz.choreography._lateness import EVENT_TIME
from sagaz.core.exceptions import SagaDefinitionError

checkout = Choreography(
    "checkout",
    completion_events={"order.completed"},
    roles={
        "orders": Role(emits={"order.created"}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved", "stock.missing"}},
            compensates={"order.created"},
            formerly=["stock"],
        ),
        "payments": Role(
            handles={"stock.reserved": {"order.completed"}}, pivots={"stock.reserved"}
        ),
        "audit": Role(handles={"stock.missing": set()}),
    },
)
#: The same, where inventory compensates nothing: what a script for *checkout* differs in.
no_release = Choreography(
    "checkout",
    completion_events={"order.completed"},
    roles={**checkout.roles, "inventory": Role(handles=checkout.roles["inventory"].handles)},
)


def violations(participant: str, event_type: str, kind: str) -> float:
    labels = {"participant": participant, "event_type": event_type, "violation": kind}
    return REGISTRY.get_sample_value("sagaz_choreography_contract_violations_total", labels) or 0


async def nothing(event: Event, me: ChoreographedSaga) -> None:
    return None


def emitting(*event_types: str) -> Any:
    async def handler(event: Event, me: ChoreographedSaga) -> None:
        for event_type in event_types:
            await me.emit(event_type)

    return handler


class HandWritten(ChoreographedSaga):
    """The inventory role, written by hand."""

    @on_event("order.created", emits={"stock.reserved", "stock.missing"})
    async def reserve(self, event: Event) -> None:
        await self.emit("stock.reserved")

    @compensate("order.created")
    async def release(self, event: Event) -> None: ...


class InventoryScript(RoleScript, role="inventory"):
    @handles("order.created")
    async def reserve(self, event: Event) -> None: ...

    @compensates("order.created")
    async def release(self, event: Event) -> None: ...


Choreographer(checkout, scripts=[InventoryScript])


class Scripted(InventoryScript):
    async def reserve(self, event):
        await self.emit("stock.reserved")

    async def release(self, event): ...


def engine(choreography: Choreography | None = checkout, **settings: Any) -> ChoreographyEngine:
    return ChoreographyEngine(
        EventBus(),
        choreography=choreography,
        default_max_retries=0,
        retry_backoff_base=0,
        **settings,
    )


class TestRegistration:
    @pytest.mark.parametrize(
        "participant", [lambda: HandWritten(name="inventory"), Scripted], ids=["hand", "script"]
    )
    def test_a_participant_that_plays_its_role_registers(self, participant):
        played = participant()
        engine().register(played)
        assert played._role is checkout.roles["inventory"]

    @pytest.mark.parametrize(
        "participant", [lambda: HandWritten(name="inventory"), Scripted], ids=["hand", "script"]
    )
    def test_a_script_and_a_hand_written_participant_are_checked_the_same_way(self, participant):
        with pytest.raises(SagaDefinitionError) as info:
            engine(no_release).register(participant())
        assert str(info.value) == (
            "participant 'inventory' does not match role 'inventory': compensation for "
            "['order.created'], which the role does not declare"
        )

    def test_every_difference_is_listed(self):
        wrong = (
            ChoreographedSaga(name="payments")
            .on("order.created", nothing, nothing)
            .on("payment.refunded", nothing, emits=["x"])
        )
        with pytest.raises(SagaDefinitionError) as info:
            engine().register(wrong)
        assert str(info.value) == (
            "participant 'payments' does not match role 'payments': "
            "handler missing for ['stock.reserved']; "
            "handler for ['order.created', 'payment.refunded'], which the role does not declare; "
            "compensation for ['order.created'], which the role does not declare; "
            "pivot missing for ['stock.reserved']"
        )

    def test_a_missing_compensation_and_a_pivot_the_role_does_not_declare(self):
        wrong = ChoreographedSaga(name="inventory").on(
            "order.created", nothing, emits=["stock.reserved", "stock.missing"], pivot=True
        )
        with pytest.raises(SagaDefinitionError) as info:
            engine().register(wrong)
        assert "compensation missing for ['order.created']" in str(info.value)
        assert "pivot for ['order.created'], which the role does not declare" in str(info.value)

    def test_emits_that_contradict_the_role(self):
        wrong = ChoreographedSaga(name="payments").on(
            "stock.reserved", nothing, emits=["order.shipped"], pivot=True
        )
        with pytest.raises(
            SagaDefinitionError,
            match=r"emits=\['order.shipped'\] on 'stock.reserved', where the role declares \['order.completed'\]",
        ):
            engine().register(wrong)

    def test_emits_left_out_are_the_roles(self):
        engine().register(
            ChoreographedSaga(name="payments").on("stock.reserved", nothing, pivot=True)
        )

    def test_a_wildcard_handler_is_an_extra_handler(self):
        with pytest.raises(SagaDefinitionError, match=r"handler for \['\*'\]"):
            engine().register(ChoreographedSaga(name="orders").on("*", nothing))

    def test_a_former_name_resolves_to_its_role(self):
        stock = HandWritten(name="stock")
        e = engine()
        e.register(stock)
        assert stock._role is checkout.roles["inventory"]

    def test_a_former_name_that_differs_names_both(self):
        with pytest.raises(
            SagaDefinitionError, match="does not match role \"inventory \\(formerly 'stock'\\)\""
        ):
            engine().register(ChoreographedSaga(name="stock"))

    def test_an_unknown_participant_is_refused(self):
        with pytest.raises(SagaDefinitionError) as info:
            engine().register(ChoreographedSaga(name="shipping"))
        assert str(info.value) == (
            "participant 'shipping' plays no role in choreography 'checkout' "
            "(its roles: ['audit', 'inventory', 'orders', 'payments'])"
        )

    def test_a_refused_participant_does_not_replace_the_registered_one(self):
        e = engine()
        registered = HandWritten(saga_id="p-1", name="inventory")
        e.register(registered)
        with pytest.raises(SagaDefinitionError):
            e.register(ChoreographedSaga(saga_id="p-1", name="inventory"))
        assert e.get_saga("p-1") is registered

    def test_without_a_choreography_nothing_is_checked(self):
        e = engine(None)
        e.register(ChoreographedSaga(name="anyone").on("anything", nothing))
        assert e.choreography is None


class TestTheEngineSettings:
    def test_the_completion_events_are_the_blueprints(self):
        assert engine()._completion_events == checkout.completion_events
        assert engine(completion_events=["order.completed"]).choreography is checkout

    def test_other_completion_events_are_refused(self):
        with pytest.raises(
            SagaDefinitionError, match=r"completion_events=\['order.shipped'\] differ"
        ):
            engine(completion_events=["order.shipped"])

    def test_the_choreography_must_be_one(self):
        with pytest.raises(SagaDefinitionError, match="choreography must be a Choreography"):
            engine(checkout.to_dict())


class Transaction:
    """One engine, the participants given, and what was published."""

    def __init__(self, *participants: ChoreographedSaga, choreography: Any = checkout) -> None:
        self.engine = engine(choreography)
        self.seen: list[Event] = []
        self.engine._bus.subscribe("*", self._see)
        for participant in participants:
            self.engine.register(participant)

    async def _see(self, event: Event) -> None:
        self.seen.append(event)

    async def run(self, event: Event) -> list[str]:
        await self.engine.start()
        try:
            await self.engine._bus.publish(event)
        finally:
            await self.engine.stop()
        return [e.event_type for e in self.seen]

    def reason(self) -> str:
        (asked,) = [e for e in self.seen if e.event_type == COMPENSATE]
        return str(asked.data["reason"])


def inventory(handler: Any) -> ChoreographedSaga:
    return ChoreographedSaga(name="inventory").on("order.created", handler, nothing)


class TestEmitting:
    async def test_a_declared_type_is_emitted(self):
        published = await Transaction(inventory(emitting("stock.missing"))).run(
            Event("order.created", saga_id="t-1")
        )
        assert published == ["order.created", "stock.missing"]

    async def test_an_undeclared_type_is_refused_and_counted(self):
        before = violations("inventory", "order.shipped", "undeclared_emit")
        run = Transaction(inventory(emitting("order.shipped")))
        published = await run.run(Event("order.created", saga_id="t-1"))
        assert "order.shipped" not in published
        assert COMPENSATE in published  # a handler failure
        assert run.reason() == (
            "ContractViolationError: inventory may not emit 'order.shipped' on "
            "'order.created': its role declares ['stock.missing', 'stock.reserved']"
        )
        assert violations("inventory", "order.shipped", "undeclared_emit") == before + 1

    async def test_without_a_choreography_it_only_logs_a_warning(self, caplog):
        handler = emitting("order.shipped")
        participant = ChoreographedSaga(name="inventory").on(
            "order.created", handler, emits=["stock.reserved"]
        )
        with caplog.at_level(logging.WARNING):
            published = await Transaction(participant, choreography=None).run(
                Event("order.created", saga_id="t-1")
            )
        assert published == ["order.created", "order.shipped"]
        assert "inventory emits undeclared 'order.shipped' on 'order.created'" in caplog.text

    async def test_a_handler_may_emit_another_of_its_declared_types(self):
        published = await Transaction(inventory(emitting("stock.reserved", "stock.missing"))).run(
            Event("order.created", saga_id="t-1")
        )
        assert published[1:3] == ["stock.reserved", "stock.missing"]

    async def test_a_handler_that_emits_none_of_its_types_fails(self):
        before = violations("inventory", "order.created", "missing_emit")
        run = Transaction(inventory(nothing))
        published = await run.run(Event("order.created", saga_id="t-1"))
        assert published[1] == COMPENSATE
        assert "emitted none of ['stock.missing', 'stock.reserved']" in run.reason()
        assert violations("inventory", "order.created", "missing_emit") == before + 1

    async def test_without_a_choreography_a_handler_may_emit_nothing(self):
        participant = ChoreographedSaga(name="inventory").on(
            "order.created", nothing, emits=["stock.reserved"]
        )
        published = await Transaction(participant, choreography=None).run(
            Event("order.created", saga_id="t-1")
        )
        assert published == ["order.created"]

    async def test_a_terminal_handler_may_emit_nothing(self):
        audit = ChoreographedSaga(name="audit").on("stock.missing", nothing)
        published = await Transaction(audit).run(Event("stock.missing", saga_id="t-1"))
        assert published == ["stock.missing"]

    async def test_a_terminal_handler_may_not_emit(self):
        audit = ChoreographedSaga(name="audit").on("stock.missing", emitting("order.created"))
        run = Transaction(audit)
        await run.run(Event("stock.missing", saga_id="t-1"))
        assert "its role declares []" in run.reason()


class TestBeginning:
    async def test_an_entry_point_begins(self):
        orders = ChoreographedSaga(name="orders")
        e = engine()
        e.register(orders)
        event = await orders.begin("order.created")
        assert event.event_type == "order.created"

    async def test_another_type_is_refused(self):
        orders = ChoreographedSaga(name="orders")
        e = engine()
        e.register(orders)
        with pytest.raises(ContractViolationError) as info:
            await orders.begin("stock.reserved")
        assert info.value.violation == "undeclared_emit"
        assert str(info.value) == (
            "orders may not emit 'stock.reserved' as an entry point: its role declares "
            "['order.created']"
        )

    async def test_an_emit_outside_a_handler_is_an_entry_point(self):
        inventory_ = HandWritten(name="inventory")
        engine().register(inventory_)
        with pytest.raises(
            ContractViolationError, match="as an entry point: its role declares \\[\\]"
        ):
            await inventory_.emit("stock.reserved")


class TestScriptsKeepNoLocalPolicy:
    def test_a_script_method_with_retries_is_refused(self):
        with pytest.raises(SagaDefinitionError, match="Retrying.reserve is marked @on_event"):

            class Retrying(RoleScript, role="inventory"):
                @on_event("order.created", max_retries=5)
                async def reserve(self, event: Event) -> None: ...

    def test_a_service_cannot_mark_its_override_either(self):
        with pytest.raises(
            SagaDefinitionError, match="Undo.release is marked @on_event or @compensate"
        ):

            class Undo(InventoryScript):
                @compensate("order.created", max_retries=0)
                async def release(self, event: Event) -> None: ...

    @pytest.mark.parametrize("policy", ["deadline_policy", "max_tracked_transactions"])
    def test_a_shared_script_sets_no_local_policy(self, policy):
        with pytest.raises(SagaDefinitionError, match=f"sets local policy \\['{policy}'\\]"):
            types.new_class(
                "Shared",
                (RoleScript,),
                {"role": "audit"},
                lambda ns: ns.update({policy: EVENT_TIME if policy == "deadline_policy" else 10}),
            )

    def test_the_service_sets_it(self):
        class Local(Scripted):
            max_tracked_transactions = 10

        assert Local().max_tracked_transactions == 10


class TestScriptsAndTheirBlueprint:
    def test_a_script_no_choreographer_holds_cannot_be_instantiated(self):
        class Alone(RoleScript, role="audit"):
            @handles("stock.missing")
            async def record(self, event: Event) -> None: ...

        class Audit(Alone):
            async def record(self, event): ...

        with pytest.raises(SagaDefinitionError, match="Audit is in no Choreographer"):
            Audit()

    def test_one_script_one_blueprint(self):
        other = Choreography("other", completion_events={"order.completed"}, roles=checkout.roles)
        with pytest.raises(SagaDefinitionError, match="held by choreography 'checkout' 1.0.0"):
            Choreographer(other, scripts=[InventoryScript])

    def test_the_same_blueprint_again_is_fine(self):
        Choreographer(Choreography.from_dict(checkout.to_dict()), scripts=[InventoryScript])
