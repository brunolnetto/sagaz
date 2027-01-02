"""The input events of an orchestrated saga's kernel (ADR-046 section 3, #1117).

The shell turns every outcome into one of these and hands it to ``step()``. The field
lists follow the ADR; fields it leaves open (``...``) are marked *added*, and mirror the
3.x API they stand for. Payloads are JSON the shell has passed through ``json_safe``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta

from sagaz.kernel._canonical import JSON
from sagaz.kernel._schema import KernelValue


class KernelEvent(KernelValue):
    """The base of the input events; the canonical form tags each with ``"type"``."""


@dataclass(frozen=True)
class Start(KernelEvent):
    """Start a transaction; its id comes from the shell (the root id, section 5)."""

    transaction_id: str
    context: Mapping[str, JSON] = field(default_factory=dict)


@dataclass(frozen=True)
class StepSucceeded(KernelEvent):
    """Attempt *attempt* of *step* returned *result*.

    ``pivoted`` (added): the step ran a saga of its own that reached its pivot (a nested
    saga, section 10 answer 6), so the step is a pivot for this saga.
    """

    step: str
    attempt: int
    result: JSON = None
    pivoted: bool = False


@dataclass(frozen=True)
class StepFailed(KernelEvent):
    """Attempt *attempt* of *step* raised; the shell classified the error (section 2)."""

    step: str
    attempt: int
    error_type: str
    message: str
    permanent: bool
    retry_after: timedelta | None = None
    #: The error is a ``TimeoutError``; its row reads "timed out after ...s" (added).
    timeout: bool = False
    #: A nested saga reached its pivot before it failed (added, section 10 answer 6).
    pivoted: bool = False
    #: A nested saga's final status: ``forward_recovery`` stops this saga too, ``failed``
    #: makes it fail after compensating (added).
    node_status: str | None = None
    #: The action returned, but its result is one the run refuses (3.x #729): the step ran,
    #: so it fails at once, without a retry or its handler, and is compensated (added).
    returned: bool = False
    #: The step did not run: its idempotency key is in doubt (3.x #569). A compensation
    #: that covers a start leaves it alone (added).
    unstarted: bool = False


@dataclass(frozen=True)
class StepCancelled(KernelEvent):
    """Attempt *attempt* of *step* stopped after a ``CancelStep``."""

    step: str
    attempt: int


@dataclass(frozen=True)
class RunCancelled(KernelEvent):
    """The task running the saga was cancelled (added, 3.x #969).

    The steps at work are cancelled and the saga fails, then compensates, with a
    ``SagaCancelledError``. A cancellation once the saga compensates changes nothing: the
    compensation goes on to its end.
    """


@dataclass(frozen=True)
class TimerFired(KernelEvent):
    """The timer *key* is due; simultaneous timers fire in ``(due_at, key)`` order."""

    key: str


@dataclass(frozen=True)
class CompensationSucceeded(KernelEvent):
    """Attempt *attempt* of the compensation of *step* returned (``attempt`` added)."""

    step: str
    attempt: int = 0


@dataclass(frozen=True)
class CompensationFailed(KernelEvent):
    """Attempt *attempt* of the compensation of *step* raised (fields after ``step`` added)."""

    step: str
    error_type: str
    message: str
    attempt: int = 0


@dataclass(frozen=True)
class RecoveryDecided(KernelEvent):
    """The ``@forward_recovery`` handler of *step* chose *action* (a ``RecoveryAction`` value).

    *action* ``""`` is no usable answer: *data* is then ``{"reason": "handler_error"}`` or
    ``{"reason": "invalid_answer"}``. For a retry, a JSON object *data* updates the context.
    """

    step: str
    action: str
    data: JSON = None


@dataclass(frozen=True)
class OperatorResumed(KernelEvent):
    """An operator resumed a saga in ``forward_recovery`` (fields added: ``resume_forward``)."""

    skip: tuple[str, ...] = ()
    context_update: Mapping[str, JSON] = field(default_factory=dict)
    resumed_by: str = ""
    note: str = ""


@dataclass(frozen=True)
class OperatorResolved(KernelEvent):
    """An operator ended a saga in ``forward_recovery`` (fields added: ``resolve_stored``)."""

    resolution: str
    resolved_by: str = ""
    note: str = ""
    replayed_as: str | None = None


@dataclass(frozen=True)
class HookReturned(KernelEvent):
    """What a function run on a copy of the context changed (section 10, answer 7; #1120).

    *hook* is the hook a ``CallHook`` named (``on_enter``...), or ``action`` and
    ``compensation`` for the changes a step's action or compensation made to its copy in
    place, reported just before its outcome. *context_update* updates the context.
    """

    hook: str
    step: str | None = None
    context_update: Mapping[str, JSON] = field(default_factory=dict)


@dataclass(frozen=True)
class Recovered(KernelEvent):
    """The shell restarted: the kernel re-emits what is outstanding (section 2)."""
