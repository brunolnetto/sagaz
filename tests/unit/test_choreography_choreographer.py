"""The Choreographer and its role scripts: the contract, not the execution (#755)."""

from __future__ import annotations

import dataclasses

import pytest

from sagaz.choreography import (
    Choreographer,
    Choreography,
    Event,
    Role,
    RoleScript,
    compensates,
    handles,
)
from sagaz.core.exceptions import SagaDefinitionError

checkout = Choreography(
    "checkout",
    completion_events={"order.completed"},
    roles={
        "orders": Role(emits={"order.created"}, handles={"payment.done": {"order.completed"}}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}},
            compensates={"order.created"},
            formerly=["stock"],
        ),
        "payments": Role(handles={"stock.reserved": {"payment.done"}}),
    },
)


class InventoryScript(RoleScript, role="inventory"):
    @handles("order.created")
    async def reserve(self, event: Event) -> dict: ...

    @compensates("order.created")
    async def release(self, event: Event) -> None: ...


class OrdersScript(RoleScript, role="orders"):
    @handles("payment.done")
    async def complete(self, event: Event) -> dict: ...


class TestTheContract:
    def test_a_matching_script_is_accepted(self):
        choreographer = Choreographer(checkout, scripts=[InventoryScript, OrdersScript])
        assert choreographer.choreography is checkout
        assert dict(choreographer.scripts) == {
            "inventory": InventoryScript,
            "orders": OrdersScript,
        }
        assert choreographer.script("inventory") is InventoryScript
        assert choreographer.script("stock") is InventoryScript  # a former name

    def test_a_role_may_have_no_script(self):
        choreographer = Choreographer(checkout)
        assert dict(choreographer.scripts) == {}
        with pytest.raises(KeyError, match="no script for role 'payments'"):
            choreographer.script("payments")

    def test_the_choreographer_is_immutable(self):
        choreographer = Choreographer(checkout, scripts=[InventoryScript])
        with pytest.raises(dataclasses.FrozenInstanceError):
            choreographer.choreography = checkout
        with pytest.raises(TypeError):
            choreographer.scripts["orders"] = OrdersScript

    def test_the_script_records_its_marks(self):
        assert InventoryScript.role == "inventory"
        assert dict(InventoryScript.handled) == {"order.created": "reserve"}
        assert dict(InventoryScript.compensated) == {"order.created": "release"}

    def test_a_service_implements_the_skeleton_without_decorators(self):
        class Inventory(InventoryScript):
            async def reserve(self, event):
                return event.data

            async def release(self, event):
                return None

        assert Inventory.role == "inventory"
        assert dict(Inventory.handled) == {"order.created": "reserve"}
        Choreographer(checkout, scripts=[InventoryScript])  # what its role emits (#757)
        Inventory()

    def test_a_service_that_forgets_a_method_cannot_be_instantiated(self):
        class Inventory(InventoryScript):
            async def reserve(self, event):
                return event.data

        with pytest.raises(TypeError, match="release"):
            Inventory()

    def test_the_skeleton_itself_is_abstract(self):
        with pytest.raises(TypeError):
            InventoryScript()


class TestRefused:
    def test_a_script_handling_other_types_than_its_role(self):
        class Wrong(RoleScript, role="inventory"):
            @handles("order.cancelled")
            async def reserve(self, event: Event) -> None: ...

        with pytest.raises(SagaDefinitionError) as info:
            Choreographer(checkout, scripts=[Wrong])
        message = str(info.value)
        assert "Wrong does not match role 'inventory'" in message
        assert "@handles missing for ['order.created']" in message
        assert "@handles for ['order.cancelled'], which the role does not declare" in message
        assert "@compensates missing for ['order.created']" in message

    def test_a_script_with_an_extra_compensation(self):
        class Wrong(RoleScript, role="orders"):
            @handles("payment.done")
            async def complete(self, event: Event) -> None: ...

            @compensates("payment.done")
            async def undo(self, event: Event) -> None: ...

        with pytest.raises(SagaDefinitionError, match="@compensates for \\['payment.done'\\]"):
            Choreographer(checkout, scripts=[Wrong])

    def test_two_scripts_for_one_role(self):
        class Again(InventoryScript):
            pass

        with pytest.raises(SagaDefinitionError, match="role 'inventory' has two scripts"):
            Choreographer(checkout, scripts=[InventoryScript, Again])

    def test_a_script_for_an_undeclared_role(self):
        class Shipping(RoleScript, role="shipping"):
            @handles("payment.done")
            async def ship(self, event: Event) -> None: ...

        with pytest.raises(SagaDefinitionError, match="'checkout' does not declare"):
            Choreographer(checkout, scripts=[Shipping])

    def test_a_script_bound_to_a_former_name(self):
        class Old(RoleScript, role="stock"):
            pass

        with pytest.raises(SagaDefinitionError, match="it was renamed 'inventory'"):
            Choreographer(checkout, scripts=[Old])

    def test_an_unbound_script(self):
        class Unbound(RoleScript):
            pass

        with pytest.raises(SagaDefinitionError, match="Unbound binds no role"):
            Choreographer(checkout, scripts=[Unbound])

    @pytest.mark.parametrize("script", [object, 42, "inventory"])
    def test_not_a_script(self, script):
        with pytest.raises(SagaDefinitionError, match="must be RoleScript subclasses"):
            Choreographer(checkout, scripts=[script])

    def test_not_a_choreography(self):
        with pytest.raises(SagaDefinitionError, match="choreography must be a Choreography"):
            Choreographer(checkout.to_dict())

    def test_rebinding_a_role_in_a_subclass(self):
        with pytest.raises(SagaDefinitionError, match="plays 'inventory' already"):

            class Other(InventoryScript, role="orders"):
                pass

    def test_two_methods_for_one_event_type(self):
        with pytest.raises(SagaDefinitionError, match="two @handles\\('a'\\) methods"):

            class Twice(RoleScript, role="x"):
                @handles("a")
                async def one(self, event: Event) -> None: ...

                @handles("a")
                async def two(self, event: Event) -> None: ...

    @pytest.mark.parametrize("event_type", ["", "*", "choreography.compensate", None])
    def test_an_invalid_event_type(self, event_type):
        with pytest.raises(SagaDefinitionError, match="@handles: event_type"):
            handles(event_type)

    def test_a_method_without_the_event_parameter(self):
        with pytest.raises(SagaDefinitionError, match="not a method \\(self, event: Event\\)"):

            class NoEvent(RoleScript, role="x"):
                @handles("a")
                async def one(self) -> None: ...

    def test_an_invalid_role_name(self):
        with pytest.raises(SagaDefinitionError, match="role must be a non-empty string"):

            class Empty(RoleScript, role=""):
                pass
