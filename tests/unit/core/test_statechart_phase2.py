"""StateChart phase 2: one chart region per step (ADR-040, #190)."""

from __future__ import annotations

import asyncio

import pytest
from statemachine.exceptions import TransitionNotAllowed

from sagaz.core.execution.step_statechart import (
    build_step_statechart,
    configuration_values,
    lifecycle_state,
    step_state_value,
    step_states,
    validate_configuration,
)
from sagaz.core.replay import ReplayConfig, SnapshotStrategy
from sagaz.core.storage.backends.memory_snapshot import InMemorySnapshotStorage
from sagaz.core.types import ParallelFailureStrategy, SagaStatus


class Host:
    """What the chart's guards and callbacks read."""

    def __init__(self, steps=1, completed=0):
        self.steps = [object()] * steps
        self.completed_steps = [object()] * completed


class TestChart:
    def test_values_are_injective_for_any_step_name(self):
        names = ["a/b", "a%2Fb", "a.b", "pagamento ✓", "x/y/z"]
        values = {step_state_value(n) for n in names}
        assert len(values) == len(names)
        assert step_state_value("a/b", "executing") == "step/a%2Fb/executing"

    def test_classes_are_cached_and_names_must_be_unique(self):
        assert build_step_statechart(("a", "b")) is build_step_statechart(("a", "b"))
        with pytest.raises(ValueError, match="unique"):
            build_step_statechart(("a", "a"))

    async def test_the_phase_1_contract_holds_with_nested_states(self):
        chart = build_step_statechart(("a", "b"))(Host(steps=2))
        await chart.activate_initial_state()
        await chart.start()
        with pytest.raises(TransitionNotAllowed):  # an event its region cannot take
            await chart.send("s0__succeed")
        with pytest.raises(TransitionNotAllowed):  # a guard refuses: nothing completed
            await chart.fail()
        assert lifecycle_state(configuration_values(chart)) == "executing"

    async def test_regions_move_independently(self):
        chart = build_step_statechart(("a", "b"))(Host(steps=2, completed=1))
        await chart.activate_initial_state()
        await chart.start()
        await asyncio.gather(chart.send("s0__start"), chart.send("s1__start"))
        await chart.send("s0__succeed")
        await chart.send("s1__fail")
        await chart.fail()
        values = configuration_values(chart)
        assert lifecycle_state(values) == "compensating"
        assert step_states(("a", "b"), values) == {"a": "completed", "b": "failed"}
        validate_configuration(("a", "b"), values)

    @pytest.mark.parametrize(
        "broken",
        [
            ["active", "lifecycle", "steps", "step/a", "step/a/pending"],  # no lifecycle state
            [
                "active",
                "lifecycle",
                "executing",
                "compensating",
                "steps",
                "step/a",
                "step/a/pending",
            ],
            ["active", "lifecycle", "executing", "steps", "step/a"],  # step without a state
            [
                "active",
                "lifecycle",
                "executing",
                "steps",
                "step/a",
                "step/a/pending",
                "step/a/completed",
            ],
            ["active", "lifecycle", "executing", "steps", "step/a", "step/a/pending", "rogue"],
        ],
    )
    def test_foreign_configurations_are_refused(self, broken):
        with pytest.raises(ValueError):
            validate_configuration(("a",), broken)

    def test_flat_configurations_are_accepted(self):
        for flat in (["pending"], ["completed"], ["rolled_back"], ["failed"]):
            validate_configuration(("a",), flat)


# -- sagas --------------------------------------------------------------------------


def recorder():
    calls: list[str] = []
    configurations: dict[str, list[str]] = {}
    return calls, configurations
