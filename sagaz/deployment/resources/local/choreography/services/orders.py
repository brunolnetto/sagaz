"""The orders service, the initiator: ``POST /orders`` begins a checkout transaction.

``uvicorn orders:app`` runs it. It answers with the transaction's correlation id; the
tracker service reports how the transaction ends. The order's first event is recorded on
this service's saga log and leaves through its outbox (the engine's relay publishes it).
The service is a participant too: keep it running, as a transaction is rolled back only
once every participant, this one included, has reported its compensation.
"""

from __future__ import annotations

from checkout import CHECKOUT, SAGA_LOG_URL, bus
from fastapi import FastAPI
from pydantic import BaseModel

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine
from sagaz.integrations.fastapi import choreography_lifespan


class Order(BaseModel):
    order_id: str
    amount: int


orders = ChoreographedSaga(name="orders")
events = bus("orders")
engine = ChoreographyEngine(events, choreography=CHECKOUT, saga_log=SAGA_LOG_URL, service="orders")
engine.register(orders)
app = FastAPI(title="orders", lifespan=choreography_lifespan(engine, bus=events))


@app.post("/orders", status_code=202)
async def place(order: Order) -> dict[str, str | None]:
    """Begin the checkout of *order*; its outcome is the tracker's to report."""
    began = await orders.begin("order.created", order.model_dump())
    return {"correlation_id": began.saga_id}


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
