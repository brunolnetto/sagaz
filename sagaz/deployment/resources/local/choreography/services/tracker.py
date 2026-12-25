"""The tracker service: every transaction's status, over HTTP.

``uvicorn tracker:app`` runs it. It reads every event on the bus (consumer group
``tracker``) and serves ``GET /transactions/{correlation_id}``: completed, rolled back,
which participants took part, where it failed and who compensated.

The statuses are kept in memory: a restart forgets them. A tracker on a saga log of its
own would not do: on a log, the tracker folds the entries the participants record there,
and here each participant records on its own log.
"""

from __future__ import annotations

from typing import Any

from checkout import CHECKOUT, bus
from fastapi import FastAPI, HTTPException

from sagaz.choreography import ChoreographyTracker
from sagaz.integrations.fastapi import choreography_lifespan

events = bus("tracker")
tracker = ChoreographyTracker(events, choreography=CHECKOUT)
app = FastAPI(title="tracker", lifespan=choreography_lifespan(bus=events, tracker=tracker))


@app.get("/transactions/{correlation_id}")
async def transaction(correlation_id: str) -> dict[str, Any]:
    status = await tracker.status(correlation_id)
    if status is None:
        raise HTTPException(404, f"no transaction {correlation_id} seen")
    return status.to_dict()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
