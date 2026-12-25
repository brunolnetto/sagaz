"""The shipping service: it finds no carrier, after the card was charged."""

from fastapi import FastAPI

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus, saga_log


async def ship(event, me):
    print("shipping: no carrier", flush=True)
    raise RuntimeError("no carrier")


events = bus("shipping")
engine = ChoreographyEngine(events, choreography=CHECKOUT, saga_log=saga_log("shipping"))
engine.register(
    ChoreographedSaga(name="shipping").on(
        "payment.captured", ship, max_retries=0, emits=["order.shipped"]
    )
)

app = FastAPI(lifespan=choreography_lifespan(engine, bus=events))
