"""orders: takes an order over HTTP and begins its transaction (the initiator)."""

from uuid import uuid4

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from protocol import FULFILMENT, bus, saga_log
from sagaz import SagaAlreadyExistsError
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine
from sagaz.integrations.fastapi import choreography_lifespan


class Order(BaseModel):
    order_id: str | None = None
    sku: str
    amount: float
    address: str


orders = ChoreographedSaga(name="orders")
events = bus("orders")
engine = ChoreographyEngine(
    events, choreography=FULFILMENT, saga_log=saga_log("orders"), service="orders"
)
engine.register(orders)
app = FastAPI(title="orders", lifespan=choreography_lifespan(engine, bus=events))


@app.post("/orders", status_code=202)
async def place(order: Order) -> dict[str, str]:
    """Begin the order; the other services take it from there. 202: it is not done yet."""
    order_id = order.order_id or uuid4().hex
    try:
        await orders.begin("order.created", order.model_dump(), correlation_id=order_id)
    except SagaAlreadyExistsError:
        raise HTTPException(409, f"order {order_id} was already placed") from None
    return {"order_id": order_id}
