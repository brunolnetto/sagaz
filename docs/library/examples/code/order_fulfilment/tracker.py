"""tracker: follows every order on the bus, and tells its status over HTTP.

No participant sees a whole transaction; the tracker does. Each participant records on
a log of its own, so the tracker keeps one too and records there every event it
observes (``records_events=True``): a restarted tracker still knows every order.
"""

from collections import Counter
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from protocol import FULFILMENT, bus, saga_log
from sagaz import SagaListener
from sagaz.choreography import ChoreographyTracker
from sagaz.core.storage.saga_log import create_saga_log_store
from sagaz.integrations.fastapi import choreography_lifespan


class Outcomes(SagaListener):
    """Counts how orders end. A tracker's listeners see whole transactions."""

    def __init__(self) -> None:
        self.count: Counter[str] = Counter()

    async def on_saga_complete(self, saga_name, saga_id, ctx) -> None:
        self.count["completed"] += 1

    async def on_saga_failed(self, saga_name, saga_id, ctx, error) -> None:
        self.count[ctx["status"]] += 1


outcomes = Outcomes()
events = bus("tracker")
log = create_saga_log_store(saga_log("tracker"))
tracker = ChoreographyTracker(
    events, choreography=FULFILMENT, saga_log=log, records_events=True, listeners=[outcomes]
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with choreography_lifespan(bus=events, tracker=tracker)(app):
        yield
    await log.close()


app = FastAPI(title="tracker", lifespan=lifespan)


@app.get("/transactions/{order_id}")
async def status(order_id: str) -> dict:
    found = await tracker.status(order_id)
    if found is None:
        raise HTTPException(404, f"no order {order_id} seen yet")
    return found.to_dict()


@app.get("/outcomes")
async def counted() -> dict[str, int]:
    return dict(sorted(outcomes.count.items()))
