"""A choreography participant's plan and its state in one transaction (ADR-046 section 4).

``ParticipantPlan`` is the participant's role as data: its handlers, joins, completion
events and the engine's settings, resolved by the shell when it registers the participant
(tenant caps included, section 9). ``Participation`` is what ``step()`` folds for one
participant in one transaction, the state section 4 lists: the actions it recorded, in
order (the pivot notices among them, as 3.x keeps them), its deadline if it owns one, its
tombstone, its stops, the deliveries it handled and those it is handling. Both are
frozen; their payloads are read-only JSON (``sagaz.kernel._canonical``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from sagaz.kernel._canonical import JSON
from sagaz.kernel._schema import KernelValue
from sagaz.kernel._values import EPOCH, Failure, RetryPlan

#: The version of the participation's shape; its canonical form carries it as ``"kernel"``.
PARTICIPATION_VERSION = 1


@dataclass(frozen=True)
class Hop(KernelValue):
    """One hop of an event's lineage: the event handled and who handled it (#571)."""

    event_id: str
    participant: str | None = None


@dataclass(frozen=True)
class CarriedDeadline(KernelValue):
    """The event-time deadline a transaction's events carry (#817): ``SharedDeadline``."""

    owner: str
    event_due_at: datetime
    due_at: datetime
    axis: str = "event"


@dataclass(frozen=True)
class Envelope(KernelValue):
    """A choreography event as the kernel reads and writes it: ``Event`` without what the
    shell adds on the way out (the trace context, the blueprint's stamp, the signature)
    or reads on the way in (``recorded_at``: the kernel's ``now`` is the arrival)."""

    event_id: str
    event_type: str
    saga_id: str
    created_at: datetime
    data: Mapping[str, JSON] = field(default_factory=dict)
    tenant_id: str = "default"
    causation_id: str | None = None
    source: str | None = None
    lineage: tuple[Hop, ...] = ()
    deadline: CarriedDeadline | None = None


@dataclass(frozen=True)
class UndoPlan(KernelValue):
    """A compensation's settings (``@compensate``, else the engine's), resolved.

    ``attempts`` is ``max_retries + 1``; the waits between them are ``base * 2**n``,
    never above ``max_delay`` (#970, #1021). ``when`` is ``"completed"`` or
    ``"started"`` (a handler that still failed is undone too, #1021).
    """

    attempts: int
    base: timedelta
    max_delay: timedelta
    timeout: timedelta | None = None
    when: str = "completed"


@dataclass(frozen=True)
class HandlerPlan(KernelValue):
    """One handler (``@on_event``, ``on()``, a node or a join's handler) as numbers.

    ``attempts`` is ``max_retries + 1`` after the engine's defaults, the handler's
    ``RetryPolicy`` and the tenant's cap; ``retry`` holds the waits between them. A
    handler without a ``RetryPolicy`` has ``policy`` False: the shell then reports no
    error as permanent and no ``retry_after``, as 3.x does. ``compensation`` is its
    ``@compensate``; ``recovery`` the ``max_retries`` of its ``@forward_recovery``. ``node``: its
    handler runs a saga (#711), whose pivot makes it a pivot. ``emits`` is what its role (or
    ``emits=``) lets it publish, ``None`` for anything: a resume's ``emit`` is checked on it.
    """

    event_type: str
    attempts: int
    retry: RetryPlan
    timeout: timedelta | None = None
    policy: bool = False
    pivot: bool = False
    compensation: UndoPlan | None = None
    recovery: int | None = None
    node: bool = False
    emits: tuple[str, ...] | None = None


@dataclass(frozen=True)
class JoinPlan(KernelValue):
    """An ``@on_all`` join (#629): its key, the event types it waits for and its window."""

    key: str
    event_types: tuple[str, ...]
    within: timedelta | None = None


@dataclass(frozen=True)
class ParticipantPlan(KernelValue):
    """A participant's role as data (section 1): handlers, joins and the engine's settings.

    ``participant`` is its name (the derived ids' participant, section 5), ``formerly`` the
    names it had (#571). ``handlers`` are in declaration order; a join's handler is listed
    under the join's key. ``undo`` holds the engine's settings for compensations that set
    none. ``late_completion_hold`` is how long a late completion holds the actions (#817);
    ``None`` holds them until the owner's compensation. ``deadline_axis`` and
    ``allowed_lateness`` are its default ``DeadlinePolicy`` (#818), which a join's window
    is measured on.
    """

    participant: str
    handlers: tuple[HandlerPlan, ...] = ()
    joins: tuple[JoinPlan, ...] = ()
    completion_events: tuple[str, ...] = ()
    formerly: tuple[str, ...] = ()
    act_after_completion: bool = False
    shared_deadlines: bool = True
    late_completion_hold: timedelta | None = timedelta(seconds=300)
    deadline_axis: str = "processing"
    allowed_lateness: timedelta = timedelta(0)
    undo: UndoPlan = UndoPlan(4, timedelta(milliseconds=500), timedelta(seconds=30), timedelta(60))


