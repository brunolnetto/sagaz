"""The inputs and the commands of a choreography participant's kernel (ADR-046 section 4).

The inputs section 4 names are here: ``Begin``, ``Delivered``, ``HandlerSucceeded`` and
``HandlerFailed``, with ``Emitted`` for each event a running handler publishes (3.x
publishes it at once, inside the handler, so the kernel does too). The participant also
takes the orchestration kernel's ``CompensationSucceeded`` and ``CompensationFailed``
(``step`` is the compensated action's ``event_id``), ``RecoveryDecided`` (``step`` is the
failed event's ``event_id``), ``TimerFired`` and ``Recovered``. Control events arrive as
``Delivered`` envelopes, as on the bus.

Its commands add ``RunHandler``, ``CancelHandler`` and ``Observe`` to the orchestration
kernel's ``WriteLog``, ``RunCompensation``, ``AskRecovery``, ``ScheduleTimer``,
``CancelTimer`` and ``Notify``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta

from sagaz.kernel._canonical import JSON
from sagaz.kernel._commands import Command
from sagaz.kernel._events import KernelEvent
from sagaz.kernel._participant._values import Envelope


@dataclass(frozen=True)
class Begin(KernelEvent):
    """The participant begins a transaction (``begin()``): its first event (#449).

    The transaction id and the tenant come from the shell (the root id, section 5); the
    event's id is derived. ``deadline`` is ``begin(deadline=)``; ``axis`` and
    ``allowed_lateness`` are its ``DeadlinePolicy`` (#749, #818).
    """

    transaction_id: str
    event_type: str
    data: Mapping[str, JSON] = field(default_factory=dict)
    tenant_id: str = "default"
    deadline: timedelta | None = None
    axis: str = "processing"
    allowed_lateness: timedelta = timedelta(0)


@dataclass(frozen=True)
class Delivered(KernelEvent):
    """*envelope* arrived, verified and admitted by the shell; its arrival time is ``now``."""

    envelope: Envelope


@dataclass(frozen=True)
class Emitted(KernelEvent):
    """Attempt *attempt* of the handler of *event_id* publishes *event_type* with *data*."""

    event_id: str
    attempt: int
    event_type: str
    data: Mapping[str, JSON] = field(default_factory=dict)


@dataclass(frozen=True)
class HandlerSucceeded(KernelEvent):
    """Attempt *attempt* of the handler of *event_id* returned.

    ``pivoted``: the handler ran a saga of its own that reached its pivot (a node, #711).
    """

    event_id: str
    attempt: int
    pivoted: bool = False


@dataclass(frozen=True)
class HandlerFailed(KernelEvent):
    """Attempt *attempt* of the handler of *event_id* raised; the shell classified the error.

    ``stopped``: the handler's saga stopped for a person (``NodeStoppedError``, #711), so the
    participant stops too. ``pivoted``: that saga reached its pivot before.
    """

    event_id: str
    attempt: int
    error_type: str
    message: str
    permanent: bool = False
    retry_after: timedelta | None = None
    timeout: bool = False
    stopped: bool = False
    pivoted: bool = False


@dataclass(frozen=True)
class RunHandler(Command):
    """Run attempt *attempt* of the handler of the delivery *event_id*; its outcome returns."""

    event_id: str
    attempt: int


@dataclass(frozen=True)
class CancelHandler(Command):
    """Ask the host to stop attempt *attempt* of the handler of *event_id* (advisory)."""

    event_id: str
    attempt: int


@dataclass(frozen=True)
class Observe(Command):
    """What became of the delivery *event_id*: the ``outcome`` 3.x counts and observes.

    ``duplicate``, ``after_compensation``, ``late``, ``after_completion``, ``handled``,
    ``failed``, ``recovered``, ``skipped`` or ``stopped``. Metrics stay in the shell,
    counted from this command (section 2).
    """

    event_id: str
    event_type: str
    outcome: str
