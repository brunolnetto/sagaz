"""The inventory service: reserves stock, and releases it when the checkout is undone."""

from fastapi import FastAPI

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, compensate, on_event
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus, saga_log


class Inventory(ChoreographedSaga):
    @on_event("order.created")
    async def reserve(self, event: Event):
        print("inventory: reserving", event.data["sku"], flush=True)
        await self.emit("stock.reserved", event.data)

    @compensate("order.created")
    async def release(self, event: Event):
        print("inventory: releasing", event.data["sku"], flush=True)


events = bus("inventory")
engine = ChoreographyEngine(events, choreography=CHECKOUT, saga_log=saga_log("inventory"))
engine.register(Inventory(name="inventory"))

app = FastAPI(lifespan=choreography_lifespan(engine, bus=events))
