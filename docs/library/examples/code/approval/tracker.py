"""tracker: follows every order on the bus, and tells its status over HTTP.

Each participant records on a log of its own, so the tracker keeps one too and records
there every event it observes (``records_events=True``): a restarted tracker still
knows every order.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from protocol import APPROVAL, bus, saga_log
from sagaz.choreography import ChoreographyTracker
from sagaz.core.storage.saga_log import create_saga_log_store
from sagaz.integrations.fastapi import choreography_lifespan

events = bus("tracker")
log = create_saga_log_store(saga_log("tracker"))
tracker = ChoreographyTracker(
    events, choreography=APPROVAL, saga_log=log, records_events=True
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
