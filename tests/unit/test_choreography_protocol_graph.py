"""The graph checks of a choreography's protocol: reachability and completion (#756)."""

from __future__ import annotations

import pytest

from sagaz.choreography import (
    GRAPH_RULES,
    Choreography,
    ChoreographyGraphError,
    GraphFinding,
    Role,
)
from sagaz.core.exceptions import SagaDefinitionError


def checkout(**roles: Role) -> Choreography:
    """The checkout of the reference page, sound; *roles* add or replace roles."""
    base = {
        "orders": Role(emits={"order.created"}, handles={"payment.done": {"order.completed"}}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
        ),
        "payments": Role(handles={"stock.reserved": {"payment.done"}}, pivots={"stock.reserved"}),
    }
    base.update(roles)
    return Choreography("checkout", completion_events={"order.completed"}, roles=base)


def rules(findings: tuple[GraphFinding, ...]) -> list[str]:
    return [finding.rule for finding in findings]


def only(findings: tuple[GraphFinding, ...], rule: str) -> list[GraphFinding]:
    return [finding for finding in findings if finding.rule == rule]


class TestSound:
    def test_the_reference_checkout_has_no_finding(self):
        c = checkout()
        assert c.check_graph() == ()
        c.validate()

    def test_fan_out_to_a_terminal_side_branch_is_sound(self):
        c = checkout(notifications=Role(handles={"order.created": set()}))
        assert c.check_graph() == ()

    def test_a_choice_of_emitted_types_is_sound_when_each_is_handled(self):
        c = checkout(
            payments=Role(handles={"stock.reserved": {"payment.done", "payment.declined"}}),
            support=Role(handles={"payment.declined": set()}),
        )
        assert c.check_graph() == ()

    def test_an_entry_point_that_is_a_completion_event(self):
        c = Choreography("ping", completion_events={"pinged"}, roles={"a": Role(emits={"pinged"})})
        assert c.check_graph() == ()

    def test_a_completion_event_may_be_handled_by_a_terminal_handler(self):
        c = checkout(mailer=Role(handles={"order.completed": set()}))
        assert c.check_graph() == ()

    def test_the_check_does_not_change_the_definition(self):
        c = checkout()
        digest = c.digest
        c.check_graph(external_events={"x"})
        assert c.digest == digest


class TestExternalProducers:
    def blueprint(self) -> Choreography:
        return checkout(
            payments=Role(handles={"stock.reserved": {"payment.requested"}}),
            orders=Role(
                emits={"order.created"},
                handles={"payment.confirmed": {"order.completed"}},
            ),
            gateway=Role(handles={"payment.requested": set()}),
        )

    def test_a_handled_event_nobody_emits_is_unproduced(self):
        findings = self.blueprint().check_graph()
        assert rules(findings) == ["unproduced", "completion_unreachable", "cannot_complete"]
        unproduced = findings[0]
        assert unproduced.events == ("payment.confirmed",)
        assert unproduced.roles == ("orders",)
        assert "external_events" in unproduced.message

    def test_declared_external_it_is_produced_and_reachable(self):
        assert self.blueprint().check_graph(external_events={"payment.confirmed"}) == ()

    def test_an_external_producer_leading_to_completion_may_continue_any_transaction(self):
        # The gateway's handler is terminal; the external confirmation continues the
        # transaction, so the begin of 'orders' is not reported as unable to complete.
        findings = self.blueprint().check_graph(external_events={"payment.confirmed"})
        assert not only(findings, "cannot_complete")

    def test_an_external_event_nobody_handles_is_unhandled(self):
        findings = checkout().check_graph(external_events={"refund.requested"})
        assert rules(findings) == ["unhandled"]
        assert findings[0].events == ("refund.requested",)
        assert findings[0].roles == ()
        assert "external producer" in findings[0].message

    def test_an_external_completion_event_needs_no_handler(self):
        c = Choreography(
            "c",
            completion_events={"done"},
            roles={"a": Role(emits={"start"}), "b": Role(handles={"start": set(), "done": set()})},
        )
        assert rules(c.check_graph()) == ["unproduced", "completion_unreachable", "cannot_complete"]
        # Produced outside, it is reachable, and the external producer may end any
        # transaction, the one 'a' begins included.
        assert c.check_graph(external_events={"done"}) == ()

    @pytest.mark.parametrize("bad", ["", "*", "choreography.compensate", ["a", "a"], "abc"])
    def test_external_events_are_checked_as_event_types(self, bad):
        with pytest.raises(SagaDefinitionError, match="external_events"):
            checkout().check_graph(external_events=bad)


class TestReachability:
    def test_no_entry_point(self):
        c = Choreography(
            "c",
            completion_events={"b"},
            roles={"x": Role(handles={"a": {"b"}}), "y": Role(handles={"b": {"a"}})},
        )
        findings = c.check_graph()
        assert rules(findings) == ["no_entry_point", "cycle", "emits_after_completion"]
        # Without an entry point nothing is reachable: no unreachable finding per event.
        assert not only(findings, "unreachable")

    def test_no_entry_point_but_an_external_one(self):
        c = Choreography("c", completion_events={"b"}, roles={"x": Role(handles={"a": {"b"}})})
        assert rules(c.check_graph()) == ["no_entry_point", "unproduced"]
        assert c.check_graph(external_events={"a"}) == ()

    def test_a_handled_event_produced_only_off_the_paths_is_unreachable(self):
        c = checkout(
            island=Role(handles={"x": {"y"}, "y": {"x"}}),
        )
        findings = c.check_graph()
        assert rules(findings) == ["unreachable", "unreachable", "cycle"]
        assert [f.events for f in only(findings, "unreachable")] == [("x",), ("y",)]
        assert only(findings, "unreachable")[0].roles == ("island",)
        assert "no path from an entry point" in findings[0].message

    def test_an_emitted_event_nobody_handles(self):
        c = checkout(payments=Role(handles={"stock.reserved": {"payment.done", "audit.logged"}}))
        findings = c.check_graph()
        assert rules(findings) == ["unhandled"]
        assert findings[0].events == ("audit.logged",)
        assert findings[0].roles == ("payments",)
        assert "'payments'" in findings[0].message

    def test_a_completion_event_off_every_path(self):
        c = Choreography(
            "c",
            completion_events={"done", "cancelled"},
            roles={
                "a": Role(emits={"start"}, handles={"retry": {"cancelled"}}),
                "b": Role(handles={"start": {"done"}}),
            },
        )
        findings = c.check_graph()
        assert rules(findings) == ["unproduced", "completion_unreachable"]
        assert findings[1].events == ("cancelled",)
        assert findings[1].roles == ("a",)


