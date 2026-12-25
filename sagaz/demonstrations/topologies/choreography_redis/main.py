#!/usr/bin/env python3
"""
Choreography over Redis Streams: four FastAPI services, each with its own saga log

The template runs each service in its own container: ``orders``, the initiator, begins
a transaction on ``POST /orders``; the participants ``inventory`` and ``payments`` react to
each other's events on the Redis Streams bus; ``tracker`` serves each transaction's
status on ``GET /transactions/{id}``. This process is a client: it places two orders and
polls the tracker. Payments charges the first and the transaction completes; it declines
the second, so inventory releases its stock and the transaction is rolled back. Nobody
orchestrates, and the services share nothing but the bus: each keeps its state on a saga
log of its own (a Redis database each) and publishes through that log's outbox.

Template: ``sagaz/deployment/resources/local/choreography/`` (``redis``, ``orders``,
``inventory``, ``payments``, ``tracker``). Topology: "Redis Streams bus" in
``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/choreography && docker compose up -d --wait
    sagaz demo run choreography_redis
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Any

from sagaz.demonstrations.topologies._template import check, eventually, intro

ORDERS_URL = os.getenv("ORDERS_URL", "http://localhost:8000")
TRACKER_URL = os.getenv("TRACKER_URL", "http://localhost:8001")
ENDED = {"completed", "rolled_back", "failed"}

Status = dict[str, Any]


def _http(url: str, body: dict[str, object] | None = None) -> Status | None:
    """GET *url*, or POST *body* to it as JSON; the decoded answer (``None`` on a 404)."""
    if not url.startswith(("http://", "https://")):
        msg = f"the services' URLs must be http(s), not {url!r}"
        raise ValueError(msg)
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # nosec B310 - checked
            answer: Status = json.loads(response.read())
            return answer
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return None
        raise


async def place(order_id: str, amount: int, orders_url: str = ORDERS_URL) -> str:
    """``POST /orders`` on the orders service; the transaction's correlation id."""
    answer = await asyncio.to_thread(
        _http, f"{orders_url}/orders", {"order_id": order_id, "amount": amount}
    )
    if answer is None:
        msg = f"{orders_url} has no POST /orders"
        raise LookupError(msg)
    return str(answer["correlation_id"])


async def ended(correlation_id: str, trackers: Sequence[str]) -> Status | None:
    """The transaction's status once it ended, from whichever tracker followed it."""
    for tracker in trackers:
        found = await asyncio.to_thread(_http, f"{tracker}/transactions/{correlation_id}")
        if found is not None and found["status"] in ENDED:
            return found
    return None


async def check_orders(
    orders_url: str = ORDERS_URL, trackers: Sequence[str] = (TRACKER_URL,)
) -> None:
    """Place an order that completes and one that is rolled back; check both outcomes."""
    print("1. Place two orders on the orders service (POST /orders):")
    ok = await place("o-1", 40, orders_url)
    declined = await place("o-2", 500, orders_url)
    print(f"  began {ok} (completes) and {declined} (compensates)")

    print("2. The tracker reports the first one completed (GET /transactions/{id}):")
    completed = await eventually(lambda: ended(ok, trackers), "the completed transaction")
    check(completed["status"] == "completed", f"o-1 is {completed['status']}")
    check(
        {"inventory", "payments"} <= set(completed["participants"]),
        f"o-1 went through {completed['participants']}",
    )

    print("3. And the second one rolled back, compensated by inventory:")
    rolled_back = await eventually(lambda: ended(declined, trackers), "the compensated one")
    check(rolled_back["status"] == "rolled_back", f"o-2 is {rolled_back['status']}")
    failure = rolled_back["failure"] or {}
    check(failure.get("participant") == "payments", f"o-2 failed in {failure.get('participant')}")
    check("inventory" in rolled_back["compensated_by"], "inventory compensated o-2")


async def _run() -> None:
    intro(
        "Choreography over Redis Streams",
        "choreography",
        "Redis, the orders, inventory, payments and tracker services",
    )
    await check_orders()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
