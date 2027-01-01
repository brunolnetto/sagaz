"""The conformance harness of the saga kernel (ADR-046 section 6, #1117).

A scenario is a plan and its ``(now, event)`` inputs, with the expected state and
commands after each input, stored as JSON::

    {"name": "...", "plan": {...},
     "steps": [{"now": "2027-01-01T00:00:00+00:00", "event": {"type": "Start", ...},
                "state": {"kernel": 1, ...}, "commands": [{"type": "RunStep", ...}]}]}

The assertions that hold before a real kernel exists:

1. **Replay** (:func:`assert_replay`): folding the inputs through ``step()`` gives the
   expected trace, byte for byte.
2. **Restart** (:func:`assert_restart`): stopping after any input k, then going on from the
   persisted state, or from the state rebuilt by folding the recorded prefix, gives the
   same trace as an uninterrupted run. Each part runs on a fresh kernel.
3. **Hash seed** (:func:`hash_seed_digests`): the traces are the same bytes under two
   ``PYTHONHASHSEED`` values, each run in its own interpreter.

A kernel is named ``module:factory``; the factory returns a fresh ``step`` function.

    python -m tests.conformance.harness trace MODULE:FACTORY SCENARIO.json...
    python -m tests.conformance.harness record MODULE:FACTORY SCENARIO.json...

``record`` rewrites each scenario's expected states and commands from the kernel: use it
to write a scenario, then read the result before committing it. It writes one line per
plan step, and per input one line for each of its ``now``, event, state and commands, so
a change shows as a change of those lines (:func:`render`).
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sagaz import kernel as k

ROOT = Path(__file__).resolve().parents[2]
Factory = Callable[[], k.Step]


@dataclass(frozen=True)
class Input:
    now: datetime
    event: k.KernelEvent


@dataclass(frozen=True)
class Entry:
    """One line of a trace: ``(now, event, state_bytes, commands_bytes)``."""

    now: datetime
    event: bytes
    state: bytes
    commands: bytes


@dataclass(frozen=True)
class Scenario:
    name: str
    plan: k.SagaPlan
    inputs: tuple[Input, ...]
    expected: tuple[Entry, ...]


def load(path: Path) -> Scenario:
    """The scenario stored in *path*; expected values are re-encoded as canonical bytes."""
    data = json.loads(path.read_text(encoding="utf-8"))
    plan, inputs = load_inputs(data)
    expected = tuple(
        Entry(
            item.now, k.to_canonical(item.event), k.dumps(line["state"]), k.dumps(line["commands"])
        )
        for item, line in zip(inputs, data["steps"], strict=True)
    )
    return Scenario(data["name"], plan, tuple(inputs), expected)


def load_inputs(data: dict[str, Any]) -> tuple[k.SagaPlan, list[Input]]:
    """The plan and the inputs of scenario data, without its expected values."""
    inputs = [
        Input(k.utc(datetime.fromisoformat(line["now"])), k.decode(k.KernelEvent, line["event"]))
        for line in data["steps"]
    ]
    return k.decode(k.SagaPlan, data["plan"]), inputs


def run(
    step: k.Step, plan: k.SagaPlan, inputs: Sequence[Input], state: k.KernelState | None = None
) -> tuple[Entry, ...]:
    """Fold *inputs* through *step* from *state* (the empty state by default)."""
    current = k.empty_state() if state is None else state
    trace = []
    for item in inputs:
        current, commands = step(plan, current, item.event, item.now)
        trace.append(
            Entry(
                item.now,
                k.to_canonical(item.event),
                k.to_canonical(current),
                k.commands_to_canonical(commands),
            )
        )
    return tuple(trace)


def _first_difference(got: Sequence[Entry], want: Sequence[Entry]) -> str:
    for index, (a, b) in enumerate(zip(got, want, strict=False)):
        if a != b:
            return f"input {index} ({a.now.isoformat()}):\n  got  {a}\n  want {b}"
    return f"{len(got)} entries, expected {len(want)}"


def assert_same(got: Sequence[Entry], want: Sequence[Entry], what: str) -> None:
    assert tuple(got) == tuple(want), f"{what}: {_first_difference(got, want)}"


def assert_replay(make: Factory, scenario: Scenario) -> None:
    """Assertion 1: the inputs fold to the expected trace, byte for byte."""
    assert_same(run(make(), scenario.plan, scenario.inputs), scenario.expected, scenario.name)


def _recorded(entries: Sequence[Entry]) -> list[Input]:
    return [Input(e.now, k.from_canonical(e.event, k.KernelEvent)) for e in entries]


def assert_restart(make: Factory, scenario: Scenario) -> None:
    """Assertion 4: a stop after any input k, then a restart, changes nothing."""
    full = run(make(), scenario.plan, scenario.inputs)
    for stop in range(len(scenario.inputs) + 1):
        head, tail = scenario.inputs[:stop], scenario.inputs[stop:]
        prefix = run(make(), scenario.plan, head)
        plan = k.from_canonical(k.to_canonical(scenario.plan), k.SagaPlan)
        stored = prefix[-1].state if prefix else k.to_canonical(k.empty_state())
        reloaded = k.from_canonical(stored, k.KernelState)
        assert_same(prefix + run(make(), plan, tail, reloaded), full, f"reload after {stop}")
        rebuilt = run(make(), plan, _recorded(prefix))
        assert_same(rebuilt, prefix, f"rebuild of the first {stop}")
        state = k.from_canonical(rebuilt[-1].state, k.KernelState) if rebuilt else None
        assert_same(rebuilt + run(make(), plan, tail, state), full, f"rebuild after {stop}")


def digest(trace: Sequence[Entry]) -> str:
    """A SHA-256 over a trace's bytes, to compare traces across processes."""
    sha = hashlib.sha256()
    for entry in trace:
        for part in (entry.now.isoformat().encode(), entry.event, entry.state, entry.commands):
            sha.update(len(part).to_bytes(8, "big") + part)
    return sha.hexdigest()


