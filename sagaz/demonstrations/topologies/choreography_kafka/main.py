#!/usr/bin/env python3
"""
Choreography over Kafka: the four services, each with its own database in PostgreSQL

The same order choreography as ``choreography_redis``, on a Kafka topic: each service has
its own consumer group, so each sees every event. Each keeps its state (the actions it
may have to undo, the deliveries it handled) on a saga log of its own, a PostgreSQL
database per service that only its replicas share, and publishes through that log's
outbox. This process places the orders on ``POST /orders`` and polls the tracker.

Template: ``sagaz/deployment/resources/local/choreography_kafka/`` (``kafka``,
``postgres``, ``orders``, ``inventory``, ``payments``, ``tracker``). Topologies: "Kafka
bus" and "Participant state" in ``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/choreography_kafka && docker compose up -d --wait
    sagaz demo run choreography_kafka
"""

from __future__ import annotations

import asyncio

from sagaz.demonstrations.topologies._template import intro
from sagaz.demonstrations.topologies.choreography_redis.main import check_orders


async def _run() -> None:
    intro(
        "Choreography over Kafka, a database per service",
        "choreography_kafka",
        "Kafka, PostgreSQL, the orders, inventory, payments and tracker services",
    )
    await check_orders()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
