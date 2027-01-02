"""The step chart's transition table in the kernel, and the configuration ``step()`` writes (#1121).

``step_chart_reference.json`` is the chart the 3.x engine built before the table moved into
the kernel: every state (value, id, name, initial, final, parent, parallel, compound) and
every transition (events, source, target, guards), for a few saga shapes. The chart built
from the kernel's table must be that chart. It was re-recorded once on purpose, when
``compensate_pivot`` gave pivots compensation states (#1138).

The configuration the kernel writes is checked against the python-statemachine chart over
every input sequence of the orchestration corpus, run with ``SagaPlan.step_chart`` on:
each written configuration is one the chart reaches from the previous one by its own
transitions.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from urllib.parse import quote

import pytest
from statemachine.model import Model
from statemachine.orderedset import OrderedSet

from sagaz import kernel as k
from sagaz.core.execution.step_statechart import build_step_statechart, configuration_values
from sagaz.kernel._chart_config import plan_regions, region_state, step_events
from sagaz.kernel._step_chart import FINAL_STATES, Region, document_order, region
from tests.conformance import harness

REFERENCE = json.loads((Path(__file__).parent / "step_chart_reference.json").read_text("utf-8"))
CORPUS = sorted((Path(__file__).parents[2] / "conformance" / "orchestration").glob("*.json"))


def _dump(chart: type) -> dict[str, object]:
    states, transitions = [], []
    for value, state in chart.states_map.items():
        parent = None if state.parent is None else str(state.parent.value)
        states.append([str(value), state.id, state.name, bool(state.initial), bool(state.final),
                       parent, bool(state.parallel), bool(state.is_compound)])  # fmt: skip
        for t in state.transitions:
            events = [t.events] if isinstance(t.events, str) else list(t.events)
            conds = [str(c) for c in t.cond] if t.cond else []
            transitions.append([events, str(t.source.value), str(t.target.value), conds])
    return {"name": chart.__name__, "states": states, "transitions": transitions}


@pytest.mark.parametrize("case", REFERENCE, ids=lambda c: "-".join(c["steps"]) or "empty")
def test_the_chart_built_from_the_kernel_table_is_the_reference_chart(case):
    chart = build_step_statechart.__wrapped__(
        tuple(case["steps"]), frozenset(case["pivots"]), frozenset(case["started"])
    )
    found = _dump(chart)
    assert found["name"] == case["name"]
    assert found["states"] == case["states"]
    assert found["transitions"] == case["transitions"]


def test_the_document_order_is_the_charts():
    regions = (region("a"), region("b c", pivot=True), region("d", started=True))
    chart = build_step_statechart(("a", "b c", "d"), frozenset({"b c"}), frozenset({"d"}))
    assert list(document_order(regions)) == [str(v) for v in chart.states_map]


@pytest.mark.parametrize(
    "name", ["a", "b c", "ü/é", "%", "a~b_c.d-e", "日本", "emoji 🚚", "?&=#+", ""]
)
def test_step_values_are_percent_encoded_as_urllib_does(name):
    assert k.step_state_value(name) == f"step/{quote(name, safe='')}"
    assert k.step_state_value(name, "failed") == f"step/{quote(name, safe='')}/failed"


class TestRegions:
    def test_a_completed_pivot_is_compensated_only_under_compensate_pivot(self):
        pivot = region("p", pivot=True)
        assert pivot.fire("completed", "compensate") is None
        assert pivot.fire("completed", "compensate_pivot") == "compensating"
        assert pivot.fire("completed", "taint") == "tainted"

    def test_a_tainted_step_is_compensated_only_under_compensate_pivot(self):
        for found in (region("a"), region("p", pivot=True), region("s", started=True)):
            assert found.fire("tainted", "compensate") is None
            assert found.fire("tainted", "compensate_pivot") == "compensating"
        assert region("a").fire("completed", "compensate_pivot") is None

    def test_a_step_covering_a_start_compensates_from_failed_and_executing(self):
        covered = region("s", started=True)
        assert covered.fire("failed", "compensate") == "compensating"
        assert covered.fire("executing", "compensate") == "compensating"
        assert not next(s for s in covered.states if s.sub == "failed").final

    def test_a_started_pivot_compensates_only_what_did_not_complete(self):
        both = region("s", pivot=True, started=True)
        assert both.fire("completed", "compensate") is None
        assert both.fire("failed", "compensate") == "compensating"

    def test_duplicate_steps_and_foreign_pivots_are_refused(self):
        with pytest.raises(ValueError, match="unique"):
            k.chart_regions(("a", "a"))
        with pytest.raises(ValueError, match="pivots"):
            k.chart_regions(("a",), frozenset({"b"}))


class TestStepEvents:
    @pytest.mark.parametrize(
        ("status", "events"),
        [
            ("executing", ("start",)),
            ("waiting", ("start",)),
            ("asking", ("start",)),
            ("failed", ("start", "fail")),
            ("cancelled", ("start", "fail")),
            ("skipped", ("start", "fail")),
            ("completed", ("start", "succeed")),
            ("compensating", ("start", "succeed", "compensate")),
            ("compensation_waiting", ("start", "succeed", "compensate")),
            ("compensated", ("start", "succeed", "compensate", "compensated")),
            ("compensation_failed", ("start", "succeed", "compensate", "compensation_failed")),
        ],
    )
    def test_each_status_stands_for_chart_events(self, status, events):
        assert step_events(k.StepState(status)) == events

    def test_a_tainted_step_was_tainted_after_it_completed(self):
        assert step_events(k.StepState("completed", tainted=True))[-1] == "taint"

    def test_a_compensated_failure_covered_a_start(self):
        failure = k.Failure("s", 0, "E", "boom")
        assert step_events(k.StepState("compensated", failure=failure))[:2] == ("start", "fail")

    @pytest.mark.parametrize("status", ["compensating", "compensated", "compensation_failed"])
    def test_a_compensated_pivot_or_tainted_step_leaves_its_region_done(self, status):
        """The kernel undoes them under ``COMPENSATE_PIVOT`` only: ``compensate_pivot`` (#1138)."""
        assert region_state(region("p", pivot=True), k.StepState(status)) == status
        assert region_state(region("a"), k.StepState(status, tainted=True)) == status


# -- every corpus sequence on the step chart ----------------------------------------------

_LIFECYCLE = {
    ("executing", "compensating"): ("fail",),
    ("executing", "completed"): ("succeed",),
    ("executing", "rolled_back"): ("nothing_to_compensate",),
    ("executing", "failed"): ("fail_unrecoverable",),
    ("compensating", "rolled_back"): ("finish_compensation",),
    ("compensating", "failed"): ("compensation_failed",),
}


def _path(found: Region, source: str, target: str) -> list[str]:
    """The region's events from *source* to *target* (breadth first)."""
    paths: dict[str, list[str]] = {source: []}
    todo = [source]
    while todo:
        sub = todo.pop(0)
        for event, from_, to in found.transitions:
            if from_ == sub and to not in paths:
                paths[to] = [*paths[sub], event]
                todo.append(to)
    assert target in paths, f"{found.name}: no transition from {source} to {target}"
    return paths[target]


async def _reached(plan: k.SagaPlan, before: list[str], after: list[str]) -> list[str]:
    """Send the chart the events from *before* to *after*; the configuration it reaches."""
    regions = plan_regions(plan)
    names = [found.name for found in regions]
    pivots = frozenset(found.name for found in regions if found.pivot)
    started = frozenset(found.name for found in regions if found.started)
    old, new = k.lifecycle_state(before), k.lifecycle_state(after)
    running = ("executing", "compensating")
    if old not in running and new not in running:
        return after  # an operator resolved a stopped saga: no chart runs (3.x neither)
    if old in FINAL_STATES:  # an operator resumed it: a fresh chart adopts what completed
        before, old = ["pending"], "pending"
    model = Model()
    model.state = OrderedSet(before)
    chart = build_step_statechart(tuple(names), pivots, started)(None, model=model)
    await chart.activate_initial_state()
    events = []
    if old == "pending":
        events, old = ["start"], "executing"
    if new in ("executing", "compensating"):
        old_steps, new_steps = k.step_states(names, before), k.step_states(names, after)
        for index, found in enumerate(regions):
            source = old_steps.get(found.name, "pending")
            events += [f"s{index}__{e}" for e in _path(found, source, new_steps[found.name])]
    if old != new:
        events += _LIFECYCLE[(old, new)]
    for event in events:
        await chart.send(event)
    return configuration_values(chart)


def _written(scenario: harness.Scenario) -> tuple[k.SagaPlan, list[list[str]]]:
    plan = replace(scenario.plan, step_chart=True)
    state, written = k.empty_state(), [["pending"]]
    for item in scenario.inputs:
        state, commands = k.step(plan, state, item.event, item.now)
        log = commands[0]
        assert isinstance(log, k.WriteLog)
        if "configuration" in log.log_write:
            configuration = list(log.log_write["configuration"])
            assert configuration != written[-1], "written only when it changes"
            assert configuration == list(k.chart_configuration(plan, state))
            written.append(configuration)
    return plan, written


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_each_configuration_the_kernel_writes_is_reached_by_the_chart(path):
    plan, written = _written(harness.load(path))
    names = [spec.id for spec in plan.steps]
    assert len(written) > 1
    for before, after in zip(written, written[1:], strict=False):
        k.validate_configuration(names, after)
        assert asyncio.run(_reached(plan, before, after)) == after


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_off_the_step_chart_the_kernel_writes_no_configuration_nor_executing_rows(path):
    scenario = harness.load(path)
    plan = replace(scenario.plan, step_chart=False)
    state = k.empty_state()
    for item in scenario.inputs:
        state, commands = k.step(plan, state, item.event, item.now)
        rows = commands[0].log_write  # type: ignore[attr-defined]
        assert "configuration" not in rows
        assert all(a["status"] != "executing" for a in rows.get("activities", ()))
