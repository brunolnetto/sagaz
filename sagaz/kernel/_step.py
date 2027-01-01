"""The signature of the kernel: ``step(plan, state, event, now)`` (ADR-046 section 1, #1117).

This module fixes the type; the orchestration transitions are #1118. A step function is
synchronous and pure: it reads only its four arguments and returns the new state with the
commands, in emission order.
"""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from sagaz.kernel._canonical import utc
from sagaz.kernel._commands import Command
from sagaz.kernel._events import KernelEvent
from sagaz.kernel._values import KernelState, SagaPlan

#: What ``step()`` returns: the new state and the commands, in emission order.
Transition = tuple[KernelState, tuple[Command, ...]]


class Step(Protocol):
    """``step(plan, state, event, now) -> (state, commands)``."""

    def __call__(
        self, plan: SagaPlan, state: KernelState, event: KernelEvent, now: datetime, /
    ) -> Transition: ...


def check_now(state: KernelState, now: datetime) -> datetime:
    """*now* in UTC, refused if naive or earlier than the last instant *state* saw."""
    instant = utc(now)
    if instant < state.last_now:
        msg = f"now {instant.isoformat()} is before the last one, {state.last_now.isoformat()}"
        raise ValueError(msg)
    return instant
