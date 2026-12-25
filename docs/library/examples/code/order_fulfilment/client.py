"""Places three orders over HTTP, one for each way a transaction can end.

- o-1 completes;
- o-2 fails at the payment, before the point of no return: everything is undone;
- o-3 fails at shipping, after the payment was captured: what led to the payment stays.
"""

import json
import os
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ORDERS = os.getenv("ORDERS_URL", "http://localhost:8001")
INVENTORY = os.getenv("INVENTORY_URL", "http://localhost:8002")
PAYMENTS = os.getenv("PAYMENTS_URL", "http://localhost:8003")
TRACKER = os.getenv("TRACKER_URL", "http://localhost:8005")


def call(url: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    request = Request(url, data, {"Content-Type": "application/json"})
    with urlopen(request, timeout=10) as response:
        return json.load(response)


def ended(order_id: str) -> dict:
    """The order's status once it ended, and once the participants that acted reported."""
    while True:
        try:
            status = call(f"{TRACKER}/transactions/{order_id}")
        except HTTPError:  # the tracker has not seen it yet
            status = {"status": "unknown"}
        if status["status"] == "completed":
            return status
        if status["status"] in ("rolled_back", "partially_committed"):
            if "inventory" in status["compensated_by"]:
                return status
        time.sleep(0.05)


ORDER_LIST = [
    {"order_id": "o-1", "sku": "book", "amount": 30.0, "address": "12 Main St"},
    {"order_id": "o-2", "sku": "book", "amount": 900.0, "address": "12 Main St"},
    {"order_id": "o-3", "sku": "lamp", "amount": 45.0, "address": "unknown"},
]

for order in ORDER_LIST:
    print(f"{order['order_id']}: {order['sku']} for {order['amount']:.2f} to {order['address']}")
    placed = call(f"{ORDERS}/orders", order)
    status = ended(placed["order_id"])
    print(f"  -> {status['status']}")
    if status["failure"]:
        print(f"  failed at {status['failure']['participant']}: {status['failure']['reason']}")
    for participant, report in sorted(status["compensated_by"].items()):
        if report.get("undone"):
            print(f"  {participant} undid {report['undone']}")
        if report.get("kept"):
            print(f"  {participant} kept {report['kept']}: a pivot followed it")

print()
print("stock left:", call(f"{INVENTORY}/stock"))
print("payments captured:", call(f"{PAYMENTS}/payments"))
print("outcomes:", call(f"{TRACKER}/outcomes"))
