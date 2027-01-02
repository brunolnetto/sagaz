"""The orchestration kernel's state rebuilt from its saga-log rows (ADR-046 section 10, #1119).

:func:`assert_rebuild_from_log` checks, after every input of a scenario, that the rows the
transitions wrote so far (their ``WriteLog`` events, through JSON as a store keeps them):

- rebuild the live state, field by field (``sagaz.kernel.state_from_log``, or
  ``participation_from_log`` for a participant's scenario, #1122);
- give the pending timers without the plan (``sagaz.kernel.pending_timers``);
- replay into the recorded commands, byte for byte (``sagaz.kernel.replay_log``,
  assertion 3 of section 6);
- and that going on from the rebuilt state gives the uninterrupted trace (assertion 4,
  restarted from the log alone).
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from sagaz import kernel as k
from tests.conformance import harness


def log_rows(trace: Sequence[harness.Entry]) -> list[dict[str, Any]]:
    """The lifecycle rows the transitions of *trace* wrote, in order, as plain JSON."""
    rows: list[dict[str, Any]] = []
    for entry in trace:
        write = json.loads(entry.commands)[0]
        rows.extend(write["log_write"].get("events", ()))
    return rows


def _rebuilders(plan: Any) -> tuple[Any, Any, Any]:
    """The step, the state type and the rebuild functions of *plan*'s kernel."""
    if isinstance(plan, k.ParticipantPlan):
        rebuild = (k.participation_from_log, k.replay_participant_log)
        return k.participant_step, k.Participation, rebuild
    return k.step, k.KernelState, (k.state_from_log, k.replay_log)


def assert_rebuild_from_log(scenario: harness.Scenario) -> None:
    plan = scenario.plan
    step, state_type, (from_log, replay) = _rebuilders(plan)
    full = harness.run(step, plan, scenario.inputs)
    for stop in range(1, len(full) + 1):
        rows = log_rows(full[:stop])
        live = k.from_canonical(full[stop - 1].state, state_type)
        rebuilt = from_log(plan, rows)
        where = f"{scenario.name}, after input {stop - 1}"
        assert rebuilt == live, f"{where}: the state rebuilt from the log differs"
        assert k.to_canonical(rebuilt) == full[stop - 1].state, where
        assert k.pending_timers(rows) == dict(live.timers), f"{where}: pending timers"
        replayed = [k.commands_to_canonical(c) for _, c in replay(plan, rows)]
        assert replayed == [e.commands for e in full[:stop]], f"{where}: replayed commands"
        tail = harness.run(step, plan, scenario.inputs[stop:], rebuilt)
        harness.assert_same(full[:stop] + tail, full, f"{where}: restart from the log")
