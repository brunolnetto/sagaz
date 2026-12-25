"""tracker: follows every order on the bus, and tells its status over HTTP.

It keeps the statuses in memory: a tracker's saga log holds the statuses of the
transactions recorded on that same log, and here each participant records on a log of
its own. A restarted tracker knows only the orders it sees from then on.
"""

from fastapi import FastAPI, HTTPException

from protocol import APPROVAL, bus
from sagaz.choreography import ChoreographyTracker
from sagaz.integrations.fastapi import choreography_lifespan

events = bus("tracker")
tracker = ChoreographyTracker(events, choreography=APPROVAL)
app = FastAPI(title="tracker", lifespan=choreography_lifespan(bus=events, tracker=tracker))


@app.get("/transactions/{order_id}")
async def status(order_id: str) -> dict:
    found = await tracker.status(order_id)
    if found is None:
        raise HTTPException(404, f"no order {order_id} seen yet")
    return found.to_dict()
