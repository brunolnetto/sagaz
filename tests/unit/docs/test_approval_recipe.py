"""The recipe of docs/library/waiting-for-a-person.md holds in each case it lists (#975).

The example is four FastAPI services (``docs/library/examples/code/approval/``): each
test runs them as uvicorn processes on a Redis stream of its own, and drives them over
HTTP. A restart stops a service's process and starts it again on the same databases.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from sagaz.choreography import Event
from tests.fastapi_services import EXAMPLES, Services

pytestmark = pytest.mark.integration
SERVICES = ["orders", "approvals", "shipping", "tracker"]
PARTICIPANTS = ("orders", "approvals", "shipping")


@pytest.fixture
def services(example_redis_url: str, tmp_path: Path) -> Iterator[Services]:
    with Services(EXAMPLES / "approval", SERVICES, example_redis_url, tmp_path) as started:
        yield started


def until(check: Callable[[], Any], timeout: float = 20) -> Any:
    deadline = time.monotonic() + timeout
    while not (found := check()):
        assert time.monotonic() < deadline, "it did not happen in time"
        time.sleep(0.05)
    return found


def status(services: Services, order_id: str = "o-1") -> dict[str, Any] | None:
    response = httpx.get(f"{services.url('tracker')}/transactions/{order_id}")
    return response.json() if response.status_code == 200 else None


def request_state(services: Services, reference: str) -> str | None:
    response = httpx.get(f"{services.url('approvals')}/approvals/{reference}")
    return response.json()["state"] if response.status_code == 200 else None


def submit(services: Services, deadline: float = 3600, **data: str) -> None:
    """Submit o-1, and wait until approvals stored its request and the tracker saw it.

    The tracker follows the bus on its own, so it may record the transaction a moment
    after approvals stored the request (#1147).
    """
    body = {"order_id": "o-1", "deadline": deadline, **data}
    httpx.post(f"{services.url('orders')}/orders", json=body).raise_for_status()
    reference = data.get("provider_id", "o-1")
    until(lambda: request_state(services, reference) == "waiting")
    until(lambda: status(services))


def answer(services: Services, reference: str = "o-1", **body: Any) -> httpx.Response:
    return httpx.post(f"{services.url('approvals')}/approvals/{reference}", json=body)


def ended(services: Services) -> str:
    """o-1's status once it ended: undone once approvals closed the request too."""

    def check() -> str | None:
        found = status(services) or {}
        undone = found.get("status") == "rolled_back" and "approvals" in found["compensated_by"]
        return found["status"] if undone or found.get("status") == "completed" else None

    return str(until(check))


def test_approved(services):
    submit(services)
    assert status(services)["status"] == "executing"
    said = answer(services, approved=True, by="ana", why="ok")
    assert (said.status_code, said.json()) == (200, {"answer": "order.approved by ana"})
    assert ended(services) == "completed"
    (approved,) = [e for e in services.events() if e.event_type == "order.approved"]
    assert (approved.data["by"], approved.data["why"]) == ("ana", "ok")
    assert approved.data["at"]
    # It continues the transaction: the actions before it are its ancestors.
    assert [who for _, who in approved.lineage] == ["orders", "approvals"]


def test_refused_compensates_at_once(services):
    submit(services)  # its deadline is an hour away
    answer(services, approved=False, by="bob", why="over budget").raise_for_status()
    assert ended(services) == "rolled_back"
    assert request_state(services, "o-1") == "closed"
    services.drained()
    assert "order.shipped" not in services.kinds()


def test_expired_then_a_late_answer(services):
    submit(services, deadline=1)
    assert ended(services) == "rolled_back"
    said = answer(services, approved=True, by="ana")
    assert said.status_code == 409
    assert said.json()["detail"].startswith("too late")
    assert "order.approved" not in services.kinds()


def test_an_answer_published_after_the_compensation_ships_nothing(services):
    submit(services, deadline=1)
    (request,) = [e for e in services.events() if e.event_type == "approval.requested"]
    assert ended(services) == "rolled_back"
    until(lambda: "shipping" in status(services)["compensated_by"])  # it reached shipping
    late = Event("order.approved", {"by": "ana"}, source="approvals").caused_by(request)
    services.publish(late)
    services.drained()
    time.sleep(0.5)  # anything shipping would emit is relayed from its outbox by now
    assert "order.shipped" not in services.kinds()
    assert status(services)["status"] == "rolled_back"


async def test_a_duplicate_and_a_second_opinion(services):
    submit(services)
    url = f"{services.url('approvals')}/approvals/o-1"
    async with httpx.AsyncClient() as client:
        said = await asyncio.gather(
            client.post(url, json={"approved": True, "by": "ana"}),
            client.post(url, json={"approved": True, "by": "ana"}),
            client.post(url, json={"approved": False, "by": "bob"}),
        )
    assert [s.json() for s in said] == [{"answer": "order.approved by ana"}] * 3
    assert ended(services) == "completed"
    services.drained()
    assert services.kinds().count("order.shipped") == 1


def test_who_may_not_answer(services):
    submit(services)
    eve = answer(services, approved=True, by="eve")
    assert (eve.status_code, eve.json()["detail"]) == (403, "eve may not answer")
    unknown = answer(services, "o-9", approved=True, by="ana")
    assert (unknown.status_code, unknown.json()["detail"]) == (404, "unknown request")
    assert status(services)["status"] == "executing"


def test_the_answer_after_a_restart(services):
    submit(services, provider_id="req_77")
    services.restart(*PARTICIPANTS)
    answer(services, "req_77", approved=True, by="bank").raise_for_status()  # a webhook
    assert ended(services) == "completed"


def test_the_deadline_after_a_restart(services):
    submit(services, deadline=2)
    assert status(services)["status"] == "executing"
    services.stop(*PARTICIPANTS)
    time.sleep(2.5)  # it expires while no participant runs
    services.start(*PARTICIPANTS)
    assert ended(services) == "rolled_back"


def test_a_process_that_died_before_publishing_the_answer(services):
    submit(services)
    services.stop("approvals")
    # What approvals did before it died: it recorded ana's answer, and published nothing.
    db = sqlite3.connect(services.home("approvals") / "requests.db", isolation_level=None)
    (stored,) = db.execute("SELECT request FROM requests WHERE reference = 'o-1'").fetchone()
    request = Event.from_dict(json.loads(stored))
    data = {"by": "ana", "why": "", "at": datetime.now(UTC).isoformat()}
    recorded = Event("order.approved", data, source="approvals").caused_by(request)
    db.execute("UPDATE requests SET answer = ?", (json.dumps(recorded.to_dict()),))
    db.close()
    services.start("approvals")
    assert "order.approved" not in services.kinds()

    said = answer(services, approved=False, by="bob")  # the next answer publishes it
    assert said.json() == {"answer": "order.approved by ana"}
    assert ended(services) == "completed"
    (published,) = [e for e in services.events() if e.event_type == "order.approved"]
    assert published.event_id == recorded.event_id
