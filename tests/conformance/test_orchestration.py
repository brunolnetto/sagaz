"""The orchestration kernel through the conformance harness (ADR-046 sections 3 and 6, #1118).

The corpus is ``tests/conformance/orchestration/``: one scenario per flow of section 3.
Each must replay to its recorded bytes, survive a restart after any input, and give the
same bytes under two hash seeds.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sagaz import kernel as k
from tests.conformance import harness, kernels

CORPUS_DIR = Path(__file__).parent / "orchestration"
CORPUS = sorted(CORPUS_DIR.glob("*.json"))
KERNEL = "tests.conformance.kernels:orchestration"

#: The flows the corpus must cover: ADR-046 sections 3 and 6, #1118's acceptance.
FLOWS = {
    "sequential_success",
    "sequential_second_fails",
    "retry_after_timeout",
    "retries_run_out",
    "stale_completion_after_cancel",
    "parallel_fail_fast",
    "parallel_wait_all",
    "parallel_grace_in_window",
    "parallel_grace_expires",
    "compensation_levels",
    "compensation_fails",
    "deadline",
    "pivot_partially_committed",
    "recovery_retry",
    "recovery_skip",
    "recovery_compensate_pivot",
    "recovery_retries_run_out",
    "recovery_manual_then_two_operators",
    "recovery_resolved_then_resume_refused",
    "recovery_before_pivot",
    "nested_saga_pivoted",
    "nested_saga_stopped",
    "recovered",
    # a restart from the log while each kind of timer is pending (#1119)
    "restart_step_timeout",
    "restart_retry_backoff",
    "restart_grace_window",
    "restart_deadline",
    "restart_compensation_timers",
    # On the step chart: executing rows and the chart's configuration (#1121).
    "step_chart_sequential_success",
    "step_chart_sequential_second_fails",
    "step_chart_parallel_fail_fast",
    "step_chart_pivot_partially_committed",
    "step_chart_recovery_skip",
    "hooks_success",
    "hooks_failure",
}


def test_the_corpus_covers_every_flow():
    assert {path.stem for path in CORPUS} == FLOWS


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_replay_gives_the_recorded_bytes(path):
    harness.assert_replay(kernels.orchestration, harness.load(path))


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_a_restart_after_any_input_changes_nothing(path):
    harness.assert_restart(kernels.orchestration, harness.load(path))


def test_the_traces_are_the_same_bytes_under_two_hash_seeds():
    found = harness.hash_seed_digests(KERNEL, CORPUS)
    in_process = [
        harness.digest(harness.run(k.step, s.plan, s.inputs)) for s in map(harness.load, CORPUS)
    ]
    assert found == {"0": in_process, "1": in_process}


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_every_transition_leads_with_exactly_one_write(path):
    scenario = harness.load(path)
    for entry in harness.run(k.step, scenario.plan, scenario.inputs):
        commands = k.commands_from_canonical(entry.commands)
        assert isinstance(commands[0], k.WriteLog), entry
        assert not any(isinstance(c, k.WriteLog) for c in commands[1:]), entry


def test_the_corpus_files_are_as_record_writes_them(tmp_path):
    for path in CORPUS:
        copy = tmp_path / path.name
        copy.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        harness.record(kernels.orchestration, copy)
        assert copy.read_text(encoding="utf-8") == path.read_text(encoding="utf-8"), path.name


def test_the_derived_ids_name_the_transaction_and_the_plan_participant():
    scenario = harness.load(CORPUS_DIR / "sequential_success.json")
    first = json.loads(harness.run(k.step, scenario.plan, scenario.inputs[:1])[0].commands)
    journal, event = first[0]["log_write"]["events"]
    assert event["event_id"] == k.derive_id("tx-1", "orchestrator", 0)
    assert journal["event_id"] == k.derive_id("tx-1", "orchestrator", 1)