@dataclass(frozen=True)
class Delivery(KernelValue):
    """An event whose handler is at work: running, waiting to retry or asking for recovery.

    ``attempt`` numbers every run of the handler for the event, so a completion of an
    earlier attempt is stale; ``base`` is the first of the current run (a recovery retry
    starts a new one). ``runs`` counts the runs, ``recoveries`` the recovery retries used.
    ``envelope`` is the event as delivered; ``alternate`` is what ``retry_alt`` answers
    merged over its data (:attr:`current`). ``announced``: its pivot notice is published;
    ``recorded``: its action is; ``pivoted``: its node's saga reached its pivot (#711);
    ``resumed``: a person resumed its stop, so it is after a pivot (#907). ``join``: the
    join whose handler runs, the event being the contribution that completed it (#629).
    """

    envelope: Envelope
    status: str = "running"
    attempt: int = 0
    base: int = 0
    runs: int = 1
    recoveries: int = 0
    started_at: datetime = EPOCH
    announced: bool = False
    recorded: bool = False
    pivoted: bool = False
    resumed: bool = False
    join: str | None = None
    alternate: Mapping[str, JSON] = field(default_factory=dict)
    failure: Failure | None = None

    @property
    def current(self) -> Envelope:
        """The event as the current run handles it: ``alternate`` merged over its data."""
        if not self.alternate:
            return self.envelope
        return replace(self.envelope, data={**self.envelope.data, **self.alternate})


@dataclass(frozen=True)
class OwnedDeadline(KernelValue):
    """The deadline of a transaction this participant began (#449, #749).

    ``event_due_at`` is set for an event-time deadline. ``claimed``: a late event or the
    timer asked for compensation already; ``suspended_at``: a stop suspended it (#906).
    """

    due_at: datetime
    event_due_at: datetime | None = None
    claimed: bool = False
    suspended_at: datetime | None = None


@dataclass(frozen=True)
class ParticipantStop(KernelValue):
    """A stop for forward recovery (#665): the event it failed on, why, and its answer.

    ``envelope`` is the event as delivered, which a resume runs again (#907). ``answer``
    is ``resume``, ``resolve`` or ``compensated`` once a request won it, by
    ``answered_by``.
    """

    stop_id: str
    envelope: Envelope
    reason: str
    attempts: int
    error_type: str
    message: str
    stopped_at: datetime
    answer: str | None = None
    answered_by: str | None = None


@dataclass(frozen=True)
class Undoing(KernelValue):
    """A compensation of the transaction in progress: what is left, newest first.

    ``cause`` is the event the ``choreography.compensated`` report is caused by: the
    ``choreography.compensate`` request, or, for a late undo (#676), the late action.
    ``attempt`` numbers the compensation attempts of the action at the head of ``todo``.
    """

    cause: Envelope
    todo: tuple[Envelope, ...]
    undone: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()
    kept: tuple[str, ...] = ()
    late: bool = False
    attempt: int = 0
    started: bool = False


@dataclass(frozen=True)
class Participation(KernelValue):
    """One participant's part of one transaction (section 4).

    ``ended`` is the tombstone, ``completed`` or ``compensated``; ``held`` marks a late
    completion waiting for the owner's compensation (#817). ``handled`` are the event ids
    done for good, ``deliveries`` those whose handler is at work. ``undoing`` is a queue:
    a late undo waits for the compensation at work.
    """

    transaction_id: str
    tenant_id: str
    last_now: datetime
    next_id: int
    actions: tuple[Envelope, ...] = ()
    deliveries: Mapping[str, Delivery] = field(default_factory=dict)
    handled: frozenset[str] = frozenset()
    ended: str | None = None
    held: bool = False
    deadline: OwnedDeadline | None = None
    stops: tuple[ParticipantStop, ...] = ()
    undoing: tuple[Undoing, ...] = ()
    joins: Mapping[str, tuple[Envelope, ...]] = field(default_factory=dict)
    fired: frozenset[str] = frozenset()
    timers: Mapping[str, datetime] = field(default_factory=dict)


def empty_participation() -> Participation:
    """The state before the participant took part: no transaction, at the epoch."""
    return Participation(transaction_id="", tenant_id="default", last_now=EPOCH, next_id=0)
