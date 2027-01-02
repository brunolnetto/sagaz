"""The choreography participant's kernel through the conformance harness (ADR-046 4 and 6).

The corpus is ``tests/conformance/participant/``: one scenario per flow of section 4
(#1122). Each must replay to its recorded bytes, survive a restart after any input, give
the same bytes under two hash seeds, and rebuild from its log after every input.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sagaz import kernel as k
from tests.conformance import harness, kernels
from tests.conformance.from_log import assert_rebuild_from_log, log_rows

CORPUS_DIR = Path(__file__).parent / "participant"
CORPUS = sorted(CORPUS_DIR.glob("*.json"))
KERNEL = "tests.conformance.kernels:participant"

#: The flows the corpus must cover: ADR-046 section 4, #1122's acceptance.
FLOWS = {
    # handlers: attempts, retries, timeouts, permanent errors, stale outcomes
    "handled_then_compensated",
    "retry_then_succeeds",
    "timeout_then_retry",
    "retry_after_and_permanent",
    "retries_run_out",
    "duplicate_delivery",
    # tombstones (#446, #816)
    "after_compensation_refused",
    "completion_then_refused",
    "act_after_completion",
    # deadlines on both axes, and lateness (#449, #749, #817)
    "deadline_processing",
    "deadline_completed_in_time",
    "deadline_event_time",
    "late_event_not_owner",
    "late_completion_held_until_compensation",
    # pivots and late undos (#571, #676)
    "pivot_notice_keeps_ancestors",
    "own_pivot_announced",
    "late_handler_undone",
    "late_pivot_kept",
    "compensation_retries_then_fails",
    "when_started_is_undone",
    # forward recovery, stops and their answers (ADR-045, #665, #906, #907)
    "recovery_retry_alt_recovered",
    "recovery_skip",
    "recovery_before_pivot_compensates",
    "recovery_manual_then_resumed",
    "recovery_exhausted_then_resolved",
    "stop_answered_by_compensation",
    "stop_suspends_the_deadline",
    # a nested saga as a handler (#711), joins (#629)
    "node_stopped_and_pivoted",
    "join_fires_once",
    "join_window_ends",
    # a restart while each kind of timer, a handler or a question is pending
    "restart_handler_and_timeout",
    "restart_compensation_and_deadline",
    "restart_hold_and_window",
    "restart_asking_recovery",
}

#: The participant's timer kinds: each is pending at a restart in some scenario.
TIMER_KINDS = {
    "timeout",
    "retry",
    "deadline",
    "hold",
    "window",
    "compensation-timeout",
    "compensation-retry",
}


def test_the_corpus_covers_every_flow():
    assert {path.stem for path in CORPUS} == FLOWS


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_replay_gives_the_recorded_bytes(path):
    harness.assert_replay(kernels.participant, harness.load(path))


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_a_restart_after_any_input_changes_nothing(path):
    harness.assert_restart(kernels.participant, harness.load(path))


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_the_log_rebuilds_the_state_and_replays_the_commands(path):
    assert_rebuild_from_log(harness.load(path))


def test_the_traces_are_the_same_bytes_under_two_hash_seeds():
    found = harness.hash_seed_digests(KERNEL, CORPUS)
    in_process = [
        harness.digest(harness.run(k.participant_step, s.plan, s.inputs))
        for s in map(harness.load, CORPUS)
    ]
    assert found == {"0": in_process, "1": in_process}


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_every_transition_leads_with_its_journal_row(path):
    scenario = harness.load(path)
    for entry in harness.run(k.participant_step, scenario.plan, scenario.inputs):
        commands = k.commands_from_canonical(entry.commands)
        assert isinstance(commands[0], k.WriteLog), entry
        assert not any(isinstance(c, k.WriteLog) for c in commands[1:]), entry
        events = json.loads(entry.commands)[0]["log_write"]["events"]
        assert [e["event_type"] for e in events] == [k.RECORD]


def test_the_corpus_files_are_as_record_writes_them(tmp_path):
    for path in CORPUS:
        copy = tmp_path / path.name
        copy.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        harness.record(kernels.participant, copy)
        assert copy.read_text(encoding="utf-8") == path.read_text(encoding="utf-8"), path.name


def test_a_restart_happens_while_each_kind_of_timer_is_pending():
    pending = set()
    for path in CORPUS:
        scenario = harness.load(path)
        trace = harness.run(k.participant_step, scenario.plan, scenario.inputs)
        for index, item in enumerate(scenario.inputs):
            if isinstance(item.event, k.Recovered) and index:
                timers = k.from_canonical(trace[index - 1].state, k.Participation).timers
                pending |= {key.split(":")[0] for key in timers}
    assert pending >= TIMER_KINDS


def test_the_derived_ids_name_the_transaction_and_the_participant():
    scenario = harness.load(CORPUS_DIR / "deadline_processing.json")
    first = json.loads(
        harness.run(k.participant_step, scenario.plan, scenario.inputs[:1])[0].commands
    )
    published = first[0]["log_write"]["publish"][0]
    assert published["event_id"] == k.derive_id("tx-1", "orders", 0)
    assert first[0]["log_write"]["events"][0]["event_id"] == k.derive_id("tx-1", "orders", 1)


def test_a_log_missing_a_row_does_not_replay():
    scenario = harness.load(CORPUS_DIR / "retry_then_succeeds.json")
    rows = log_rows(harness.run(k.participant_step, scenario.plan, scenario.inputs))
    del rows[1]  # the failure
    with pytest.raises(k.LogMismatchError):
        k.participation_from_log(scenario.plan, rows)
