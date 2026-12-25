"""The shipping service: sends what was reserved."""

from fastapi import FastAPI

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, on_event
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus, saga_log


class Shipping(ChoreographedSaga):
    @on_event("stock.reserved")
    async def ship(self, event: Event):
        print("shipping: sending", event.data["sku"], flush=True)
        await self.emit("order.shipped", event.data)


events = bus("shipping")
engine = ChoreographyEngine(events, choreography=CHECKOUT, saga_log=saga_log("shipping"))
engine.register(Shipping(name="shipping"))

app = FastAPI(lifespan=choreography_lifespan(engine, bus=events))
