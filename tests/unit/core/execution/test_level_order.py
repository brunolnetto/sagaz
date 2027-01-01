"""Execution and compensation levels list their steps in declaration order (#1113).

The levels used to be built by iterating a ``set`` of step names, so the order of
the steps inside a level changed with ``PYTHONHASHSEED``: between processes and
between runs of the same saga.
"""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from sagaz.core.decorators import Saga, step
from sagaz.core.execution.graph import CircularDependencyError, SagaExecutionGraph

REPO = Path(__file__).resolve().parents[4]
NAMES = ["reserve", "charge", "ship", "notify", "audit", "zeta", "alpha", "mid"]

_PROBE = textwrap.dedent(
    """
    import json

    from sagaz.core.decorators import Saga
    from sagaz.core.execution.graph import SagaExecutionGraph

    NAMES = {names!r}

    graph = SagaExecutionGraph()
    for name in NAMES:
        graph.register_compensation(name, lambda ctx: None)
    graph.register_compensation("last", lambda ctx: None, depends_on=NAMES[:3])
    for name in [*reversed(NAMES), "last"]:
        graph.mark_step_executed(name)

    async def run(ctx):
        return {{}}

    saga = Saga(name="probe")
    for name in NAMES:
        saga.add_step(name, run)
    saga.add_step("last", run, depends_on=NAMES[:3])
    forward = [[s.step_id for s in level] for level in saga.get_execution_order()]

    print(json.dumps({{"compensation": graph.get_compensation_order(), "forward": forward}}))
    """
)


def _levels_under(seed: str) -> dict:
    env = {**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(REPO)}
    code = _PROBE.format(names=NAMES)
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    )
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_levels_do_not_depend_on_the_hash_seed():
    results = {seed: _levels_under(seed) for seed in ("0", "1", "2", "3", "42")}
    first = results["0"]
    assert all(result == first for result in results.values()), results
    assert first["forward"] == [NAMES, ["last"]]
    assert first["compensation"] == [[*NAMES[3:], "last"], NAMES[:3]]


def test_a_compensation_level_is_in_declaration_order_not_execution_order():
    graph = SagaExecutionGraph()
    for name in NAMES:
        graph.register_compensation(name, lambda ctx: None)
    for name in reversed(NAMES):  # parallel steps may finish in any order
        graph.mark_step_executed(name)

    assert graph.get_compensation_order() == [NAMES]


def test_compensation_levels_keep_their_members():
    graph = SagaExecutionGraph()
    graph.register_compensation("a", lambda ctx: None)
    graph.register_compensation("b", lambda ctx: None, depends_on=["a"])
    graph.register_compensation("c", lambda ctx: None, depends_on=["a"])
    graph.register_compensation("d", lambda ctx: None, depends_on=["b", "c"])
    for name in ["a", "c", "b", "d"]:
        graph.mark_step_executed(name)

    assert graph.get_compensation_order() == [["d"], ["b", "c"], ["a"]]


def test_only_executed_steps_are_compensated():
    graph = SagaExecutionGraph()
    for name in ["x", "y", "z"]:
        graph.register_compensation(name, lambda ctx: None)
    graph.mark_step_executed("z")
    graph.mark_step_executed("x")

    assert graph.get_compensation_order() == [["x", "z"]]


async def _run(ctx):
    return {}


def test_a_forward_level_is_in_add_step_order():
    saga = Saga(name="declared")
    for name in ["zulu", "alpha", "mike"]:
        saga.add_step(name, _run)
    saga.add_step("end", _run, depends_on=["mike", "zulu"])

    levels = [[s.step_id for s in level] for level in saga.get_execution_order()]

    assert levels == [["zulu", "alpha", "mike"], ["end"]]


def test_a_decorated_forward_level_follows_the_steps_list():
    """A decorated saga collects its steps in source order (#1127); a level keeps it."""

    class Declared(Saga):
        @step(name="zulu")
        async def zulu(self, ctx):
            return {}

        @step(name="alpha")
        async def alpha(self, ctx):
            return {}

        @step(name="mike")
        async def mike(self, ctx):
            return {}

        @step(name="end", depends_on=["mike", "zulu"])
        async def end(self, ctx):
            return {}

    saga = Declared()
    levels = [[s.step_id for s in level] for level in saga.get_execution_order()]
    declared = [s.step_id for s in saga.get_steps()]

    assert declared == ["zulu", "alpha", "mike", "end"]
    assert levels == [["zulu", "alpha", "mike"], ["end"]]


def test_the_reported_cycle_is_stable():
    graph = SagaExecutionGraph()
    graph.register_compensation("a", lambda ctx: None, depends_on=["c"])
    graph.register_compensation("b", lambda ctx: None, depends_on=["a"])
    graph.register_compensation("c", lambda ctx: None, depends_on=["b"])

    with pytest.raises(CircularDependencyError) as caught:
        graph.validate()

    assert caught.value.cycle == ["a", "c", "b", "a"]
