"""
ChoreographedSaga — base class for event-driven saga participants.

A ``ChoreographedSaga`` discovers all ``@on_event``-decorated methods at
construction time and exposes them via ``_handlers``.  It is registered with
a ``ChoreographyEngine`` that subscribes each handler to the ``EventBus``.
"""

from __future__ import annotations

import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable
from contextvars import ContextVar
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import sagaz.choreography._joins as _joins
import sagaz.choreography._recovery as _recovery
import sagaz.choreography._roles as _roles
import sagaz.choreography._stamp as _stamp
import sagaz.choreography._waits as _waits
from sagaz.choreography._attempts import DEFAULT_RETRY_BACKOFF_BASE
from sagaz.choreography._begin import claim_correlation_id, first_event, policy_of, set_deadline
from sagaz.choreography._compensation import _TransactionEndMixin
from sagaz.choreography._handling import run as _handle
from sagaz.choreography._identity import identify, was_compensated
from sagaz.choreography._joining import _JoiningMixin
from sagaz.choreography._late import DEFAULT_UNDO, announce_pivot, remember_or_undo, undo_late
from sagaz.choreography._lateness import UNDECLARED, DeadlinePolicy, PolicyScope
from sagaz.choreography._nesting import node_or_handler
from sagaz.choreography._observe import Listeners, span, with_trace_context
from sagaz.choreography._tenancy import Tenancy
from sagaz.choreography.decorators import (
    RetryPolicy,
    call_maybe_async,
    declaration,
    get_compensated_event_type,
    get_emits,
    get_event_type,
    get_retry_policy,
    is_pivot,
)
from sagaz.choreography.events import Event
from sagaz.choreography.state import InMemoryParticipantState, ParticipantState
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.retry import RetryPolicy as StepRetryPolicy

if TYPE_CHECKING:
    from sagaz.choreography.protocol import Role
    from sagaz.core.tenant import TenantContext

logger = logging.getLogger(__name__)

#: The event whose handler is running, so ``emit()`` can continue its transaction.
current_cause: ContextVar[Event | None] = ContextVar("sagaz_choreography_cause", default=None)


