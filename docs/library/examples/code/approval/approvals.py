"""approvals: keeps the requests, and publishes the one answer each gets.

No handler runs while an order waits: this service stored the request in a table of its
own, and the participants' saga logs have the deadline. A person (or a provider's
webhook) answers with ``POST /approvals/{reference}``, minutes or days later.
"""

import json
import os
import sqlite3
from datetime import UTC, datetime

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from protocol import APPROVAL, bus, saga_log
from sagaz.choreography import ChoreographedSaga, ChoreographyEngine, Event, compensate, on_event
from sagaz.integrations.fastapi import choreography_lifespan

ALLOWED = {"ana", "bob", "bank"}


class Answer(BaseModel):
    approved: bool
    by: str
    why: str = ""


class Approvals(ChoreographedSaga):
    def __init__(self, path: str) -> None:
        super().__init__(name="approvals")
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS requests (reference TEXT PRIMARY KEY, request TEXT,"
            " answer TEXT, closed INTEGER DEFAULT 0)"
        )

    @on_event("approval.requested")
    async def store(self, event: Event) -> None:
        # The whole event, not only its data: the answer continues it (see answer()).
        # `reference` is what the answer will come with: here the order, for a webhook
        # the id the provider gave.
        self.db.execute(
            "INSERT OR IGNORE INTO requests (reference, request) VALUES (?, ?)",
            (event.data.get("provider_id", event.saga_id), json.dumps(event.to_dict())),
        )

    @compensate("approval.requested")
    async def close(self, event: Event) -> None:
        self.db.execute(
            "UPDATE requests SET closed = 1 WHERE reference = ?",
            (event.data.get("provider_id", event.saga_id),),
        )


approvals = Approvals(os.getenv("REQUESTS_DB", "requests.db"))
events = bus("approvals")
engine = ChoreographyEngine(
    events,
    choreography=APPROVAL,
    saga_log=saga_log("approvals"),
    service="approvals",
    deadline_poll_interval=0.2,
)
engine.register(approvals)
app = FastAPI(title="approvals", lifespan=choreography_lifespan(engine, bus=events))


@app.get("/approvals/{reference}")
async def request(reference: str) -> dict[str, str]:
    """Whether a request waits for its answer: what a page listing them would show."""
    row = approvals.db.execute(
        "SELECT answer, closed FROM requests WHERE reference = ?", (reference,)
    ).fetchone()
    if row is None:
        raise HTTPException(404, "unknown request")
    answer, closed = row
    return {"state": "closed" if closed else "answered" if answer else "waiting"}


@app.post("/approvals/{reference}")
async def answer(reference: str, answer: Answer) -> dict[str, str]:
    """Record and publish an answer; say what became of it."""
    if answer.by not in ALLOWED:
        raise HTTPException(403, f"{answer.by} may not answer")
    row = approvals.db.execute(
        "SELECT request FROM requests WHERE reference = ?", (reference,)
    ).fetchone()
    if row is None:  # a webhook gets an error, and calls again later
        raise HTTPException(404, "unknown request")
    data = {"by": answer.by, "why": answer.why, "at": datetime.now(UTC).isoformat()}
    kind = "order.approved" if answer.approved else "order.refused"
    request = Event.from_dict(json.loads(row[0]))
    event = Event(kind, data, source="approvals").caused_by(request)
    # One statement decides: of two answers at once, the first is recorded.
    approvals.db.execute(
        "UPDATE requests SET answer = ? WHERE reference = ? AND answer IS NULL AND closed = 0",
        (json.dumps(event.to_dict()), reference),
    )
    (stored,) = approvals.db.execute(
        "SELECT answer FROM requests WHERE reference = ?", (reference,)
    ).fetchone()
    if stored is None:
        raise HTTPException(409, "too late: the order was cancelled")
    recorded = Event.from_dict(json.loads(stored))
    # Published even if it is not new: a process that died right after recording it
    # did not publish it. The same event id again is dropped by the participants.
    await events.publish(recorded)
    return {"answer": f"{recorded.event_type} by {recorded.data['by']}"}
