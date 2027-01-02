"""The commands an orchestrated saga's kernel returns (ADR-046 sections 2 and 3, #1117).

The shell commits the new state with the commands, then executes the effect commands in
their emission order. Fields the ADR leaves open (``...``) are marked *added*.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from sagaz.kernel._canonical import JSON
from sagaz.kernel._schema import KernelValue
from sagaz.kernel._values import Failure


class Command(KernelValue):
    """The base of the commands; the canonical form tags each with ``"type"``."""


@dataclass(frozen=True)
class WriteLog(Command):
    """One saga-log write per transition, committed with the state (section 8).

    ``log_write`` is the canonical JSON of a ``LogWrite`` (ADR-041): the kernel cannot
    import the storage types, so the shell builds the ``LogWrite`` from this data.
    """

    log_write: Mapping[str, JSON]


@dataclass(frozen=True)
class RunStep(Command):
    """Run attempt *attempt* of *step*; its outcome returns as an event."""

    step: str
    attempt: int


@dataclass(frozen=True)
class CancelStep(Command):
    """Ask the host to stop attempt *attempt* of *step*; cancellation is advisory."""

    step: str
    attempt: int


@dataclass(frozen=True)
class RunCompensation(Command):
    """Run attempt *attempt* of the compensation of *step* (0 for the first)."""

    step: str
    attempt: int


@dataclass(frozen=True)
class CancelCompensation(Command):
    """Ask the host to stop attempt *attempt* of *step*'s compensation (added; advisory)."""

    step: str
    attempt: int


@dataclass(frozen=True)
class AskRecovery(Command):
    """Call the ``@forward_recovery`` handler of *step* for *error*."""

    step: str
    error: Failure


@dataclass(frozen=True)
class ScheduleTimer(Command):
    """Deliver ``TimerFired(key)`` at *due_at*."""

    key: str
    due_at: datetime


@dataclass(frozen=True)
class CancelTimer(Command):
    """Drop the timer *key*."""

    key: str


@dataclass(frozen=True)
class CallHook(Command):
    """Call *hook* (``on_enter``...) for *step* on a copy of the context (section 10, 7)."""

    hook: str
    step: str | None = None


@dataclass(frozen=True)
class Notify(Command):
    """Notify the listeners of *listener_event* (``step`` and ``data`` added)."""

    listener_event: str
    step: str | None = None
    data: JSON = None
