"""orders: takes an order over HTTP, reserves the goods and asks for an approval."""

import logging

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from protocol import APPROVAL, bus, saga_log
from sagaz import SagaAlreadyExistsError
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, compensate, on_event
from sagaz.integrations.fastapi import choreography_lifespan

logger = logging.getLogger("uvicorn.error")


class Order(BaseModel):
    order_id: str
    deadline: float = 3600  # seconds to wait for the answer
    provider_id: str | None = None  # the id a payment provider's webhook will know


class Orders(ChoreographedSaga):
    @on_event("order.submitted", emits=["approval.requested"])
    async def reserve(self, event: Event) -> None:
        await self.emit("approval.requested", event.data)

    @compensate("order.submitted")
    async def release(self, event: Event) -> None:
        logger.info("released the goods of %s", event.saga_id)

    @on_event("order.refused", max_retries=0)
    async def refused(self, event: Event) -> None:
        # A failed handler asks every participant to compensate, at once.
        raise RuntimeError(f"refused by {event.data['by']}: {event.data['why']}")


orders = Orders(name="orders")
events = bus("orders")
engine = ChoreographyEngine(
    events,
    choreography=APPROVAL,
    saga_log=saga_log("orders"),
    service="orders",
    deadline_poll_interval=0.2,
)
engine.register(orders)
app = FastAPI(title="orders", lifespan=choreography_lifespan(engine, bus=events))


@app.post("/orders", status_code=202)
async def submit(order: Order) -> dict[str, str]:
    """Begin the order. Its first event is in the saga log's outbox: relay it at once."""
    data = {"provider_id": order.provider_id} if order.provider_id else {}
    try:
        await orders.begin(
            "order.submitted", data, correlation_id=order.order_id, deadline=order.deadline
        )
    except SagaAlreadyExistsError:
        raise HTTPException(409, f"order {order.order_id} was already submitted") from None
    await engine.relay.relay()
    return {"order_id": order.order_id}