class TestCompletion:
    def test_an_entry_point_that_reaches_no_completion(self):
        c = checkout(
            reports=Role(emits={"report.requested"}),
            analytics=Role(handles={"report.requested": set()}),
        )
        findings = c.check_graph()
        assert rules(findings) == ["cannot_complete"]
        assert findings[0].events == ("report.requested",)
        assert findings[0].roles == ("reports",)
        assert "'order.completed'" in findings[0].message

    def test_a_dead_end_in_the_only_path(self):
        c = checkout(payments=Role(handles={"stock.reserved": set()}))
        findings = c.check_graph()
        assert rules(findings) == ["unproduced", "completion_unreachable", "cannot_complete"]
        assert findings[0].events == ("payment.done",)
        assert findings[2].events == ("order.created",)

    def test_a_cycle_is_reported_once_with_its_events_and_roles(self):
        c = checkout(
            payments=Role(handles={"stock.reserved": {"payment.done", "stock.recheck"}}),
            inventory=Role(
                handles={"order.created": {"stock.reserved"}, "stock.recheck": {"stock.reserved"}},
                compensates={"order.created"},
            ),
        )
        findings = c.check_graph()
        assert rules(findings) == ["cycle"]
        assert findings[0].events == ("stock.recheck", "stock.reserved")
        assert findings[0].roles == ("inventory", "payments")

    def test_a_handler_that_emits_the_event_it_handles(self):
        c = checkout(poller=Role(handles={"order.created": {"order.created"}}))
        findings = c.check_graph()
        assert rules(findings) == ["cycle"]
        assert findings[0].events == ("order.created",)
        assert findings[0].roles == ("poller",)

    def test_a_handler_of_a_completion_event_that_emits(self):
        c = checkout(mailer=Role(handles={"order.completed": {"mail.sent"}}))
        findings = c.check_graph()
        assert rules(findings) == ["unhandled", "emits_after_completion"]
        late = findings[1]
        assert late.events == ("mail.sent", "order.completed")
        assert late.roles == ("mailer",)


class TestCompensations:
    def test_a_compensated_pivot_never_compensates(self):
        c = checkout(
            payments=Role(
                handles={"stock.reserved": {"payment.done"}},
                pivots={"stock.reserved"},
                compensates={"stock.reserved"},
            )
        )
        findings = c.check_graph()
        assert rules(findings) == ["compensated_pivot"]
        assert findings[0].events == ("stock.reserved",)
        assert findings[0].roles == ("payments",)


class TestAllAtOnce:
    def broken(self) -> Choreography:
        return Choreography(
            "broken",
            completion_events={"done"},
            roles={
                "a": Role(
                    emits={"start"},
                    handles={"l1": {"l2"}, "l2": {"l1"}, "done": {"more"}, "p": {"x"}},
                    pivots={"p"},
                    compensates={"p"},
                ),
                "b": Role(handles={"start": {"x"}}),
            },
        )

    def test_every_rule_is_reported_in_order(self):
        findings = self.broken().check_graph()
        assert rules(findings) == [
            "unproduced",
            "unproduced",
            "unreachable",
            "unreachable",
            "unhandled",
            "unhandled",
            "completion_unreachable",
            "cannot_complete",
            "cycle",
            "emits_after_completion",
            "compensated_pivot",
        ]
        order = [GRAPH_RULES.index(rule) for rule in rules(findings)]
        assert order == sorted(order)

    def test_validate_raises_with_every_finding(self):
        c = self.broken()
        with pytest.raises(ChoreographyGraphError) as info:
            c.validate()
        assert info.value.findings == c.check_graph()
        message = str(info.value)
        assert "'broken' has 11 graph defect(s)" in message
        for finding in info.value.findings:
            assert str(finding) in message

    def test_the_error_is_a_definition_error(self):
        with pytest.raises(SagaDefinitionError):
            self.broken().validate()

    def test_validate_takes_external_events(self):
        c = Choreography("c", completion_events={"b"}, roles={"x": Role(handles={"a": {"b"}})})
        with pytest.raises(ChoreographyGraphError):
            c.validate()
        c.validate(external_events=["a"])

    def test_findings_are_deterministic(self):
        assert self.broken().check_graph() == self.broken().check_graph()

    def test_a_finding_reads_as_its_rule_and_message(self):
        finding = GraphFinding("cycle", ("a",), ("r",), "loops")
        assert str(finding) == "[cycle] loops"

    def test_a_round_tripped_definition_has_the_same_findings(self):
        c = self.broken()
        assert Choreography.from_dict(c.to_dict()).check_graph() == c.check_graph()
