#!/usr/bin/env python3
"""
Choreography over RabbitMQ: the four services, each on its own unified saga log

The same order choreography as ``choreography_redis``, through a RabbitMQ topic exchange:
each service binds its own queue, so each sees every event. Each service records what it
does on its own unified saga log in PostgreSQL (a database per service), and the events
it publishes leave through that log's outbox. This process places the orders on
``POST /orders`` and polls the tracker.

Template: ``sagaz/deployment/resources/local/choreography_rabbitmq/`` (``rabbitmq``,
``postgres``, ``orders``, ``inventory``, ``payments``, ``tracker``). Topologies: "RabbitMQ
bus" and "Unified log" (choreographed) in ``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/choreography_rabbitmq && docker compose up -d --wait
    sagaz demo run choreography_rabbitmq
"""

from __future__ import annotations

import asyncio

from sagaz.demonstrations.topologies._template import intro
from sagaz.demonstrations.topologies.choreography_redis.main import check_orders


async def _run() -> None:
    intro(
        "Choreography over RabbitMQ, a saga log per service",
        "choreography_rabbitmq",
        "RabbitMQ, PostgreSQL, the orders, inventory, payments and tracker services",
    )
    await check_orders()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
