"""An order that waits for a person, or for a webhook, as a choreography.

    orders ──approval.requested──▶ approvals  (a person answers, minutes or days later)
                                   approvals ──order.approved──▶ shipping
                                   approvals ──order.refused───▶ orders, which undoes it

No handler runs while the order waits: the approval service stored the request, and the
participants' state has the deadline. Both are in SQLite, so the process may stop meanwhile.
"""

import asyncio
import json
import logging
import sqlite3
import tempfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from sagaz.choreography import (
    ChoreographedSaga,
    ChoreographyEngine,
    ChoreographyTracker,
    Event,
    EventBus,
    compensate,
    on_event,
)
from sagaz.choreography.protocol import Choreography, Role
from sagaz.choreography.relay import ChoreographyRelay
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore

logging.disable(logging.ERROR)  # the engine logs each failure; this example prints its own

# The protocol: the answers are the approval service's own initiative, not a handler's.
APPROVAL = Choreography(
    "approval",
    roles={
        "orders": Role(
            emits={"order.submitted"},
            handles={"order.submitted": {"approval.requested"}, "order.refused": set()},
            compensates={"order.submitted"},
        ),
        "approvals": Role(
            emits={"order.approved", "order.refused"},
            handles={"approval.requested": set()},
            compensates={"approval.requested"},
        ),
        "shipping": Role(handles={"order.approved": {"order.shipped"}}),
    },
    completion_events={"order.shipped"},
)
ALLOWED = {"ana", "bob", "bank"}


class Orders(ChoreographedSaga):
    """Reserves the goods, and asks for an approval."""

    def __init__(self) -> None:
        super().__init__(name="orders")
        self.relay: ChoreographyRelay | None = None

    async def submit(self, order_id: str, data: dict | None = None, deadline: float = 3600) -> None:
        """Begin an order. Its events are in the saga log's outbox: the relay publishes them."""
        await self.begin("order.submitted", data or {}, correlation_id=order_id, deadline=deadline)
        if self.relay is not None:
            await self.relay.relay()

    @on_event("order.submitted", emits=["approval.requested"])
    async def reserve(self, event: Event) -> None:
        await self.emit("approval.requested", event.data)

    @compensate("order.submitted")
    async def release(self, event: Event) -> None:
        print(f"  orders: released the goods of {event.saga_id}")

    @on_event("order.refused", max_retries=0)
    async def refused(self, event: Event) -> None:
        # A failed handler asks every participant to compensate, at once.
        raise RuntimeError(f"refused by {event.data['by']}: {event.data['why']}")


class Shipping(ChoreographedSaga):
    def __init__(self) -> None:
        super().__init__(name="shipping")

    @on_event("order.approved", emits=["order.shipped"])
    async def ship(self, event: Event) -> None:
        print(f"  shipping: sent {event.saga_id}, approved by {event.data['by']}")
        await self.emit("order.shipped", {})


class Approvals(ChoreographedSaga):
    """Keeps the requests, and publishes the one answer each gets."""

    def __init__(self, path: Path, bus: EventBus) -> None:
        super().__init__(name="approvals")
        self.bus = bus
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

    async def answer(self, reference: str, *, approved: bool, by: str, why: str = "") -> str:
        """Record and publish an answer; say what became of it."""
        if by not in ALLOWED:
            return f"{by} may not answer"
        row = self.db.execute(
            "SELECT request FROM requests WHERE reference = ?", (reference,)
        ).fetchone()
        if row is None:
            return "unknown request"
        data = {"by": by, "why": why, "at": datetime.now(UTC).isoformat()}
        kind = "order.approved" if approved else "order.refused"
        request = Event.from_dict(json.loads(row[0]))
        event = Event(kind, data, source=self.name).caused_by(request)
        # One statement decides: of two answers at once, the first is recorded.
        self.db.execute(
            "UPDATE requests SET answer = ? WHERE reference = ? AND answer IS NULL AND closed = 0",
            (json.dumps(event.to_dict()), reference),
        )
        (stored,) = self.db.execute(
            "SELECT answer FROM requests WHERE reference = ?", (reference,)
        ).fetchone()
        if stored is None:
            return "too late: the order was cancelled"
        recorded = Event.from_dict(json.loads(stored))
        # Published even if it is not new: a process that died right after recording it
        # did not publish it. The same event id again is dropped by the participants.
        await self.bus.publish(recorded)
        return f"{recorded.event_type} by {recorded.data['by']}"


@asynccontextmanager
async def service(folder: Path):
    """The services, as one process runs them; everything that must last is in *folder*."""
    bus = EventBus()
    log = SQLiteSagaLogStore(str(folder / "saga-log.db"))
    engine = ChoreographyEngine(
        bus, choreography=APPROVAL, saga_log=log, deadline_poll_interval=0.05, relay_interval=0.02
    )
    orders, approvals = Orders(), Approvals(folder / "approvals.db", bus)
    for participant in (orders, approvals, Shipping()):
        engine.register(participant)
    orders.relay = engine.relay
    tracker = ChoreographyTracker(bus, saga_log=log, choreography=APPROVAL)
    await engine.start()
    await tracker.start()
    yield orders, approvals, tracker
    await tracker.stop()
    await engine.stop()
    await log.close()
    approvals.db.close()


async def ended(tracker: ChoreographyTracker, order_id: str) -> str:
    while True:
        status = await tracker.status(order_id)
        # Undone once `approvals` closed the request too: it only listens, so the tracker
        # does not wait for it.
        undone = status.status == "rolled_back" and "approvals" in status.compensated_by
        if undone or status.status == "completed":
            return status.status
        await asyncio.sleep(0.02)


async def main(folder: Path) -> None:
    async with service(folder) as (orders, _, tracker):
        await orders.submit("o-1")
        await orders.submit("o-2")
        await orders.submit("o-3", {"provider_id": "req_77"})
        print("o-1 waits:", (await tracker.status("o-1")).status)
    print("the process stops, and starts again")

    async with service(folder) as (orders, approvals, tracker):
        print("o-1, approved:")
        print("  eve:", await approvals.answer("o-1", approved=True, by="eve"))
        print("  ana:", await approvals.answer("o-1", approved=True, by="ana"))
        print("  ana again:", await approvals.answer("o-1", approved=True, by="ana"))
        print("  bob refuses:", await approvals.answer("o-1", approved=False, by="bob"))
        print("  ->", await ended(tracker, "o-1"))

        print("o-2, refused:")
        await approvals.answer("o-2", approved=False, by="bob", why="over budget")
        print("  ->", await ended(tracker, "o-2"))

        print("o-3, answered by a webhook that knows only req_77:")
        await approvals.answer("req_77", approved=True, by="bank")
        print("  ->", await ended(tracker, "o-3"))

        print("o-4, no answer before its deadline:")
        await orders.submit("o-4", deadline=0.2)
        print("  ->", await ended(tracker, "o-4"))
        print("  ana:", await approvals.answer("o-4", approved=True, by="ana"))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        asyncio.run(main(Path(folder)))