class ChoreographedSaga(_JoiningMixin, _TransactionEndMixin):
    """
    Base class for saga participants in a choreography.

    Handlers are declared in one of two styles, not both:

    - declarative: a subclass marks methods with ``@on_event`` (and ``@compensate``);
    - imperative: ``ChoreographedSaga(name=...).on(event_type, handler, compensation=)``,
      where *handler* and *compensation* are called as ``fn(event, participant)``.

    The ``ChoreographyEngine`` subscribes the handlers to the ``EventBus`` when
    ``engine.register(saga)`` is called. Two handlers for one event type are a
    ``SagaDefinitionError``.

    Parameters
    ----------
    saga_id:
        Optional correlation ID.  Auto-assigned if omitted.
    name:
        Who the participant is: its state and the lineage of events are kept under it.
        Unique among services, shared by a service's replicas. Default: the class name.
    formerly:
        The names it had before a rename: it still answers to them (#571).
    """

    def __init__(
        self, saga_id: str | None = None, name: str | None = None, formerly: Iterable[str] = ()
    ) -> None:
        self.saga_id: str = saga_id or str(uuid4())
        self.name, self.formerly = identify(type(self).__name__ if name is None else name, formerly)
        self._events_handled: list[Event] = []
        self._handlers: dict[str, Any] = {}  # event_type → bound method
        self._compensators: dict[str, Any] = {}  # event_type → bound undo method
        self._policies: dict[str, RetryPolicy] = {}  # event_type → (max_retries, timeout)
        self._undo_policies: dict[str, RetryPolicy] = {}  # the same, for compensations
        self._waits = _waits.Waits()  # policies, compensation waits, when="started" (#1021)
        self._joins = _joins.Joins()  # joins, by the event types that feed them (#629)
        self._emits: dict[str, frozenset[str]] = {}  # event_type → what it declared it emits
        self._pivots: set[str] = set()  # event types whose handler is a pivot (#571)
        self._pivoting: set[str] = set()  # pivot deliveries in hand, already announced
        self._node_pivoted: set[str] = set()  # deliveries whose saga reached its pivot (#711)
        self._recovers: dict[str, Any] = {}  # event_type → forward recovery handler (#665)
        self._role: Role | None = None  # set by an engine with choreography= (#757)
        self._convergent: frozenset[str] = frozenset()  # entry points of joins (#1034)
        self._stamp: str | None = None  # and its blueprint's "<name>@<version>" (#758)
        self._expected: dict[str, frozenset[str]] = {}  # event_type → it must emit one of
        # Completed actions, finished and compensated transactions, handled
        # deliveries (#448). In memory unless the engine provides a durable state.
        self._state: ParticipantState = InMemoryParticipantState(self.max_tracked_transactions)
        self._publish: Callable[[Event], Awaitable[None]] | None = None
        # Set by the engine: makes sure deadlines are watched once one is set.
        self._watch_deadlines: Callable[[], None] | None = None
        # Set by the engine: its listeners (#563).
        self._listeners: Listeners = Listeners()
        # Set by the engine: its retry settings for a compensation run late (#676).
        self._undo_defaults = DEFAULT_UNDO
        self._tenancy: Tenancy = Tenancy()  # set by the engine: registry and quotas (#564)
        self._deadline_scope = PolicyScope()  # the engine's deadline policy (#818)
        self._discover_handlers()
        self._declarative = bool(self._handlers)

    def _discover_handlers(self) -> None:
        """
        Inspect all methods and collect those marked with ``@on_event``.
        Populates ``self._handlers`` as ``{event_type: bound_method}``.
        """
        for _name, method in inspect.getmembers(self, predicate=inspect.ismethod):
            if (undone := get_compensated_event_type(method)) is not None:
                self._compensators[undone] = method
                self._undo_policies[undone] = get_retry_policy(method)
            event_type = get_event_type(method)
            self._waits.discover(method, event_type, undone)
            if event_type is not None:
                self._add_handler(event_type, method, _name)
                self._policies[event_type] = get_retry_policy(method)
                if (declared := get_emits(method)) is not None:
                    self._emits[event_type] = declared
                if is_pivot(method):
                    self._pivots.add(event_type)
                logger.debug("%s registered handler %r for %r", self.name, _name, event_type)
            _recovery.discover(self, method)  # a @forward_recovery handler (#665)
            self._discover_join(method)  # an @on_all join (#629)
        _recovery.check(self)

    def _add_handler(self, event_type: str, handler: Callable[[Event], Any], what: str) -> None:
        if event_type in self._handlers:
            msg = f"{self.name} has two handlers for event type {event_type!r} (the second: {what})"
            raise SagaDefinitionError(msg)
        self._handlers[event_type] = handler

    def on(
        self,
        event_type: str,
        handler: Callable[[Event, ChoreographedSaga], Any] | None = None,
        compensation: Callable[[Event, ChoreographedSaga], Any] | None = None,
        *,
        saga: object = None,
        context: Callable[[Event], dict[str, Any]] | None = None,
        max_retries: int | None = None,
        timeout_seconds: float | None = None,
        emits: Iterable[str] | None = None,
        pivot: bool = False,
        recover: Callable[[Event, Exception, ChoreographedSaga], Any] | None = None,
        retry: StepRetryPolicy | None = None,
        compensation_when: str = _waits.COMPLETED,
    ) -> ChoreographedSaga:
        """Handle *event_type* with *handler*, undone by *compensation* (#560).

        The imperative counterpart of ``@on_event`` / ``@compensate``. Both functions
        are called as ``fn(event, participant)``, sync or async; the participant is
        how a handler emits its result (``await participant.emit(...)``). Returns
        the participant, so calls can be chained. *max_retries*, *timeout_seconds*,
        *emits* and *pivot* are those of ``@on_event``. *recover* is the handler's
        ``@forward_recovery``, called as ``recover(event, error, participant)`` (#665).
        *retry* is ``@on_event``'s, *compensation_when* ``@compensate``'s ``when`` (#1021).
        *saga* (a ``Saga`` subclass or factory) runs that saga as the handler, a node
        (#711): *context* builds its context from the event (default ``event.data``), the
        one type in *emits* is emitted with its result, its pivot is announced when it
        completes, and its compensation undoes it (``sagaz.choreography._nesting``).

        Raises:
            SagaDefinitionError: *event_type* already has a handler, the participant
                declares ``@on_event`` handlers, or it is already registered with an
                engine (which subscribed to its event types then).
        """
        if self._declarative:
            msg = f"{self.name} declares @on_event handlers: use one style, not both"
            raise SagaDefinitionError(msg)
        if self._publish is not None:
            msg = f"{self.name} is registered with an engine: add handlers before registering"
            raise SagaDefinitionError(msg)
        handler, compensation, max_retries = node_or_handler(  # saga=: a node (#711)
            event_type,
            saga,
            context,
            handler,
            compensation,
            pivot or recover is not None,
            emits,
            max_retries if max_retries is not None or retry is not None else None,
        )

        declared = declaration(
            event_type,
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            emits=emits,
            handler=handler,
            compensation=compensation,
            recover=recover,
        )
        self._waits.declare(event_type, retry, compensation_when, undone=compensation is not None)

        async def run(event: Event) -> object:
            return await call_maybe_async(handler, event, self)

        self._add_handler(event_type, run, getattr(handler, "__name__", repr(handler)))
        self._policies[event_type] = (max_retries, timeout_seconds)
        if declared is not None:
            self._emits[event_type] = declared
        if pivot:
            self._pivots.add(event_type)
        if compensation is not None:

            async def undo(event: Event) -> object:
                return await call_maybe_async(compensation, event, self)

            self._compensators[event_type] = undo
        if recover is not None:
            _recovery.add(self, event_type, recover)
        return self

    # ------------------------------------------------------------------
    # Event handling
    # ------------------------------------------------------------------

    def retry_policy(self, event_type: str) -> RetryPolicy:
        """The handler's ``(max_retries, timeout_seconds)``; ``None`` takes the default."""
        key = event_type if event_type in self._handlers else "*"
        return self._policies.get(key, (None, None))

    async def handle(self, event: Event) -> None:
        """
        Dispatch *event* to the appropriate ``@on_event`` handler, once.

        Looks up by exact event type first, then by ``"*"`` wildcard. The engine
        does not call this method (a participant may name a handler ``handle``): it
        runs the handler with its retries and timeout (#561).
        """
        await self._run(event)

    async def _run(
        self,
        event: Event,
        *,
        max_retries: int = 0,
        timeout_seconds: float | None = None,
        retry_backoff_base: float = DEFAULT_RETRY_BACKOFF_BASE,
    ) -> None:
        """Run *event*'s handler ``max_retries + 1`` times at most (#561)."""
        handler = self._handlers.get(event.event_type) or self._handlers.get("*")
        if handler is None:
            logger.debug("%s has no handler for %r; ignoring", self.name, event.event_type)
            return
        self._events_handled.append(event)
        logger.debug("%s handling %r (saga_id=%s)", self.name, event.event_type, self.saga_id)
        retries = (max_retries, timeout_seconds, retry_backoff_base)
        try:
            if event.event_type in self._joins.by_type:  # a contribution to a join (#629)
                await _joins.contribute(self, event, retries)
                return
            await _handle(self, handler, event, *retries)
        finally:
            self._pivoting.discard(event.event_id)
        await self._remember(event)

    # ------------------------------------------------------------------
    # Emitting and compensation
    # ------------------------------------------------------------------

    #: Transactions whose completed actions are remembered for compensation.
    max_tracked_transactions = 10_000
    #: The axis ``begin(deadline=)`` is measured on, and its allowed lateness (#749).
    deadline_policy: DeadlinePolicy = UNDECLARED

    async def _remember(self, event: Event) -> None:
        """Record *event*'s action as completed, or undo it if it came too late (#676)."""
        await remember_or_undo(self, event)

    async def was_compensated(self, correlation_id: str | None) -> bool:
        """True if this participant compensated *correlation_id* (a tombstone, #446)."""
        return correlation_id is not None and await was_compensated(self, correlation_id)

    async def emit(self, event_type: str, data: dict[str, Any] | None = None) -> Event:
        """Publish a follow-on event in the transaction of the event being handled.

        The new event keeps the correlation id and tenant of the event that
        triggered the running handler, records it as its cause, and names this
        participant as its source. Bound to a role (#757), it raises
        ``ContractViolationError`` for a type the role does not declare there.
        """
        if self._publish is None:
            msg = f"{self.name} is not registered with a ChoreographyEngine"
            raise RuntimeError(msg)
        cause = current_cause.get()
        _roles.check_emit(self, event_type, cause)
        await announce_pivot(self, cause)  # done, its notice older, before what follows (#571)
        event = Event(event_type, dict(data or {}), source=self.name)
        if cause is not None:
            event = event.caused_by(cause)
        # Announcing the result: the local action is done, so it is recorded
        # (atomically with the event on the unified saga log).
        remember = _recovery.remembers(self, cause)  # never in a recovery handler (#665)
        event = with_trace_context(_stamp.stamped(self._stamp, event))  # spans continue (#563)
        late = await self._state.publish(
            self.name, event, self._publish, cause=cause, remember=remember
        )
        if late and cause is not None:  # compensated while this handler ran (#676)
            await undo_late(self, cause)
        return event

    async def begin(
        self,
        event_type: str,
        data: dict[str, Any] | None = None,
        *,
        correlation_id: str | None = None,
        tenant: TenantContext | str | None = None,
        deadline: timedelta | float | None = None,
        deadline_policy: DeadlinePolicy | None = None,
        tenant_id: str | None = None,
        allow_rerun: bool = False,
    ) -> Event:
        """Start a new transaction by publishing its first event.

        A *correlation_id* runs once per tenant (#562), as a saga id does for
        ``Saga.run``: a second ``begin`` with it raises ``SagaAlreadyExistsError``
        before anything is published, so a retried request does not start the
        transaction (and its effects) again. ``allow_rerun=True`` starts it anyway.
        A generated correlation id is new, so it is not checked. The record lives
        with the participant state's handled deliveries, and is pruned with them.

        The event gets a new correlation id (or *correlation_id*), the given
        *tenant*, a ``TenantContext`` or a tenant id (default: the current tenant
        scope), and this participant as source. ``tenant_id=`` is the deprecated
        name of ``tenant`` (until 3.0).

        With a *deadline* (a ``timedelta`` or seconds), this participant owns
        the transaction's time limit: if no completion event arrives in time,
        its engine publishes ``choreography.compensate`` (#449). It is measured on the
        axis of *deadline_policy* (this transaction's, #818), else of the participant's
        ``deadline_policy`` (#749), else of its engine's, else on its clock.

        The tenant is checked against the engine's tenant registry (#564): an unknown
        or suspended tenant raises ``TenantNotFoundError`` / ``TenantSuspendedError``,
        and one over its ``max_concurrent_sagas`` raises ``QuotaExceededError``, before
        anything is claimed or published.
        """
        from sagaz.core.tenant import TenantContext, tenant_argument, tenant_scope

        given = tenant_argument(f"{type(self).__name__}.begin", tenant, tenant_id=tenant_id)
        if self._publish is None:
            msg = f"{self.name} is not registered with a ChoreographyEngine"
            raise RuntimeError(msg)
        _roles.check_emit(self, event_type, None)  # bound to a role: an entry point (#757)
        event = first_event(self.name, event_type, data, correlation_id, given, deadline)
        policy = policy_of(self, deadline, deadline_policy)
        # A refused tenant, or one over its quota, raises before the id is claimed (#564).
        tenant = self._tenancy.resolve(
            given if isinstance(given, TenantContext) else event.tenant_id
        )
        async with self._tenancy.transaction(tenant, event.saga_id, wait=False):
            if correlation_id is not None and not allow_rerun:
                await claim_correlation_id(self._state, event, event_type in self._convergent)
            if deadline is not None:
                event = await set_deadline(self, event, deadline, policy)
            with tenant_scope(tenant), span(self.name, event, "begin", producer=True):
                event = with_trace_context(_stamp.stamped(self._stamp, event))
                await self._state.publish(self.name, event, self._publish, begin=True)
        return event

    # ------------------------------------------------------------------
    # Introspection helpers
    # ------------------------------------------------------------------

    @property
    def events_handled(self) -> list[Event]:
        """All events dispatched to this saga since construction."""
        return list(self._events_handled)

    def emits(self, event_type: str) -> frozenset[str] | None:
        """What the handler of *event_type* declared it emits (``emits=``), or None."""
        return self._emits.get(event_type)

    def handles(self, event_type: str) -> bool:
        """Return *True* if this saga has a handler for *event_type*."""
        return event_type in self._handlers or "*" in self._handlers
