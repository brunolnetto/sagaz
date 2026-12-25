"""The orders service: POST /orders starts a checkout; GET /orders/{id} tells where it is."""

from fastapi import FastAPI
from pydantic import BaseModel

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, on_event
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus, saga_log

STATUS: dict[str, str] = {}  # order id -> where it is; a real service keeps it in a table


class Order(BaseModel):
    order_id: str
    sku: str


class Orders(ChoreographedSaga):
    @on_event("order.shipped")
    async def confirm(self, event: Event):
        print("orders: order", event.data["order_id"], "is on its way", flush=True)
        STATUS[event.data["order_id"]] = "shipped"


events = bus("orders")
engine = ChoreographyEngine(events, choreography=CHECKOUT, saga_log=saga_log("orders"))
orders = Orders(name="orders")
engine.register(orders)

app = FastAPI(lifespan=choreography_lifespan(engine, bus=events))


@app.post("/orders", status_code=202)
async def place(order: Order) -> dict[str, str]:
    STATUS[order.order_id] = "placed"
    await orders.begin("order.created", order.model_dump())
    return {"order_id": order.order_id, "status": "placed"}


@app.get("/orders/{order_id}")
async def where(order_id: str) -> dict[str, str]:
    return {"order_id": order_id, "status": STATUS.get(order_id, "unknown")}
