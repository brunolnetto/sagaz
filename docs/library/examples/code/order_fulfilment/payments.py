"""payments: captures the payment, the point of no return of an order."""

from fastapi import FastAPI

from protocol import FULFILMENT, bus, saga_log
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, on_event
from sagaz.integrations.fastapi import choreography_lifespan


class Payments(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="payments")
        self.captured: dict[str, float] = {}

    @on_event("stock.reserved", pivot=True, max_retries=0, emits=["payment.captured"])
    async def capture(self, event: Event) -> None:
        if event.data["amount"] > 100:
            raise ValueError("card declined")
        self.captured[event.saga_id or ""] = event.data["amount"]
        await self.emit("payment.captured", event.data)


payments = Payments()
events = bus("payments")
engine = ChoreographyEngine(
    events, choreography=FULFILMENT, saga_log=saga_log("payments"), service="payments"
)
engine.register(payments)
app = FastAPI(title="payments", lifespan=choreography_lifespan(engine, bus=events))


@app.get("/payments")
async def captured() -> dict[str, float]:
    return payments.captured
