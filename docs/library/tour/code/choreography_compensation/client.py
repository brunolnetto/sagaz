"""Place two orders over HTTP, and ask the tracker how each one ended."""

import os
import time

import httpx

ORDERS = os.getenv("ORDERS_URL", "http://localhost:8000")
TRACKER = os.getenv("TRACKER_URL", "http://localhost:8001")
ENDED = {"completed", "rolled_back", "partially_committed", "failed"}


def ended(correlation_id: str) -> dict:
    """Ask the tracker until the transaction has ended."""
    for _ in range(150):
        reply = httpx.get(f"{TRACKER}/transactions/{correlation_id}")
        if reply.status_code == 200 and reply.json()["status"] in ENDED:
            return reply.json()
        time.sleep(0.2)
    raise TimeoutError(correlation_id)


for order_id, amount in (("o-1", 40), ("o-2", 500)):
    order = {"order_id": order_id, "sku": "book", "amount": amount}
    correlation_id = httpx.post(f"{ORDERS}/orders", json=order).json()["correlation_id"]
    status = ended(correlation_id)
    undone = [name for name, report in status["compensated_by"].items() if report["undone"]]
    line = f"{order_id} -> {status['status']}"
    if undone:
        line += f", undone by {', '.join(undone)}"
    print(line)
