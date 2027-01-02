"""The orchestration kernel's state is a fold of its log (ADR-046 section 10, #1119).

For every corpus scenario and every prefix of it, the rows written so far rebuild the live
state field by field, replay into the recorded commands byte for byte, and let a restart
from the log alone go on as the uninterrupted run. The ``restart_*`` scenarios restart
(``Recovered``) while each kind of timer is pending.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from sagaz import kernel as k
from tests.conformance import harness
from tests.conformance.from_log import assert_rebuild_from_log, log_rows

CORPUS = sorted((Path(__file__).parent / "orchestration").glob("*.json"))
T0 = datetime(2027, 1, 1, tzinfo=UTC)

#: The timer kinds of the kernel: each is pending at a restart in some scenario.
TIMER_KINDS = {
    "timeout",
    "retry",
    "grace",
    "deadline",
    "compensation-timeout",
    "compensation-retry",
}


def _scenario(name: str) -> harness.Scenario:
    return harness.load(Path(__file__).parent / "orchestration" / f"{name}.json")


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_the_log_rebuilds_the_state_and_replays_the_commands(path):
    assert_rebuild_from_log(harness.load(path))


def test_a_restart_happens_while_each_kind_of_timer_is_pending():
    pending = set()
    for path in CORPUS:
        scenario = harness.load(path)
        trace = harness.run(k.step, scenario.plan, scenario.inputs)
        for index, item in enumerate(scenario.inputs):
            if isinstance(item.event, k.Recovered) and index:
                timers = k.from_canonical(trace[index - 1].state, k.KernelState).timers
                pending |= {key.split(":")[0] for key in timers}
    assert pending >= TIMER_KINDS


def test_every_transition_of_a_started_saga_leads_with_its_journal_row():
    for path in CORPUS:
        scenario = harness.load(path)
        for entry in harness.run(k.step, scenario.plan, scenario.inputs):
            events = json.loads(entry.commands)[0]["log_write"]["events"]
            assert events[0]["event_type"] == k.RECORD
            assert sum(e["event_type"] == k.RECORD for e in events) == 1


def test_an_input_before_start_writes_nothing():
    plan = _scenario("sequential_success").plan
    state, commands = k.step(plan, k.empty_state(), k.Recovered(), T0)
    assert commands == (k.WriteLog({}),)
    assert k.state_from_log(plan, []) is None


def test_the_journal_leaves_out_what_the_same_write_carries():
    scenario = _scenario("retry_after_timeout")
    rows = log_rows(harness.run(k.step, scenario.plan, scenario.inputs))
    inputs = [r["payload"]["input"] for r in rows if r["event_type"] == k.RECORD]
    assert "context" not in inputs[0]  # SagaStarted carries it
    succeeded = [i for i in inputs if i["type"] == "StepSucceeded"]
    assert succeeded
    assert all("result" not in i for i in succeeded)  # StepExecuted carries it


def test_a_stale_completion_keeps_its_result_in_the_journal():
    scenario = _scenario("stale_completion_after_cancel")
    trace = harness.run(k.step, scenario.plan, scenario.inputs)
    stale = [
        json.loads(e.commands)[0]["log_write"]["events"]
        for e in trace
        if len(json.loads(e.commands)[0]["log_write"]["events"]) == 1
        and json.loads(e.event)["type"] == "StepSucceeded"
    ]
    assert stale
    assert all("result" in rows[0]["payload"]["input"] for rows in stale)


def test_a_log_without_journal_rows_does_not_rebuild():
    rows = [
        {"event_type": "SagaStarted", "occurred_at": T0.isoformat(), "payload": {}},
        {"event_type": "StepExecuted", "occurred_at": T0.isoformat(), "payload": {}},
    ]
    assert k.read_log(rows) == ()
    assert k.state_from_log(_scenario("sequential_success").plan, rows) is None
    assert k.pending_timers(rows) == {}


def test_a_log_missing_a_row_does_not_replay():
    scenario = _scenario("retry_after_timeout")
    rows = log_rows(harness.run(k.step, scenario.plan, scenario.inputs))
    journal = [i for i, r in enumerate(rows) if r["event_type"] == k.RECORD]
    del rows[journal[1]]  # the timeout that fired
    with pytest.raises(k.LogMismatchError, match="does not replay as recorded"):
        k.state_from_log(scenario.plan, rows)


def test_a_changed_plan_does_not_replay():
    scenario = _scenario("retry_after_timeout")
    rows = log_rows(harness.run(k.step, scenario.plan, scenario.inputs))
    first = scenario.plan.steps[0]
    changed = k.PlanStep(first.id, timeout=timedelta(seconds=9), retry=first.retry)
    plan = k.SagaPlan(scenario.plan.name, (changed, *scenario.plan.steps[1:]))
    with pytest.raises(k.LogMismatchError):
        k.state_from_log(plan, rows)


def test_an_elided_field_without_its_row_is_refused():
    scenario = _scenario("sequential_success")
    rows = log_rows(harness.run(k.step, scenario.plan, scenario.inputs[:1]))
    with pytest.raises(k.LogMismatchError, match="has no SagaStarted"):
        k.read_log([r for r in rows if r["event_type"] == k.RECORD])


def test_the_journal_rows_read_datetimes_too():
    scenario = _scenario("retry_after_timeout")
    rows = log_rows(harness.run(k.step, scenario.plan, scenario.inputs))
    typed = [{**r, "occurred_at": datetime.fromisoformat(r["occurred_at"])} for r in rows]
    assert k.read_log(typed) == k.read_log(rows)
    with pytest.raises(k.LogMismatchError, match="a datetime or an ISO string"):
        k.read_log([{**rows[0], "occurred_at": 0}, rows[1]])


def test_a_hook_s_changes_are_journaled_and_rebuilt():
    """``HookReturned`` writes no 3.x row; its journal row carries ``context_update``."""
    scenario = _scenario("hooks_success")
    trace = harness.run(k.step, scenario.plan, scenario.inputs)
    rows = log_rows(trace)
    hooks = [
        r["payload"]["input"]
        for r in rows
        if r["event_type"] == k.RECORD and r["payload"]["input"]["type"] == "HookReturned"
    ]
    assert any(h["context_update"] for h in hooks)
    rebuilt = k.state_from_log(scenario.plan, rows)
    assert rebuilt == k.from_canonical(trace[-1].state, k.KernelState)
