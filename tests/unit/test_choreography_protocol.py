"""The protocol of a choreography: frozen, checked, serializable, identified (#755)."""

from __future__ import annotations

import dataclasses
import json
import subprocess
import sys

import pytest

from sagaz.choreography import COMPENSATE, Choreography, Role
from sagaz.choreography.protocol import KIND, SCHEMA_VERSION
from sagaz.core.exceptions import SagaDefinitionError


def checkout(**overrides: object) -> Choreography:
    fields: dict = {
        "version": "1.2.0",
        "completion_events": {"order.completed"},
        "roles": {
            "orders": Role(emits={"order.created"}, handles={"payment.done": {"order.completed"}}),
            "inventory": Role(
                handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
            ),
            "payments": Role(
                handles={"stock.reserved": {"payment.done"}},
                pivots={"stock.reserved"},
                formerly=["billing"],
            ),
        },
    }
    fields.update(overrides)
    return Choreography("checkout", **fields)


#: The digest of ``checkout()``, pinned: it must not change across processes, Python
#: versions or releases, since manifests (#752) and signatures (#724) compare it.
CHECKOUT_DIGEST = "sha256:7dd8bbb116dac43583f16b10e6f6569cd6e0f8c81c37ddbbcfef344537bbfe5d"


class TestImmutable:
    def test_fields_cannot_be_assigned(self):
        c = checkout()
        with pytest.raises(dataclasses.FrozenInstanceError):
            c.name = "other"
        with pytest.raises(dataclasses.FrozenInstanceError):
            c.roles["orders"].emits = frozenset()

    def test_collections_cannot_be_mutated(self):
        c = checkout()
        with pytest.raises(TypeError):
            c.roles["x"] = Role(emits={"a"})
        with pytest.raises(TypeError):
            c.roles["inventory"].handles["x"] = frozenset()
        with pytest.raises(AttributeError):
            c.completion_events.add("x")

    def test_inputs_are_copied(self):
        handles = {"order.created": {"stock.reserved"}}
        role = Role(handles=handles)
        handles["order.created"].add("other")
        handles["new"] = set()
        assert role.handles == {"order.created": frozenset({"stock.reserved"})}

    def test_equal_definitions_are_equal_and_hash_alike(self):
        assert checkout() == checkout()
        assert hash(checkout()) == hash(checkout())
        assert len({checkout(), checkout()}) == 1
        assert hash(Role(emits={"a"})) == hash(Role(emits=["a"]))


class TestIdentity:
    def test_round_trip(self):
        c = checkout()
        assert Choreography.from_dict(c.to_dict()) == c
        assert Choreography.from_dict(json.loads(json.dumps(c.to_dict()))) == c

    def test_digest_is_pinned(self):
        assert checkout().digest == CHECKOUT_DIGEST

    def test_digest_is_the_same_in_another_process(self):
        code = "from tests.unit.test_choreography_protocol import checkout;print(checkout().digest)"
        out = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=120
        ).stdout
        assert out.strip().splitlines()[-1] == CHECKOUT_DIGEST

    def test_digest_ignores_input_order(self):
        roles = checkout().roles
        reordered = checkout(roles=dict(reversed(list(roles.items()))))
        assert reordered.digest == CHECKOUT_DIGEST

    @pytest.mark.parametrize(
        "change",
        [
            {"version": "1.2.1"},
            {"description": "the shop"},
            {"completion_events": {"order.completed", "payment.done"}},
            {"roles": {"orders": Role(emits={"order.created", "order.completed"})}},
        ],
    )
    def test_digest_differs_when_a_field_differs(self, change):
        assert checkout(**change).digest != CHECKOUT_DIGEST
        assert checkout(**change) != checkout()

    @pytest.mark.parametrize(
        "role_change",
        [
            {"handles": {"order.created": set()}},
            {"handles": {"order.created": {"stock.reserved"}, "x": set()}},
            {"handles": {"order.created": {"stock.reserved"}}, "emits": {"y"}},
            {"handles": {"order.created": {"stock.reserved"}}},
            {
                "handles": {"order.created": {"stock.reserved"}},
                "compensates": {"order.created"},
                "pivots": {"order.created"},
            },
            {
                "handles": {"order.created": {"stock.reserved"}},
                "compensates": {"order.created"},
                "formerly": ["stock"],
            },
            {
                "handles": {"order.created": {"stock.reserved"}},
                "compensates": {"order.created"},
                "description": "reserves stock",
            },
        ],
    )
    def test_digest_differs_when_a_role_field_differs(self, role_change):
        roles = dict(checkout().roles)
        roles["inventory"] = Role(**role_change)
        assert checkout(roles=roles).digest != CHECKOUT_DIGEST

    def test_to_dict_is_canonical(self):
        data = checkout().to_dict()
        assert data["schema"] == SCHEMA_VERSION
        assert data["kind"] == KIND
        assert list(data["roles"]) == ["inventory", "orders", "payments"]
        assert data["roles"]["payments"] == {
            "handles": {"stock.reserved": ["payment.done"]},
            "emits": [],
            "compensates": [],
            "pivots": ["stock.reserved"],
            "formerly": ["billing"],
            "description": "",
        }
        assert checkout().canonical_bytes().startswith(b'{"completion_events":["order.completed"]')


