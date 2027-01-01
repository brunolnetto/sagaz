"""``sagaz.kernel._levels``: forward and compensation levels in declaration order (#1116)."""

from __future__ import annotations

import pytest

from sagaz.kernel import CycleError, compensation_levels, find_cycle, levels, reverse_dependencies


class TestLevels:
    def test_no_steps_no_levels(self):
        assert levels([], {}) == []

    def test_independent_steps_share_one_level_in_declaration_order(self):
        assert levels(["c", "a", "b"], {}) == [["c", "a", "b"]]

    def test_a_dependency_comes_one_level_earlier(self):
        deps = {"b": ["a"], "c": ["a"], "d": ["b", "c"]}
        assert levels(["a", "b", "c", "d"], deps) == [["a"], ["b", "c"], ["d"]]

    def test_each_level_keeps_the_declaration_order_not_the_dependency_order(self):
        deps = {"z": ["root"], "m": ["root"], "a": ["root"]}
        assert levels(["root", "z", "m", "a"], deps) == [["root"], ["z", "m", "a"]]

    def test_dependencies_as_sets_give_the_same_levels(self):
        deps = {"y": {"x"}, "w": {"x"}}
        assert levels(["x", "y", "w"], deps) == [["x"], ["y", "w"]]

    def test_a_cycle_raises_with_the_steps_left(self):
        with pytest.raises(CycleError) as raised:
            levels(["a", "b", "c"], {"b": ["c"], "c": ["b"]})
        assert raised.value.remaining == ["b", "c"]
        assert isinstance(raised.value, ValueError)

    def test_the_input_order_is_not_mutated(self):
        order = ["a", "b"]
        levels(order, {"b": ["a"]})
        assert order == ["a", "b"]


class TestCompensationLevels:
    def test_reverse_of_the_forward_order(self):
        deps = {"b": ["a"], "c": ["b"]}
        assert compensation_levels(["a", "b", "c"], deps, {"a", "b", "c"}) == [
            ["c"],
            ["b"],
            ["a"],
        ]

    def test_steps_not_executed_are_left_out(self):
        deps = {"b": ["a"], "c": ["a"]}
        assert compensation_levels(["a", "b", "c"], deps, ["a", "c"]) == [["c"], ["a"]]

    def test_nothing_executed_nothing_to_compensate(self):
        assert compensation_levels(["a"], {}, []) == []

    def test_a_level_follows_declaration_order_not_execution_order(self):
        # Finished in the order c, b, a: compensations still run a, b, c within the level.
        assert compensation_levels(["a", "b", "c"], {}, ["c", "b", "a"]) == [["a", "b", "c"]]

    def test_executed_steps_unknown_to_the_order_are_ignored(self):
        assert compensation_levels(["a"], {}, ["a", "ghost"]) == [["a"]]


class TestReverseDependencies:
    def test_dependents_of_each_step(self):
        deps = {"b": ["a"], "c": ["a", "b"]}
        assert reverse_dependencies(["a", "b", "c"], deps) == {
            "a": {"b", "c"},
            "b": {"c"},
            "c": set(),
        }

    def test_only_among_the_given_steps(self):
        assert reverse_dependencies(["a"], {"b": ["a"]}) == {"a": set()}


class TestFindCycle:
    def test_a_closed_path(self):
        deps = {"a": {"b"}, "b": {"c"}, "c": {"a"}}
        assert find_cycle(deps, ["a", "b", "c"]) == ["a", "b", "c", "a"]

    def test_follows_declaration_order(self):
        deps = {"a": {"c", "b"}, "b": {"a"}, "c": {"a"}}
        assert find_cycle(deps, ["a", "b", "c"]) == ["a", "b", "a"]

    def test_no_cycle_falls_back_to_the_first_three_nodes(self):
        assert find_cycle({"b": {"a"}, "c": {"a"}}, ["a", "b", "c", "d"]) == ["a", "b", "c"]

    def test_dependencies_outside_the_nodes_are_skipped(self):
        assert find_cycle({"b": {"external"}}, ["b"]) == ["b"]
