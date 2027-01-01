"""The conformance harness runs a toy kernel through every assertion (ADR-046, #1117).

The toy corpus is ``tests/conformance/toy/``; the broken toys prove each assertion fails
when it should. The real kernel's corpus comes with it (#1118).
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from sagaz import kernel as k
from tests.conformance import harness, toy

TOY = Path(__file__).parent / "toy"
CORPUS = sorted(TOY.glob("*.json"))
SEQUENTIAL = "tests.conformance.toy:sequential"


def test_the_toy_corpus_is_there():
    assert len(CORPUS) >= 3


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_replay_gives_the_recorded_bytes(path):
    harness.assert_replay(toy.sequential, harness.load(path))


@pytest.mark.parametrize("path", CORPUS, ids=lambda p: p.stem)
def test_a_restart_after_any_input_changes_nothing(path):
    harness.assert_restart(toy.sequential, harness.load(path))


def test_the_traces_are_the_same_bytes_under_two_hash_seeds():
    found = harness.hash_seed_digests(SEQUENTIAL, CORPUS)
    in_process = [
        harness.digest(harness.run(toy.step, s.plan, s.inputs)) for s in map(harness.load, CORPUS)
    ]
    assert found == {"0": in_process, "1": in_process}


def test_replay_fails_on_a_changed_byte(tmp_path):
    data = json.loads(CORPUS[0].read_text(encoding="utf-8"))
    data["steps"][-1]["state"]["version"] += 1
    changed = tmp_path / "changed.json"
    changed.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(AssertionError, match="input 2"):
        harness.assert_replay(toy.sequential, harness.load(changed))


def test_restart_fails_for_a_kernel_with_hidden_state():
    with pytest.raises(AssertionError, match="after"):
        harness.assert_restart(toy.hidden_counter, harness.load(CORPUS[0]))


def test_the_hash_seed_check_catches_set_order(tmp_path):
    data = json.loads(CORPUS[0].read_text(encoding="utf-8"))
    data["plan"]["steps"] = [
        {**data["plan"]["steps"][0], "id": name} for name in ("a", "b", "c", "d", "e")
    ]
    data["steps"] = data["steps"][:1]
    scenario = tmp_path / "set_order.json"
    scenario.write_text(json.dumps(data), encoding="utf-8")
    found = harness.hash_seed_digests("tests.conformance.toy:set_ordered", [scenario])
    assert found["0"] != found["1"]


def test_record_writes_what_replay_expects(tmp_path):
    data = json.loads(CORPUS[0].read_text(encoding="utf-8"))
    for line in data["steps"]:
        line["state"], line["commands"] = {}, []
    path = tmp_path / "blank.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    harness.main(["record", SEQUENTIAL, str(path)])
    assert harness.load(path).expected == harness.load(CORPUS[0]).expected


def test_the_corpus_files_are_as_record_writes_them(tmp_path):
    for path in CORPUS:
        copy = tmp_path / path.name
        copy.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        harness.record(toy.sequential, copy)
        assert copy.read_text(encoding="utf-8") == path.read_text(encoding="utf-8"), path.name


def test_the_toy_refuses_an_earlier_now():
    scenario = harness.load(CORPUS[0])
    late, early = scenario.inputs[1], replace(scenario.inputs[0], event=k.Recovered())
    with pytest.raises(ValueError, match="before"):
        harness.run(toy.step, scenario.plan, [scenario.inputs[0], late, early])
