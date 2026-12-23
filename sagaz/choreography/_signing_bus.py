"""The bus an engine with ``signing=`` publishes through: it signs, then publishes (#726).

Subscriptions go to the bus it wraps; only publishing differs. Everything the engine
and its participants publish passes here last (``emit``, ``begin``, compensation
requests and reports, pivots, a deadline's compensation, the outbox relay), so an event
is signed once its envelope is final, with the key of its ``source``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sagaz.choreography.events import AbstractEventBus, Event, HandlerT

if TYPE_CHECKING:
    from sagaz.choreography.signing import Signing


class SigningBus(AbstractEventBus):
    """*bus*, publishing every event signed by *signing*."""

    def __init__(self, bus: AbstractEventBus, signing: Signing) -> None:
        self.bus, self.signing = bus, signing

    def subscribe(self, event_type: str, handler: HandlerT) -> None:
        self.bus.subscribe(event_type, handler)

    def unsubscribe(self, event_type: str, handler: HandlerT) -> None:
        self.bus.unsubscribe(event_type, handler)

    async def publish(self, event: Event) -> None:
        await self.bus.publish(self.signing.sign(event))

    async def start(self) -> None:
        await self.bus.start()

    async def stop(self) -> None:
        await self.bus.stop()

    @property
    def published(self) -> list[Event]:
        return self.bus.published

    def clear_history(self) -> None:
        self.bus.clear_history()
