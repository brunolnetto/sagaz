"""The tracker service: watches every event and tells where each transaction is."""

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException

from sagaz.choreography import ChoreographyTracker
from sagaz.core.storage.saga_log import create_saga_log_store
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus, saga_log

events = bus("tracker")
# Its own log: it records every event it observes there, so a restart keeps the statuses.
log = create_saga_log_store(saga_log("tracker"))
tracker = ChoreographyTracker(events, choreography=CHECKOUT, saga_log=log, records_events=True)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with choreography_lifespan(tracker=tracker, bus=events)(app):
        yield
    await log.close()


app = FastAPI(lifespan=lifespan)


@app.get("/transactions/{correlation_id}")
async def transaction(correlation_id: str) -> dict:
    status = await tracker.status(correlation_id)
    if status is None:
        raise HTTPException(404, "not seen yet")
    return status.to_dict()
