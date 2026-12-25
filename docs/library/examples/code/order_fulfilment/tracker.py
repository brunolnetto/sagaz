"""tracker: follows every order on the bus, and tells its status over HTTP.

No participant sees a whole transaction; the tracker does. It keeps the statuses in
memory: a tracker's saga log holds the statuses of the transactions recorded on that
same log, and here each participant records on a log of its own.
"""

from collections import Counter

from fastapi import FastAPI, HTTPException

from protocol import FULFILMENT, bus
from sagaz import SagaListener
from sagaz.choreography import ChoreographyTracker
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
tracker = ChoreographyTracker(events, choreography=FULFILMENT, listeners=[outcomes])
app = FastAPI(title="tracker", lifespan=choreography_lifespan(bus=events, tracker=tracker))


@app.get("/transactions/{order_id}")
async def status(order_id: str) -> dict:
    found = await tracker.status(order_id)
    if found is None:
        raise HTTPException(404, f"no order {order_id} seen yet")
    return found.to_dict()


@app.get("/outcomes")
async def counted() -> dict[str, int]:
    return dict(sorted(outcomes.count.items()))
