"""The inventory service: reserves stock on ``order.created``, releases it on compensation.

``uvicorn inventory:app`` runs it. Its engine starts and stops with the app, consumes the
bus as the consumer group ``inventory`` and keeps what it did on its own saga log
(``SAGA_LOG_URL``): when payments declines, it finds there the reservation to release.
"""

from __future__ import annotations

import logging

from checkout import CHECKOUT, SAGA_LOG_URL, bus
from fastapi import FastAPI

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, compensate, on_event
from sagaz.integrations.fastapi import choreography_lifespan

logger = logging.getLogger("uvicorn.error")


class Inventory(ChoreographedSaga):
    @on_event("order.created")
    async def reserve(self, event: Event) -> None:
        logger.info("inventory: reserving stock for %s", event.data["order_id"])
        await self.emit("stock.reserved", event.data)

    @compensate("order.created")
    async def release(self, event: Event) -> None:
        logger.info("inventory: releasing stock of %s", event.data["order_id"])


events = bus("inventory")
engine = ChoreographyEngine(
    events, choreography=CHECKOUT, saga_log=SAGA_LOG_URL, service="inventory"
)
engine.register(Inventory(name="inventory"))
app = FastAPI(title="inventory", lifespan=choreography_lifespan(engine, bus=events))


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
