"""The payments service: charges the order, and declines amounts over 100."""

from fastapi import FastAPI

from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, on_event
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus, saga_log


class Payments(ChoreographedSaga):
    @on_event("stock.reserved", max_retries=0)
    async def charge(self, event: Event):
        if event.data["amount"] > 100:
            print("payments: declining", event.data["amount"], flush=True)
            raise ValueError("card declined")
        print("payments: charging", event.data["amount"], flush=True)
        await self.emit("order.paid", event.data)


events = bus("payments")
engine = ChoreographyEngine(events, choreography=CHECKOUT, saga_log=saga_log("payments"))
engine.register(Payments(name="payments"))

app = FastAPI(lifespan=choreography_lifespan(engine, bus=events))
