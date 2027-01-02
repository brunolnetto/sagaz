"""Submits orders that wait for an approval, then answers them over HTTP.

    python client.py submit   # three orders wait for their answer
    python client.py answer   # people and a webhook answer them, one order expires

Between the two, stop and start the participants: the waits outlive them.
"""

import json
import os
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ORDERS = os.getenv("ORDERS_URL", "http://localhost:8001")
APPROVALS = os.getenv("APPROVALS_URL", "http://localhost:8002")
TRACKER = os.getenv("TRACKER_URL", "http://localhost:8004")


def call(url: str, body: dict | None = None) -> dict:
    """POST *body* (GET without one); an error response's detail is returned too."""
    data = None if body is None else json.dumps(body).encode()
    request = Request(url, data, {"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=10) as response:
            return json.load(response)
    except HTTPError as error:
        return {"error": error.code, **json.load(error)}


def until(check, *args) -> dict:
    while not (found := check(*args)):
        time.sleep(0.05)
    return found


def waiting(reference: str) -> dict | None:
    """The request, once approvals stored it."""
    found = call(f"{APPROVALS}/approvals/{reference}")
    return found if found.get("state") == "waiting" else None


def seen(order_id: str) -> dict | None:
    """The order's status, once the tracker saw it: it follows the bus on its own."""
    status = call(f"{TRACKER}/transactions/{order_id}")
    return status if "status" in status else None


def ended(order_id: str) -> dict | None:
    """The order's status once it ended: undone, once approvals closed the request too.
    It only listens, so the tracker does not wait for it."""
    status = call(f"{TRACKER}/transactions/{order_id}")
    undone = status.get("status") == "rolled_back" and "approvals" in status["compensated_by"]
    return status if undone or status.get("status") == "completed" else None


def answer(reference: str, approved: bool, by: str, why: str = "") -> str:
    said = call(f"{APPROVALS}/approvals/{reference}", {"approved": approved, "by": by, "why": why})
    return said.get("answer") or said["detail"]


def submit() -> None:
    call(f"{ORDERS}/orders", {"order_id": "o-1"})
    call(f"{ORDERS}/orders", {"order_id": "o-2"})
    call(f"{ORDERS}/orders", {"order_id": "o-3", "provider_id": "req_77"})
    for reference in ("o-1", "o-2", "req_77"):
        until(waiting, reference)
    print("o-1 waits:", until(seen, "o-1")["status"])


def answers() -> None:
    print("o-1, approved:")
    print("  eve:", answer("o-1", True, "eve"))
    print("  ana:", answer("o-1", True, "ana"))
    print("  ana again:", answer("o-1", True, "ana"))
    print("  bob refuses:", answer("o-1", False, "bob"))
    print("  ->", until(ended, "o-1")["status"])

    print("o-2, refused:")
    answer("o-2", False, "bob", "over budget")
    print("  ->", until(ended, "o-2")["status"])

    print("o-3, answered by a webhook that knows only req_77:")
    answer("req_77", True, "bank")
    print("  ->", until(ended, "o-3")["status"])

    print("o-4, no answer before its deadline:")
    call(f"{ORDERS}/orders", {"order_id": "o-4", "deadline": 1})
    print("  ->", until(ended, "o-4")["status"])
    print("  ana:", answer("o-4", True, "ana"))


{"submit": submit, "answer": answers}[sys.argv[1]]()