class TestReading:
    def test_derived_views(self):
        c = checkout()
        assert c.major == 1
        assert c.event_types == {
            "order.created",
            "stock.reserved",
            "payment.done",
            "order.completed",
        }
        assert c.handlers_of("order.created") == {"inventory"}
        assert c.emitters_of("order.created") == {"orders"}
        assert c.emitters_of("payment.done") == {"payments"}
        assert c.handlers_of("nothing") == frozenset()

    def test_a_participant_resolves_to_its_role_by_a_former_name(self):
        c = checkout()
        assert c.role_name("payments") == "payments"
        assert c.role_name("billing") == "payments"
        assert c.role_name("stranger") is None

    def test_a_terminal_handler_declares_an_empty_set(self):
        role = Role(handles={"order.completed": set()})
        assert role.handles["order.completed"] == frozenset()
        assert role.emitted == frozenset()


class TestRoleChecks:
    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({}, "at least one event type"),
            ({"handles": {"a": set()}, "compensates": {"b"}}, "compensates names ['b']"),
            ({"handles": {"a": set()}, "pivots": {"b"}}, "pivots names ['b']"),
            ({"handles": {"*": set()}}, "wildcard"),
            ({"handles": {"": set()}}, "each key of handles"),
            ({"handles": {"a": "b"}}, "handles['a'] must be a list"),
            ({"handles": {"a": {""}}}, "each of handles['a']"),
            ({"handles": [("a", set())]}, "handles must be a mapping"),
            ({"emits": "order.created"}, "emits must be a list of strings"),
            ({"emits": [COMPENSATE]}, "control event"),
            ({"emits": ["a", "a"]}, "emits lists ['a'] more than once"),
            ({"emits": {"a"}, "formerly": ["x", "x"]}, "formerly lists ['x'] more than once"),
            ({"emits": {"a"}, "formerly": ["__sagaz_x"]}, "reserved"),
            ({"emits": {"a"}, "description": 3}, "description must be a string"),
        ],
    )
    def test_malformed_roles_are_refused(self, kwargs, message):
        with pytest.raises(
            SagaDefinitionError, match=message.replace("[", r"\[").replace("*", r"\*")
        ):
            Role(**kwargs)


class TestChoreographyChecks:
    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"version": "1.2"}, "version must be a semantic version"),
            ({"version": "v1.2.0"}, "version must be a semantic version"),
            ({"completion_events": set()}, "completion_events must name at least one"),
            ({"completion_events": {"order.shipped"}}, "no role handles or emits"),
            ({"completion_events": "order.completed"}, "completion_events must be a list"),
            ({"roles": {}}, "at least one participant"),
            ({"roles": [Role(emits={"a"})]}, "roles must be a mapping"),
            ({"roles": {"orders": {"emits": ["a"]}}}, "roles\\['orders'\\] must be a Role"),
            ({"roles": {"": Role(emits={"a"})}}, "each name of roles"),
            ({"roles": {"__sagaz_x": Role(emits={"a"})}}, "reserved"),
        ],
    )
    def test_malformed_definitions_are_refused(self, overrides, message):
        with pytest.raises(SagaDefinitionError, match=message):
            checkout(**overrides)

    def test_the_name_is_checked(self):
        with pytest.raises(SagaDefinitionError, match="name must be a non-empty string"):
            Choreography("", roles={"a": Role(emits={"x"})}, completion_events={"x"})

    def test_prerelease_versions_are_semantic(self):
        assert checkout(version="2.0.0-rc.1+build.5").major == 2

    def test_a_former_name_cannot_be_another_roles_name(self):
        roles = dict(checkout().roles)
        roles["inventory"] = Role(handles={"order.created": set()}, formerly=["orders"])
        with pytest.raises(SagaDefinitionError, match="the name of another role"):
            checkout(roles=roles)

    def test_two_roles_cannot_share_a_former_name(self):
        roles = dict(checkout().roles)
        roles["inventory"] = Role(handles={"order.created": set()}, formerly=["billing"])
        with pytest.raises(SagaDefinitionError, match="former name of both"):
            checkout(roles=roles)


class TestFromDict:
    def _data(self) -> dict:
        return json.loads(json.dumps(checkout().to_dict()))

    @pytest.mark.parametrize(
        ("edit", "message"),
        [
            (lambda d: d.pop("roles"), "missing \\['roles'\\]"),
            (lambda d: d.update(extra=1), "unknown keys \\['extra'\\]"),
            (lambda d: d.update(kind="other"), "kind must be"),
            (lambda d: d.update(schema=2), "schema 2 is not supported"),
            (lambda d: d.update(schema=True), "schema True is not supported"),
            (lambda d: d["roles"]["orders"].update(handler={}), "roles\\['orders'\\]: role has"),
            (lambda d: d["roles"].update(x=[]), "roles\\['x'\\] must be a mapping"),
            (
                lambda d: d["roles"]["inventory"].update(compensates=["nope"]),
                "roles\\['inventory'\\]: compensates names",
            ),
        ],
    )
    def test_invalid_data_is_refused(self, edit, message):
        data = self._data()
        edit(data)
        with pytest.raises(SagaDefinitionError, match=message):
            Choreography.from_dict(data)

    def test_not_a_mapping(self):
        with pytest.raises(SagaDefinitionError, match="choreography must be a mapping"):
            Choreography.from_dict([])

    def test_description_is_optional(self):
        data = self._data()
        del data["description"]
        del data["roles"]["orders"]["description"]
        assert Choreography.from_dict(data) == checkout()
