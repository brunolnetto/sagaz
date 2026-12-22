"""
ChoreographyEngine — wires ChoreographedSagas to an EventBus.

The engine manages saga lifecycle: registering their event handlers with the
bus and tracking active saga instances.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

import sagaz.choreography._joins as _joins
import sagaz.choreography._roles as _roles
import sagaz.core._checks as _checks
from sagaz.choreography._attempts import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_BASE,
    DEFAULT_TIMEOUT,
)
from sagaz.choreography._control import SUBSCRIBED
from sagaz.choreography._deadlines import DeadlineWatcher
from sagaz.choreography._dispatch import Dispatcher, RetryDefaults
from sagaz.choreography._holds import DEFAULT_HOLD, Holds
from sagaz.choreography._identity import Identity, claim
from sagaz.choreography._lateness import DeadlinePolicy
from sagaz.choreography._observe import DEFAULT_LISTENER_TIMEOUT, Listeners
from sagaz.choreography._operating import Operator
from sagaz.choreography._owned import Owned
from sagaz.choreography._pivot import fragile
from sagaz.choreography._tenancy import Tenancy
from sagaz.choreography.events import AbstractEventBus, Event, HandlerT
from sagaz.choreography.relay import ChoreographyRelay
from sagaz.choreography.saga import ChoreographedSaga
from sagaz.choreography.state import ParticipantState, create_participant_state
from sagaz.choreography.state._base import require_recovery

if TYPE_CHECKING:
    from sagaz.choreography.protocol import Choreography
    from sagaz.core.listeners import SagaListener
    from sagaz.core.storage.saga_log import SagaLogStore
    from sagaz.core.tenant import TenantRegistry

logger = logging.getLogger(__name__)


class ChoreographyEngine(Operator):
    """
    Routes events from an ``EventBus`` to registered ``ChoreographedSaga``
    instances.

    Parameters
    ----------
    bus:
        The ``EventBus`` to subscribe to.
    choreography:
        The ``Choreography`` its participants play (#757): ``register()`` refuses one that
        plays no role or differs from it, a participant emits only what its role declares,
        and a handler that must emit and does not fails. Its completion events are the
        engine's; every event published is stamped ``"<name>@<version>"`` (#758).
    completion_events:
        Event types that end a transaction successfully; participants then forget what
        they would have compensated, and the deadline is cleared. A participant does not
        act on a business event of a transaction it saw complete (#816): it is counted with
        ``outcome="after_completion"``. Deprecated (#758, until 3.0, with a
        ``DeprecationWarning``): declare them in *choreography*; a different set is refused.
    act_after_completion:
        ``True`` keeps running handlers of business events that arrive after their
        transaction completed, as releases before #816 did (nothing undoes what they do).
    shared_deadlines / late_completion_hold:
        A transaction begun with an event-time deadline (#749) carries it on its events,
        so every participant judges lateness (#817): a late event is not acted on
        (``outcome="late"``), and a late completion does not make a participant forget
        its actions. It holds them until the owner's compensation arrives, or for
        ``late_completion_hold`` seconds (default 300; ``None``: until it arrives), then
        forgets them, as the owner judged the completion on time. ``shared_deadlines=False``
        ignores the deadline events carry: only the owner judges, as before #817.
    deadline_policy:
        The ``DeadlinePolicy`` of its participants that declare none (#818). A
        ``begin(deadline_policy=...)`` takes precedence, then the participant's own
        ``deadline_policy``, then this; default ``None``: processing time.
    state:
        Where registered participants keep their completed actions, tombstones
        and handled deliveries: a ``ParticipantState`` or a URL
        (``sqlite://...``, ``postgresql://...``). Default: each participant's
        own memory, lost on restart. A shared durable state lets replicas of a
        participant compensate each other's actions (#448). A state given as a
        URL is created by the engine, and ``stop()`` closes it; one given as an
        object belongs to the caller, who closes it (#767).
    saga_log:
        A ``SagaLogStore`` or URL (ADR-041): participant state lives on the
        unified saga log, and every published event is written to the log and
        its outbox in one database transaction. ``engine.relay`` then publishes
        the outbox on *bus*, every *relay_interval* seconds while the engine
        runs (or call ``await engine.relay.relay()``). As for *state*, ``stop()``
        closes a log given as a URL, not one given as an object.
    deadline_poll_interval / deadline_lease:
        How often expired deadlines (``begin(..., deadline=...)``) are checked,
        and for how long a replica's claim on one holds (seconds, #449).
    default_max_retries / default_timeout / retry_backoff_base / compensation_backoff_base:
        For a handler that does not set ``max_retries`` / ``timeout_seconds``: it runs
        ``default_max_retries + 1`` times at most (3 retries), each attempt under
        ``default_timeout`` seconds (60; ``None`` for no limit), waiting
        ``retry_backoff_base * 2**n`` seconds between attempts (#561), as an
        orchestrated step does. A handler with a non-idempotent effect should set
        ``max_retries=0``. *compensation_backoff_base* is a compensation's first wait,
        0.5 s when ``None``, so its retries outlast a short outage (#970).
        *retry_max_delay* caps every wait, 30 s when ``None`` (#1021).
    delivery_lease:
        How long a delivery stays reserved while its handler runs (seconds, #561).
        If the process dies meanwhile, the broker's redelivery is handled once
        the reservation expired; a duplicate arriving before is dropped. Default
        ``None``: long enough for all the handler's attempts (``(max_retries + 1)
        * timeout`` plus the backoffs and a minute), or an hour without a timeout.
    listeners:
        ``SagaListener`` instances (``LoggingSagaListener``, ``MetricsSagaListener``,
        your own) told what each registered participant does (#563): its steps
        (``on_step_*``: saga name = participant, step = event type, saga id =
        correlation id) and its compensations (``on_compensation_*``). The
        ``on_saga_*`` hooks come from a ``ChoreographyTracker``'s listeners, once per
        transaction. A listener that raises is logged and ignored.
    service:
        The service this engine runs in, the same for all its replicas (#571). With it,
        the engine announces its participants on the bus when it starts, and reports
        (an error log, and ``engine.identity.conflicts``) a participant name that
        another service announced too. Without it nothing is announced.
    tenant_registry:
        The ``TenantRegistry`` an event's tenant is checked against (#564); default,
        the global configuration's (``SagaConfig.tenant_registry``). With one, a
        participant runs a handler only for a registered, active tenant (otherwise
        it asks for compensation), within its quotas: ``max_concurrent_sagas``
        counts this process's transactions of the tenant, shared with orchestrated
        sagas, and a delivery over it waits; ``max_retries`` and
        ``max_step_duration_seconds`` cap handlers and compensations. ``begin()``
        raises for a refused tenant or over the quota.
    listener_timeout:
        Seconds an async listener call may take (default 5) before it is cancelled,
        logged and skipped: listeners run on the hot path. ``None``: no limit.

    Handlers and compensations also run in OpenTelemetry spans when
    ``opentelemetry`` is installed: an event carries its publisher's trace
    context, so a transaction is one trace across participants and services.

    Each delivery is deduplicated by ``event_id`` and runs in the event's tenant
    scope. If a handler still raises after its retries, the engine publishes a
    ``COMPENSATE`` event and every participant undoes its ``@compensate`` actions
    for it. ``resume()`` and ``resolve()`` answer one that stopped (#908).

    Example
    -------
    ::

        bus = EventBus()
        engine = ChoreographyEngine(bus)

        class MySaga(ChoreographedSaga):
            @on_event("order.created")
            async def handle_order(self, event: Event) -> None:
                await bus.publish(Event("payment.initiate", event.data))

        engine.register(MySaga())
        await engine.start()
        await bus.publish(Event("order.created", {"order_id": "ORD-1"}))
        await engine.stop()
    """

    def __init__(
        self,
        bus: AbstractEventBus,
        *,
        choreography: Choreography | None = None,
        completion_events: Iterable[str] = (),
        act_after_completion: bool = False,
        shared_deadlines: bool = True,
        deadline_policy: DeadlinePolicy | None = None,
        late_completion_hold: float | None = DEFAULT_HOLD,
        state: ParticipantState | str | None = None,
        deadline_poll_interval: float = 1.0,
        deadline_lease: float = 60.0,
        saga_log: SagaLogStore | str | None = None,
        relay_interval: float = 0.1,
        default_max_retries: int = DEFAULT_MAX_RETRIES,
        default_timeout: float | None = DEFAULT_TIMEOUT,
        delivery_lease: float | None = None,
        retry_backoff_base: float = DEFAULT_RETRY_BACKOFF_BASE,
        compensation_backoff_base: float | None = None,
        retry_max_delay: float | None = None,
        listeners: Iterable[SagaListener] = (),
        listener_timeout: float | None = DEFAULT_LISTENER_TIMEOUT,
        tenant_registry: TenantRegistry | None = None,
        service: str | None = None,
    ) -> None:
        # Refused here, before anything is built (#731).
        _checks.number("deadline_poll_interval", deadline_poll_interval)
        _checks.number("deadline_lease", deadline_lease)
        _checks.number("relay_interval", relay_interval)
        _checks.number("listener_timeout", listener_timeout, optional=True)
        _checks.instance("deadline_policy", deadline_policy, DeadlinePolicy, optional=True)
        self._deadline_policy = deadline_policy
        #: The blueprint its participants are checked against (#757), or ``None``.
        self.choreography, self._completion_events = _roles.completion_events(
            choreography, completion_events
        )
        retries = (default_max_retries, default_timeout, retry_backoff_base, delivery_lease)
        defaults = RetryDefaults(*retries, compensation_backoff_base, retry_max_delay)
        self._bus = bus
        self._tenancy = Tenancy(tenant_registry)
        self._listeners = Listeners(listeners, listener_timeout)
        #: The engine's listeners; add to it before registering participants.
        self.listeners: list[SagaListener] = self._listeners.items
        self._owned = Owned()  # built here from URLs: stop() closes them (#767)
        self._state = (
            self._owned.add(create_participant_state(state)) if isinstance(state, str) else state
        )
        self.relay: ChoreographyRelay | None = None
        if saga_log is not None:  # ADR-041: state and atomic publishing on the log
            if isinstance(saga_log, str):
                from sagaz.core.storage.saga_log import create_saga_log_store

                saga_log = self._owned.add(create_saga_log_store(saga_log))
            from sagaz.choreography.state.unified import UnifiedParticipantState

            self._state = UnifiedParticipantState(saga_log)
            self.relay = ChoreographyRelay(
                saga_log.outbox_storage(), bus, poll_interval=relay_interval
            )
        self._dispatcher = Dispatcher(
            bus.publish,
            self._completion_events,
            defaults,
            self._tenancy,
            act_after_completion=act_after_completion,
            shared_deadlines=shared_deadlines,
        )
        #: Late completions the participants hold until the owner compensates (#817).
        self.holds = self._dispatcher.holds = Holds(late_completion_hold, deadline_poll_interval)
        self._sagas: dict[str, ChoreographedSaga] = {}
        self.identity = Identity(bus, service, lambda: self._sagas.values())
        self._running = False
        # Tracks dispatch closures created per saga so they can be properly unsubscribed.
        self._closures: dict[str, dict[str, HandlerT]] = {}
        self.deadlines = DeadlineWatcher(
            bus.publish,
            lambda: self._sagas.values(),
            poll_interval=deadline_poll_interval,
            lease=deadline_lease,
        )
        self._dispatcher.deadline_lease = self.deadlines.lease  # late events claim too (#749)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Mark the engine as running (enables event dispatch)."""
        self._running = True
        if self._state is not None:  # deadlines may outlive a restart
            self.deadlines.start()
        if self.relay is not None:
            await self.relay.start()
        await self.identity.start()
        for saga in self._sagas.values():  # set-ups a pivot cannot rely on (#571)
            if (why := fragile(saga, durable=self._state is not None)) is not None:
                logger.warning(why)
        logger.info("ChoreographyEngine started with %d saga(s)", len(self._sagas))

    async def stop(self) -> None:
        """Deregister all sagas and shut down the engine.

        The pollers stop first, then the relay, then what the engine built from a
        URL (participant state, saga log) is closed (#767). Safe to call twice.
        """
        await self.deadlines.stop()
        await self.holds.stop()
        await self.identity.stop()
        if self.relay is not None:
            await self.relay.close()
        for saga in list(self._sagas.values()):
            self._deregister(saga)
        self._sagas.clear()
        self._running = False
        await self._owned.close()
        logger.info("ChoreographyEngine stopped")

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def register(self, saga: ChoreographedSaga) -> None:
        """
        Register *saga* and subscribe its handlers to the bus.

        Parameters
        ----------
        saga:
            A ``ChoreographedSaga`` with handlers (``@on_event``, ``@on_all``).

        Raises:
            SagaDefinitionError: *saga* plays no role of ``choreography=``, or differs
                from it; or its recovery handlers or joins need what its state lacks.
        """
        _roles.bind(self.choreography, saga)  # with a blueprint: plays its role (#757)
        if saga._recovers:  # its stops are kept in the state it will use (#665)
            require_recovery(self._state or saga._state, saga.name)
        _joins.require(self._state or saga._state, saga)  # and its joins' contributions
        if saga.saga_id in self._sagas:
            logger.warning("Saga %r is already registered; replacing.", saga.saga_id)
            self._deregister(self._sagas[saga.saga_id])
        # One name, one participant (#571); the instance being replaced does not count.
        claim(saga, [s for s in self._sagas.values() if s.saga_id != saga.saga_id])

        self._sagas[saga.saga_id] = saga
        saga._publish = self._bus.publish
        saga._watch_deadlines = self._watch_deadlines
        saga._listeners = self._listeners
        saga._tenancy = self._tenancy
        saga._deadline_scope.engine = self._deadline_policy
        saga._undo_defaults = self._dispatcher.undo_defaults
        saga._waits.max_delay = self._dispatcher.max_delay
        if self._state is not None:
            saga._state = self._state

        for event_type in self._subscriptions(saga):
            # Capture saga via default arg to avoid closure-over-loop-variable.
            async def _dispatch(event: Event, _saga: ChoreographedSaga = saga) -> None:
                await self._dispatcher.dispatch(_saga, event)

            # Store the closure so _deregister() can later call bus.unsubscribe().
            self._closures.setdefault(saga.saga_id, {})[event_type] = _dispatch
            self._bus.subscribe(event_type, _dispatch)

        logger.debug("Registered saga %r (%s)", saga.saga_id, saga.name)

    def _watch_deadlines(self) -> None:
        """A participant set a deadline: poll for expiry while the engine runs."""
        if self._running:
            self.deadlines.start()

    def _subscriptions(self, saga: ChoreographedSaga) -> list[str]:
        """Event types to route to *saga*: its handlers, compensation, and completion.

        Every participant receives ``COMPENSATE`` (and reports, even with nothing to
        undo) so a tracker can tell when a failed transaction is fully compensated.
        """
        # Completion events also clear the deadline of the participant that began the
        # transaction, so every participant receives them, as it does the control events
        # (SUBSCRIBED): compensation, pivots (#571), stops and their answers (#665).
        types = [*saga._handlers, *SUBSCRIBED, *sorted(self._completion_events)]
        return list(dict.fromkeys(types))

    def _deregister(self, saga: ChoreographedSaga) -> None:
        """Unsubscribe the saga's dispatch closures from the bus."""
        closures = self._closures.pop(saga.saga_id, {})
        for event_type, closure in closures.items():
            self._bus.unsubscribe(event_type, closure)
        logger.debug("Deregistered saga %r", saga.saga_id)

    def unregister(self, saga_id: str) -> None:
        """Remove a saga from the engine by its *saga_id*."""
        saga = self._sagas.pop(saga_id, None)
        if saga:
            self._deregister(saga)

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def registered_sagas(self) -> list[ChoreographedSaga]:
        """List of all currently registered sagas."""
        return list(self._sagas.values())

    def to_mermaid(self, direction: str = "LR", show_compensation: bool = True) -> str:
        """A Mermaid flowchart of the registered participants and their events (#565).

        Each participant is drawn with the event types it handles (marked
        ``compensable`` when it can undo them) and, for handlers that declared
        ``emits=``, the events they publish. Completion events are final nodes. See
        :func:`sagaz.choreography.choreography_mermaid`."""
        from sagaz.choreography._diagram import choreography_mermaid

        return choreography_mermaid(
            self._sagas.values(),
            completion_events=self._completion_events,
            direction=direction,
            show_compensation=show_compensation,
        )

    def to_mermaid_markdown(self, direction: str = "LR", show_compensation: bool = True) -> str:
        """:meth:`to_mermaid`, in a fenced ``mermaid`` block."""
        return f"```mermaid\n{self.to_mermaid(direction, show_compensation)}\n```"

    @property
    def is_running(self) -> bool:
        return self._running

    def get_saga(self, saga_id: str) -> ChoreographedSaga | None:
        """Return the registered saga with *saga_id*, or *None*."""
        return self._sagas.get(saga_id)
