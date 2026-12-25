"""inventory: reserves stock, and releases it if the order is undone."""

import logging

from fastapi import FastAPI

from protocol import FULFILMENT, bus, saga_log
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, compensate, on_event
from sagaz.integrations.fastapi import choreography_lifespan

logger = logging.getLogger("uvicorn.error")


class Inventory(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="inventory")
        self.stock = {"book": 5, "lamp": 1}  # in memory, to keep the example short

    @on_event("order.created", emits=["stock.reserved"])
    async def reserve(self, event: Event) -> None:
        sku = event.data["sku"]
        if self.stock[sku] < 1:
            raise RuntimeError(f"{sku} is out of stock")
        self.stock[sku] -= 1
        await self.emit("stock.reserved", event.data)

    @compensate("order.created")
    async def release(self, event: Event) -> None:
        self.stock[event.data["sku"]] += 1
        logger.info("released the %s of %s", event.data["sku"], event.saga_id)


inventory = Inventory()
events = bus("inventory")
engine = ChoreographyEngine(
    events, choreography=FULFILMENT, saga_log=saga_log("inventory"), service="inventory"
)
engine.register(inventory)
app = FastAPI(title="inventory", lifespan=choreography_lifespan(engine, bus=events))


@app.get("/stock")
async def stock() -> dict[str, int]:
    return inventory.stock