def factory(ref: str) -> Factory:
    """The kernel factory named ``module:attribute``."""
    module, _, name = ref.partition(":")
    made: Factory = getattr(importlib.import_module(module), name)
    return made


def hash_seed_digests(
    ref: str, paths: Sequence[Path], seeds: Sequence[str] = ("0", "1")
) -> dict[str, list[str]]:
    """Assertion 5's data: each scenario's trace digest, per ``PYTHONHASHSEED``."""
    found = {}
    for seed in seeds:
        env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT)}
        command = [
            sys.executable,
            "-m",
            "tests.conformance.harness",
            "trace",
            ref,
            *map(str, paths),
        ]
        out = subprocess.run(
            command, capture_output=True, text=True, check=True, env=env, cwd=ROOT, timeout=300
        )
        found[seed] = out.stdout.split()
    return found


def record(make: Factory, path: Path) -> None:
    """Rewrite the expected states and commands of the scenario in *path* from the kernel."""
    data = json.loads(path.read_text(encoding="utf-8"))
    plan, inputs = load_inputs(data)
    trace = run(make(), plan, inputs)
    for line, entry in zip(data["steps"], trace, strict=True):
        line["state"] = json.loads(entry.state)
        line["commands"] = json.loads(entry.commands)
    path.write_text(render(data), encoding="utf-8")


def _line(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(", ", ": "))


def _items(rows: Sequence[str], indent: str) -> list[str]:
    return [f"{indent}{row}{',' if i < len(rows) - 1 else ''}" for i, row in enumerate(rows)]


def render(data: dict[str, Any]) -> str:
    """A scenario as ``record`` writes it: a plan step per line, an input in four lines."""
    plan = {key: value for key, value in data["plan"].items() if key != "steps"}
    steps = [_line(spec) for spec in data["plan"]["steps"]]
    inputs = []
    for line in data["steps"]:
        fields = [f'"{key}": {_line(line[key])}' for key in ("now", "event", "state", "commands")]
        inputs.append("{\n" + "\n".join(_items(fields, "      ")) + "\n    }")
    head = [f'"{key}": {_line(value)}' for key, value in sorted(plan.items())]
    plan_text = "\n".join(
        [
            "{",
            *_items(
                [*head, '"steps": [\n' + "\n".join(_items(steps, "      ")) + "\n    ]"], "    "
            ),
            "  }",
        ]
    )
    body = [
        f'"name": {_line(data["name"])}',
        f'"plan": {plan_text}',
        '"steps": [\n' + "\n".join(_items(inputs, "    ")) + "\n  ]",
    ]
    return "{\n" + "\n".join(_items(body, "  ")) + "\n}\n"


def main(argv: Sequence[str]) -> int:
    action, ref, *paths = argv
    make = factory(ref)
    for path in map(Path, paths):
        if action == "record":
            record(make, path)
        else:
            plan, inputs = load_inputs(json.loads(path.read_text(encoding="utf-8")))
            sys.stdout.write(digest(run(make(), plan, inputs)) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
