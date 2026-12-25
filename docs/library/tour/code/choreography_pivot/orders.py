"""The orders service: POST /orders begins a checkout and returns its correlation id."""

from fastapi import FastAPI
from pydantic import BaseModel

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus, saga_log


class Order(BaseModel):
    order_id: str
    sku: str
    amount: int


events = bus("orders")
engine = ChoreographyEngine(events, choreography=CHECKOUT, saga_log=saga_log("orders"))
orders = ChoreographedSaga(name="orders")  # it only begins transactions
engine.register(orders)

app = FastAPI(lifespan=choreography_lifespan(engine, bus=events))


@app.post("/orders", status_code=202)
async def place(order: Order) -> dict[str, str]:
    event = await orders.begin("order.created", order.model_dump())
    return {"correlation_id": event.saga_id or ""}
