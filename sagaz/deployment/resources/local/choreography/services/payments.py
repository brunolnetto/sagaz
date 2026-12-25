"""The payments service: charges on ``stock.reserved``, declines amounts over 100.

``uvicorn payments:app`` runs it. A declined charge fails the transaction: its engine asks
the participants that acted (inventory) to compensate, over the bus.
"""

from __future__ import annotations

import logging

from checkout import CHECKOUT, SAGA_LOG_URL, bus
from fastapi import FastAPI

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, on_event
from sagaz.integrations.fastapi import choreography_lifespan

logger = logging.getLogger("uvicorn.error")

#: Payments declines larger amounts.
LIMIT = 100


class Payments(ChoreographedSaga):
    @on_event("stock.reserved", max_retries=0)
    async def charge(self, event: Event) -> None:
        if event.data["amount"] > LIMIT:
            msg = f"card declined for {event.data['order_id']}"
            raise ValueError(msg)
        logger.info("payments: charged %s", event.data["order_id"])
        await self.emit("payment.charged", event.data)


events = bus("payments")
engine = ChoreographyEngine(
    events, choreography=CHECKOUT, saga_log=SAGA_LOG_URL, service="payments"
)
engine.register(Payments(name="payments"))
app = FastAPI(title="payments", lifespan=choreography_lifespan(engine, bus=events))


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
