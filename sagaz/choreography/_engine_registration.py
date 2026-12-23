"""Registering participants on a ``ChoreographyEngine``: binding, subscribing, wiring."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import sagaz.choreography._joins as _joins
import sagaz.choreography._roles as _roles
from sagaz.choreography._control import SUBSCRIBED
from sagaz.choreography._identity import claim
from sagaz.choreography.state._base import require_recovery

if TYPE_CHECKING:
    from sagaz.choreography._dispatch import Dispatcher
    from sagaz.choreography._lateness import DeadlinePolicy
    from sagaz.choreography._observe import Listeners
    from sagaz.choreography._tenancy import Tenancy
    from sagaz.choreography.events import AbstractEventBus, Event, HandlerT
    from sagaz.choreography.protocol import Choreography
    from sagaz.choreography.saga import ChoreographedSaga
    from sagaz.choreography.state import ParticipantState

logger = logging.getLogger("sagaz.choreography.engine")


class EngineRegistration:
    """``register()`` and ``unregister()`` of a ``ChoreographyEngine``."""

    choreography: Choreography | None
    _bus: AbstractEventBus
    _publisher: AbstractEventBus
    _closures: dict[str, dict[str, HandlerT]]
    _completion_events: frozenset[str]
    _deadline_policy: DeadlinePolicy | None
    _dispatcher: Dispatcher
    _listeners: Listeners
    _running: bool
    _sagas: dict[str, ChoreographedSaga]
    _state: ParticipantState | None
    _tenancy: Tenancy
    deadlines: Any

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
        saga._publish = self._publisher.publish  # signed with signing= (#726)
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
