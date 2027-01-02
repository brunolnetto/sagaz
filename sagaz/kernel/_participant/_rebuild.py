"""A participant's state rebuilt from its log (ADR-046 section 10, answers 3 and 4).

As for an orchestrated saga (``sagaz.kernel._rebuild``): the journal rows a participant's
transitions wrote (``KernelStep``, one per transition) fold through
``participant_step()`` from the empty state, at their recorded ``now``, into the state
the participant had, timers and id counter included. Each replayed transition must give
the recorded id counter and timer commands, or ``LogMismatchError`` is raised.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sagaz.kernel._journal import read_log
from sagaz.kernel._participant._step import ParticipantTransition, participant_step
from sagaz.kernel._participant._values import ParticipantPlan, Participation, empty_participation
from sagaz.kernel._rebuild import check_replayed


def replay_participant_log(
    plan: ParticipantPlan, events: Iterable[Mapping[str, Any]]
) -> tuple[ParticipantTransition, ...]:
    """The transitions *plan*'s participant went through, replayed from its rows."""
    state, transitions = empty_participation(), []
    for index, logged in enumerate(read_log(events)):
        transition = participant_step(plan, state, logged.event, logged.now)
        check_replayed(index, logged, transition)
        transitions.append(transition)
        state = transition[0]
    return tuple(transitions)


def participation_from_log(
    plan: ParticipantPlan, events: Iterable[Mapping[str, Any]]
) -> Participation | None:
    """The state the participant left in *events*; None if it journaled nothing."""
    transitions = replay_participant_log(plan, events)
    return transitions[-1][0] if transitions else None
