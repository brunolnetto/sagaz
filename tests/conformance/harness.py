"""The conformance harness of the saga kernel (ADR-046 section 6, #1117).

A scenario is a plan and its ``(now, event)`` inputs, with the expected state and
commands after each input, stored as JSON::

    {"name": "...", "kernel": "participant", "plan": {...},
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

``"kernel"`` names the kernel the plan and the states are of: ``orchestration`` (the
default, ``SagaPlan`` and ``KernelState``) or ``participant`` (``ParticipantPlan`` and
``Participation``, #1122). A kernel is named ``module:factory``; the factory returns a
fresh ``step`` function.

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
    plan: Any
    inputs: tuple[Input, ...]
    expected: tuple[Entry, ...]


#: The kernels a scenario's ``"kernel"`` names: the plan's type, the state's and the empty
#: state. Without the key, a scenario is the orchestration kernel's (#1118).
KINDS: dict[str, tuple[type[Any], type[Any], Callable[[], Any]]] = {
    "orchestration": (k.SagaPlan, k.KernelState, k.empty_state),
    "participant": (k.ParticipantPlan, k.Participation, k.empty_participation),
}


def kind_of(plan: object) -> tuple[type[Any], type[Any], Callable[[], Any]]:
    """The plan type, the state type and the empty state of *plan*'s kernel."""
    return next(kind for kind in KINDS.values() if isinstance(plan, kind[0]))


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


def load_inputs(data: dict[str, Any]) -> tuple[Any, list[Input]]:
    """The plan and the inputs of scenario data, without its expected values."""
    inputs = [
        Input(k.utc(datetime.fromisoformat(line["now"])), k.decode(k.KernelEvent, line["event"]))
        for line in data["steps"]
    ]
    plan_type = KINDS[data.get("kernel", "orchestration")][0]
    return k.decode(plan_type, data["plan"]), inputs


def run(step: Any, plan: Any, inputs: Sequence[Input], state: Any = None) -> tuple[Entry, ...]:
    """Fold *inputs* through *step* from *state* (the empty state by default)."""
    current = kind_of(plan)[2]() if state is None else state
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
    plan_type, state_type, empty = kind_of(scenario.plan)
    for stop in range(len(scenario.inputs) + 1):
        head, tail = scenario.inputs[:stop], scenario.inputs[stop:]
        prefix = run(make(), scenario.plan, head)
        plan = k.from_canonical(k.to_canonical(scenario.plan), plan_type)
        stored = prefix[-1].state if prefix else k.to_canonical(empty())
        reloaded = k.from_canonical(stored, state_type)
        assert_same(prefix + run(make(), plan, tail, reloaded), full, f"reload after {stop}")
        rebuilt = run(make(), plan, _recorded(prefix))
        assert_same(rebuilt, prefix, f"rebuild of the first {stop}")
        state = k.from_canonical(rebuilt[-1].state, state_type) if rebuilt else None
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
    """A scenario as ``record`` writes it: a plan step (or handler) per line, an input in four."""
    listed = "handlers" if "handlers" in data["plan"] else "steps"  # one per line
    plan = {key: value for key, value in data["plan"].items() if key != listed}
    steps = [_line(spec) for spec in data["plan"][listed]]
    inputs = []
    for line in data["steps"]:
        fields = [f'"{key}": {_line(line[key])}' for key in ("now", "event", "state", "commands")]
        inputs.append("{\n" + "\n".join(_items(fields, "      ")) + "\n    }")
    head = [f'"{key}": {_line(value)}' for key, value in sorted(plan.items())]
    plan_text = "\n".join(
        [
            "{",
            *_items(
                [*head, f'"{listed}": [\n' + "\n".join(_items(steps, "      ")) + "\n    ]"],
                "    ",
            ),
            "  }",
        ]
    )
    body = [
        *([f'"kernel": {_line(data["kernel"])}'] if "kernel" in data else []),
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
