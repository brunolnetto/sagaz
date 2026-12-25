"""Place an order over HTTP, and ask the orders service until it has shipped."""

import os
import time

import httpx

ORDERS = os.getenv("ORDERS_URL", "http://localhost:8000")

placed = httpx.post(f"{ORDERS}/orders", json={"order_id": "o-1", "sku": "book"}).json()
print("POST /orders ->", placed["status"])

for _ in range(150):
    order = httpx.get(f"{ORDERS}/orders/o-1").json()
    if order["status"] == "shipped":
        break
    time.sleep(0.2)
print("GET /orders/o-1 ->", order["status"])
