"""
ChoreographyEngine — wires ChoreographedSagas to an EventBus.

The engine manages saga lifecycle: registering their event handlers with the
bus and tracking active saga instances.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

import sagaz.choreography._roles as _roles
import sagaz.core._checks as _checks
from sagaz.choreography._attempts import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_BASE,
    DEFAULT_TIMEOUT,
)
from sagaz.choreography._deadlines import DeadlineWatcher
from sagaz.choreography._dispatch import Dispatcher, RetryDefaults
from sagaz.choreography._engine_registration import EngineRegistration
from sagaz.choreography._engine_views import EngineViews
from sagaz.choreography._holds import DEFAULT_HOLD, Holds
from sagaz.choreography._identity import Identity
from sagaz.choreography._lateness import DeadlinePolicy
from sagaz.choreography._manifests import Manifests
from sagaz.choreography._observe import DEFAULT_LISTENER_TIMEOUT, Listeners
from sagaz.choreography._operating import Operator
from sagaz.choreography._owned import Owned
from sagaz.choreography._pivot import fragile
from sagaz.choreography._signing_bus import SigningBus
from sagaz.choreography._tenancy import Tenancy
from sagaz.choreography.events import AbstractEventBus, HandlerT
from sagaz.choreography.relay import ChoreographyRelay
from sagaz.choreography.saga import ChoreographedSaga
from sagaz.choreography.state import ParticipantState, create_participant_state
from sagaz.core.listeners._queue import (
    DEFAULT_LISTENER_DRAIN_TIMEOUT,
    DEFAULT_LISTENER_QUEUE_SIZE,
    INLINE,
    QUEUED,
    ListenerQueue,
    check_mode,
)

if TYPE_CHECKING:
    from sagaz.choreography.protocol import Choreography
    from sagaz.choreography.registry import ManifestRegistry
    from sagaz.choreography.signing import Signing
    from sagaz.core.listeners import SagaListener
    from sagaz.core.storage.saga_log import SagaLogStore
    from sagaz.core.tenant import TenantRegistry

logger = logging.getLogger(__name__)


class ChoreographyEngine(EngineRegistration, EngineViews, Operator):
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
        The choreography's completion events end a transaction successfully:
        participants then forget what they would have compensated, and the deadline is
        cleared. A participant does not act on a business event of a transaction it saw
        complete (#816): it is counted with ``outcome="after_completion"``. Without a
        choreography no event completes a transaction (``completion_events=`` went in
        3.0, #758).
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
        and handled deliveries: a ``ParticipantState`` or ``memory://``. A
        ``SagaLogParticipantState`` publishes through its log's outbox, as with
        *saga_log*, and the engine relays it.
        Default: each participant's own memory, lost on restart. For a durable
        state, shared by the replicas of a participant (#448), pass *saga_log*:
        3.0 removed the SQLite and PostgreSQL participant states, and their
        URLs raise ``ValueError``. A state given as an object belongs to the
        caller, who closes it (#767).
    saga_log:
        A ``SagaLogStore`` or URL (ADR-041): participant state lives on the
        saga log, and every published event is written to the log and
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
    listener_dispatch, listener_queue_size, listener_drain_timeout:
        ``"queued"`` makes the listener calls through a bounded queue, so a slow listener
        does not hold up a handler or a compensation (#851); default inline. The calls
        keep their order, are made once, and wait for room when the queue is full;
        ``stop()`` drains it for up to *listener_drain_timeout* seconds.
    service:
        The service this engine runs in, the same for all its replicas (#571). With it,
        the engine announces its participants on the bus when it starts, and reports
        (an error log, and ``engine.identity.conflicts``) a participant name that
        another service announced too. Without it nothing is announced.
    registry / instance:
        A ``ManifestRegistry`` (#752): with *choreography* and *service*, the engine
        publishes a manifest per participant when it starts, refreshes them every
        ``registry.heartbeat`` seconds, and withdraws them when it stops. *instance*
        names this process on the map (default: host, pid and a random suffix).
    signing:
        A ``Signing`` (#672): the engine signs what its participants publish with their
        keys, verifies what they receive before claiming it (``report`` or ``enforce``),
        and publishes their public keys in their manifests. See
        :mod:`sagaz.choreography.signing`.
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
        registry: ManifestRegistry | None = None,
        instance: str | None = None,
        signing: Signing | None = None,
        listener_dispatch: str = INLINE,
        listener_queue_size: int = DEFAULT_LISTENER_QUEUE_SIZE,
        listener_drain_timeout: float | None = DEFAULT_LISTENER_DRAIN_TIMEOUT,
    ) -> None:
        # Refused here, before anything is built (#731).
        _checks.number("deadline_poll_interval", deadline_poll_interval)
        _checks.number("deadline_lease", deadline_lease)
        _checks.number("relay_interval", relay_interval)
        _checks.number("listener_timeout", listener_timeout, optional=True)
        _checks.instance("deadline_policy", deadline_policy, DeadlinePolicy, optional=True)
        self._deadline_policy = deadline_policy
        #: The blueprint its participants are checked against (#757), or ``None``.
        self.choreography, self._completion_events = _roles.completion_events(choreography)
        retries = (default_max_retries, default_timeout, retry_backoff_base, delivery_lease)
        defaults = RetryDefaults(*retries, compensation_backoff_base, retry_max_delay)
        self._bus = bus
        #: What the engine publishes through: *bus*, signing with ``signing=`` (#726).
        self._publisher = bus if signing is None else SigningBus(bus, signing)
        self._tenancy = Tenancy(tenant_registry)
        queue = None
        if check_mode(listener_dispatch) == QUEUED:  # off the handlers' path (#851)
            queue = ListenerQueue("engine", listener_queue_size, listener_drain_timeout)
        self._listeners = Listeners(listeners, listener_timeout, queue)
        #: The engine's listeners; add to it before registering participants.
        self.listeners: list[SagaListener] = self._listeners.items
        self._owned = Owned()  # built here from URLs: stop() closes them (#767)
        self._state = (
            self._owned.add(create_participant_state(state)) if isinstance(state, str) else state
        )
        self.relay: ChoreographyRelay | None = None
        from sagaz.choreography.state.saga_log import SagaLogParticipantState

        if saga_log is None and isinstance(self._state, SagaLogParticipantState):
            saga_log = self._state.log  # it publishes to the log's outbox: relay it
        if saga_log is not None:  # ADR-041: state and atomic publishing on the log
            if isinstance(saga_log, str):
                from sagaz.core.storage.saga_log import create_saga_log_store

                saga_log = self._owned.add(create_saga_log_store(saga_log))
            if (
                not isinstance(self._state, SagaLogParticipantState)
                or self._state.log is not saga_log
            ):
                self._state = SagaLogParticipantState(saga_log)
            self.relay = ChoreographyRelay(
                saga_log.outbox_storage(), self._publisher, poll_interval=relay_interval
            )
        self._dispatcher = Dispatcher(
            self._publisher.publish,
            self._completion_events,
            defaults,
            self._tenancy,
            act_after_completion=act_after_completion,
            shared_deadlines=shared_deadlines,
        )
        #: Late completions the participants hold until the owner compensates (#817).
        self.holds = self._dispatcher.holds = Holds(late_completion_hold, deadline_poll_interval)
        self._sagas: dict[str, ChoreographedSaga] = {}
        self._dispatcher.signing = signing  # verified before a delivery is claimed (#727)
        self.identity = Identity(self._publisher, service, lambda: self._sagas.values())
        #: The manifests this engine publishes on ``registry=`` (#752).
        self.manifests = Manifests(
            registry, self.choreography, service, instance, lambda: self._sagas.values(), signing
        )
        self._running = False
        # Tracks dispatch closures created per saga so they can be properly unsubscribed.
        self._closures: dict[str, dict[str, HandlerT]] = {}
        self.deadlines = DeadlineWatcher(
            self._publisher.publish,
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
        await self.manifests.start()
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
        await self.manifests.stop()
        if self._listeners.queue is not None:
            await self._listeners.queue.stop()  # queued listener calls are made, or logged
        if self.relay is not None:
            await self.relay.close()
        for saga in list(self._sagas.values()):
            self._deregister(saga)
        self._sagas.clear()
        self._running = False
        await self._owned.close()
        logger.info("ChoreographyEngine stopped")

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def registered_sagas(self) -> list[ChoreographedSaga]:
        """List of all currently registered sagas."""
        return list(self._sagas.values())

    @property
    def is_running(self) -> bool:
        return self._running

    def get_saga(self, saga_id: str) -> ChoreographedSaga | None:
        """Return the registered saga with *saga_id*, or *None*."""
        return self._sagas.get(saga_id)
