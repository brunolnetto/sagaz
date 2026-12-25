"""The tracker service: watches every event and tells where each transaction is."""

from fastapi import FastAPI, HTTPException

from sagaz.choreography import ChoreographyTracker
from sagaz.integrations.fastapi import choreography_lifespan

from checkout import CHECKOUT, bus

events = bus("tracker")
# In memory: the participants record on their own logs, so there is none to project.
tracker = ChoreographyTracker(events, choreography=CHECKOUT)

app = FastAPI(lifespan=choreography_lifespan(tracker=tracker, bus=events))


@app.get("/transactions/{correlation_id}")
async def transaction(correlation_id: str) -> dict:
    status = await tracker.status(correlation_id)
    if status is None:
        raise HTTPException(404, "not seen yet")
    return status.to_dict()
