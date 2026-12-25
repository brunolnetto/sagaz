"""The inventory service, written without classes: a handler and its compensation."""

from fastapi import FastAPI

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus, saga_log


async def reserve(event, me):
    print("inventory: stock reserved", flush=True)
    await me.emit("stock.reserved")


async def release(event, me):
    print("inventory: stock released", flush=True)


events = bus("inventory")
engine = ChoreographyEngine(events, choreography=CHECKOUT, saga_log=saga_log("inventory"))
engine.register(
    ChoreographedSaga(name="inventory").on(
        "order.created", reserve, release, emits=["stock.reserved"]
    )
)

app = FastAPI(lifespan=choreography_lifespan(engine, bus=events))
