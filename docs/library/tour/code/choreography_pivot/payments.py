"""The payments service: a charge cannot be taken back, so its handler is a pivot."""

from fastapi import FastAPI

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus, saga_log


async def charge(event, me):
    print("payments: card charged", flush=True)
    await me.emit("payment.captured")


events = bus("payments")
engine = ChoreographyEngine(events, choreography=CHECKOUT, saga_log=saga_log("payments"))
engine.register(
    # A payment cannot be taken back: what led to it stays done.
    ChoreographedSaga(name="payments").on(
        "stock.reserved", charge, pivot=True, emits=["payment.captured"]
    )
)

app = FastAPI(lifespan=choreography_lifespan(engine, bus=events))
