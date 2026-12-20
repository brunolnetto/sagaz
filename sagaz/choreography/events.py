"""
Event and EventBus for saga choreography.

``Event`` is a lightweight, immutable message.
``AbstractEventBus`` is the shared protocol every transport backend implements.
``EventBus`` is an in-process pub/sub bus that directly awaits handlers.
Distributed transports (Redis Streams, Kafka, RabbitMQ) live in
``sagaz.choreography.buses`` and all extend ``AbstractEventBus``.

``Event`` and ``AbstractEventBus`` are defined in ``sagaz.core._bus``, so that
``sagaz.core`` can use them without importing this package (#776); import them from
here.
"""

from __future__ import annotations

import logging
from collections import defaultdict

from sagaz.core._bus import AbstractEventBus, Event, HandlerT

logger = logging.getLogger(__name__)

#: Published by the engine when a participant's handler fails; every participant
#: then undoes what it did in that transaction (``@compensate``).
COMPENSATE = "choreography.compensate"
#: Published by each participant once it has run its compensations.
COMPENSATED = "choreography.compensated"
#: Published by a participant whose pivot handler completed: every participant then
#: keeps what it had done in that transaction, whatever fails later (#571).
PIVOTED = "choreography.pivoted"
#: Published by a participant that stopped for forward recovery: its handler failed after a
#: pivot and waits for a person, so nothing is compensated (#665, ADR-045).
STOPPED = "choreography.stopped"
#: An operator's requests (#907): run the handler of one stop again, or skip it; or end the
#: whole transaction, answering every open stop, without running anything.
RESUME, RESOLVE = "choreography.resume", "choreography.resolve"
#: What a person may publish with no cause: none of these starts a transaction.
ASKED = (COMPENSATE, RESUME, RESOLVE)
#: The facts: the stopped participant answered a stop with one of them.
RESUMED, RESOLVED = "choreography.resumed", "choreography.resolved"
#: The stopped participant did not carry a request out: it lost, or cannot be done.
RECOVERY_REFUSED = "choreography.recovery_refused"
#: Published by an engine with ``service=`` for each of its participants when it starts:
#: another service that claims the same name reports it (#571).
PARTICIPANT = "choreography.participant"


class EventBus(AbstractEventBus):
    """
    In-process publish/subscribe event bus.

    Handlers registered for an event type are awaited when an event of
    that type is published.  Wildcard ``"*"`` handlers receive all events.

    This bus is **not** thread-safe by design; use it within a single
    asyncio event loop.  For multi-process / distributed use, front it with a
    Kafka or RabbitMQ adapter.
    """

    def __init__(self) -> None:
        self._handlers: dict[str, list[HandlerT]] = defaultdict(list)
        self._published: list[Event] = []

    # ------------------------------------------------------------------
    # Subscription
    # ------------------------------------------------------------------

    def subscribe(self, event_type: str, handler: HandlerT) -> None:
        """
        Register *handler* for *event_type*.

        Parameters
        ----------
        event_type:
            Exact event type string or ``"*"`` for all events.
        handler:
            Async callable ``(Event) -> None``.
        """
        self._handlers[event_type].append(handler)
        logger.debug("Subscribed %s to %r", handler, event_type)

    def unsubscribe(self, event_type: str, handler: HandlerT) -> None:
        """Remove *handler* from *event_type* subscribers."""
        try:
            self._handlers[event_type].remove(handler)
        except ValueError:
            pass  # handler was not registered — silent no-op

    # ------------------------------------------------------------------
    # Publishing
    # ------------------------------------------------------------------

    async def publish(self, event: Event) -> None:
        """
        Publish *event* to all registered handlers (specific + wildcard).

        All handlers are awaited sequentially.  Errors in individual handlers
        are logged but do not prevent other handlers from running.

        Wildcard (``"*"``) subscribers run first. Handlers publish their follow-on
        events from inside this call, so an observer such as the
        ``ChoreographyTracker`` sees each event before its effects, in causal order
        (#563).
        """
        self._published.append(event)
        handlers = list(self._handlers.get("*", []))
        handlers += list(self._handlers.get(event.event_type, []))

        for handler in handlers:
            try:
                await handler(event)
            except Exception:
                logger.exception("Handler %s raised on event %r", handler, event.event_type)

    # ------------------------------------------------------------------
    # Introspection
    # ------------------------------------------------------------------

    @property
    def published(self) -> list[Event]:
        """All events published since construction (for testing / debugging)."""
        return list(self._published)

    def clear_history(self) -> None:
        """Discard the recorded publish history."""
        self._published.clear()

    def handler_count(self, event_type: str) -> int:
        """Return the number of handlers registered for *event_type*."""
        return len(self._handlers.get(event_type, []))
