"""Place an order over HTTP that fails after the payment, and ask the tracker about it."""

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


order = {"order_id": "o-1", "sku": "book", "amount": 40}
correlation_id = httpx.post(f"{ORDERS}/orders", json=order).json()["correlation_id"]
status = ended(correlation_id)
kept = [name for name, report in status["compensated_by"].items() if report["kept"]]
print("o-1 ->", status["status"] + ", kept by", ", ".join(kept))
