"""shipping: sends an approved order."""

import logging

from fastapi import FastAPI

from protocol import APPROVAL, bus, saga_log
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, on_event
from sagaz.integrations.fastapi import choreography_lifespan

logger = logging.getLogger("uvicorn.error")


class Shipping(ChoreographedSaga):
    @on_event("order.approved", emits=["order.shipped"])
    async def ship(self, event: Event) -> None:
        logger.info("sent %s, approved by %s", event.saga_id, event.data["by"])
        await self.emit("order.shipped", {})


events = bus("shipping")
engine = ChoreographyEngine(
    events,
    choreography=APPROVAL,
    saga_log=saga_log("shipping"),
    service="shipping",
    deadline_poll_interval=0.2,
)
engine.register(Shipping(name="shipping"))
app = FastAPI(title="shipping", lifespan=choreography_lifespan(engine, bus=events))
