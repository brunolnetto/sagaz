"""shipping: hands the parcel to a carrier."""

from fastapi import FastAPI

from protocol import FULFILMENT, bus, saga_log
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, on_event
from sagaz.integrations.fastapi import choreography_lifespan


class Shipping(ChoreographedSaga):
    @on_event("payment.captured", max_retries=1, emits=["order.shipped"])
    async def ship(self, event: Event) -> None:
        if event.data["address"] == "unknown":
            raise RuntimeError("no carrier serves this address")
        await self.emit("order.shipped", event.data)


events = bus("shipping")
engine = ChoreographyEngine(
    events, choreography=FULFILMENT, saga_log=saga_log("shipping"), service="shipping"
)
engine.register(Shipping(name="shipping"))
app = FastAPI(title="shipping", lifespan=choreography_lifespan(engine, bus=events))
