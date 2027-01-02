"""The kernel state rebuilt from the saga log (ADR-046 section 10, answers 3 and 4, #1119).

The state is a fold of the log: :func:`replay_log` folds the journaled inputs
(``sagaz.kernel._journal``) through ``step()``, from the empty state, at their recorded
``now``. So it gives the original transitions, commands included, byte for byte, and
:func:`state_from_log` the state the run had: its timers (timeouts, retry backoffs, the
grace window, the deadline, the compensations' timers), its id counter and every other
field. Each replayed transition is checked against its row: the id counter and the timer
commands must be those recorded, or the log misses rows, or the plan changed since the
run (:class:`LogMismatchError`).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any

from sagaz.kernel._commands import Command
from sagaz.kernel._journal import Logged, LogMismatchError, read_log, timer_changes
from sagaz.kernel._orchestration import step
from sagaz.kernel._step import Transition
from sagaz.kernel._values import KernelState, SagaPlan, empty_state


def check_replayed(index: int, logged: Logged, transition: tuple[Any, tuple[Command, ...]]) -> None:
    """Refuse *transition* unless it gives *logged*'s id counter and timer commands."""
    state, commands = transition
    replayed = tuple(
        (key, None if due is None else datetime.fromisoformat(due))
        for key, due in timer_changes(commands)
    )
    if state.next_id != logged.next_id or replayed != logged.timers:
        name = type(logged.event).__name__
        msg = (
            f"transition {index} ({name} at {logged.now.isoformat()}) does not replay as "
            "recorded: the log misses rows, or the saga's plan changed since the run"
        )
        raise LogMismatchError(msg)


def replay_log(plan: SagaPlan, events: Iterable[Mapping[str, Any]]) -> tuple[Transition, ...]:
    """The transitions *plan* went through, replayed from the transaction's *events*."""
    state, transitions = empty_state(), []
    for index, logged in enumerate(read_log(events)):
        transition = step(plan, state, logged.event, logged.now)
        check_replayed(index, logged, transition)
        transitions.append(transition)
        state = transition[0]
    return tuple(transitions)


def state_from_log(plan: SagaPlan, events: Iterable[Mapping[str, Any]]) -> KernelState | None:
    """The state the run of *plan* left in *events*; None if the kernel journaled nothing.

    A log without journal rows (written by the 3.x engine, or by the kernel before #1119)
    still loads in every reader; it just does not rebuild into a kernel state.
    """
    transitions = replay_log(plan, events)
    return transitions[-1][0] if transitions else None
