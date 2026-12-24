#!/usr/bin/env python3
"""
Choreography over RabbitMQ, on the unified saga log in PostgreSQL

The same order choreography as ``choreography_redis``, through a RabbitMQ topic exchange:
each participant binds its own queue, so each sees every event. Participants, tracker and
this initiator share one unified saga log in PostgreSQL: each records what it does there,
the events it publishes leave through the log's outbox, and the transaction's status is
one row of the log, which this process reads.

Template: ``sagaz/deployment/resources/local/choreography_rabbitmq/`` (``rabbitmq``,
``postgres``, ``inventory``, ``payments``, ``tracker``). Topologies: "RabbitMQ bus" and
"Unified log" (choreographed) in ``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/choreography_rabbitmq && docker compose up -d --wait
    sagaz demo run choreography_rabbitmq
"""

from __future__ import annotations

import asyncio
import os

from sagaz.demonstrations.topologies._template import intro
from sagaz.demonstrations.topologies.choreography_kafka.main import DATABASE_URL, initiator_bus
from sagaz.demonstrations.topologies.choreography_redis.main import checkout, initiate

#: ``rabbitmq`` here; another bus for a template that runs one.
BUS = os.getenv("BUS", "rabbitmq")


async def _run() -> None:
    """Initiate two orders on RabbitMQ, all of it recorded on the saga log."""
    from sagaz.choreography._transaction import status_from_log
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    intro(
        "Choreography over RabbitMQ, on the saga log",
        "choreography_rabbitmq",
        "RabbitMQ, PostgreSQL, the participants and a tracker",
    )
    log = PostgreSQLSagaLogStore(DATABASE_URL)
    try:
        await initiate(
            initiator_bus(BUS),
            lambda saga_id: status_from_log(log, saga_id, checkout().completion_events),
            saga_log=log,
        )
    finally:
        await log.close()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
