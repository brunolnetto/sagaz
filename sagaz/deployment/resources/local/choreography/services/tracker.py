"""The tracker service: every transaction's status, over HTTP.

``uvicorn tracker:app`` runs it. It reads every event on the bus (consumer group
``tracker``) and serves ``GET /transactions/{correlation_id}``: completed, rolled back,
which participants took part, where it failed and who compensated.

With ``SAGA_LOG_URL`` the tracker keeps a saga log of its own (``records_events=True``):
it records every event it observes there, since each participant records on its own
log, so a restart keeps the statuses. Without it they are kept in memory.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from checkout import CHECKOUT, SAGA_LOG_URL, bus
from fastapi import FastAPI, HTTPException

from sagaz.choreography import ChoreographyTracker
from sagaz.core.storage.saga_log import create_saga_log_store
from sagaz.integrations.fastapi import choreography_lifespan

events = bus("tracker")
log = create_saga_log_store(SAGA_LOG_URL) if SAGA_LOG_URL else None
tracker = ChoreographyTracker(
    events, choreography=CHECKOUT, saga_log=log, records_events=log is not None
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with choreography_lifespan(bus=events, tracker=tracker)(app):
        yield
    if log is not None:
        await log.close()


app = FastAPI(title="tracker", lifespan=lifespan)


@app.get("/transactions/{correlation_id}")
async def transaction(correlation_id: str) -> dict[str, Any]:
    status = await tracker.status(correlation_id)
    if status is None:
        raise HTTPException(404, f"no transaction {correlation_id} seen")
    return status.to_dict()


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}
