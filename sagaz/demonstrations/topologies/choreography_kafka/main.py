#!/usr/bin/env python3
"""
Choreography over Kafka, with the saga log in PostgreSQL

The same order choreography as ``choreography_redis``, on a Kafka topic: each
participant has its own consumer group, so each sees every event. Each keeps its state
(the actions it may have to undo, the deliveries it handled) on the saga log in
PostgreSQL, which a participant's replicas share, and publishes through the log's
outbox. This process reads each transaction's status from the log.

Template: ``sagaz/deployment/resources/local/choreography_kafka/`` (``kafka``,
``postgres``, ``inventory``, ``payments``, ``tracker``). Topologies: "Kafka bus" and
"Participant state" in ``docs/infrastructure/topologies.md``.

Usage:
    cd sagaz/deployment/resources/local/choreography_kafka && docker compose up -d --wait
    sagaz demo run choreography_kafka
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from typing import TYPE_CHECKING

from sagaz.demonstrations.topologies._template import intro
from sagaz.demonstrations.topologies.choreography_redis.main import initiate

if TYPE_CHECKING:
    from sagaz.choreography.events import AbstractEventBus

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://postgres:postgres@localhost:5433/sagaz")
#: The topic, exchange or stream of the templates' order choreography.
TOPIC = "sagaz.orders"
#: ``kafka`` here; another bus for a template that runs one.
BUS = os.getenv("BUS", "kafka")


def initiator_bus(kind: str) -> AbstractEventBus:
    """The bus of *kind*, as the initiator's own consumer group (or queue)."""
    from sagaz.choreography.buses.factory import create_event_bus

    if kind == "kafka":
        from sagaz.choreography.buses.kafka import KafkaEventBusConfig

        config: object = replace(
            KafkaEventBusConfig.from_env(),
            topic=os.getenv("SAGAZ_BUS_KAFKA_TOPIC", TOPIC),
            consumer_group="orders",
            consumer_name="orders-1",
        )
    elif kind == "rabbitmq":
        from sagaz.choreography.buses.rabbitmq import RabbitMQEventBusConfig

        config = replace(
            RabbitMQEventBusConfig.from_env(),
            exchange_name=os.getenv("SAGAZ_BUS_RABBITMQ_EXCHANGE", TOPIC),
            queue_name="sagaz.orders",
        )
    else:
        from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig

        config = replace(
            RedisStreamsBusConfig.from_env(),
            url=os.getenv("REDIS_URL", "redis://localhost:6379"),
            stream_name=TOPIC,
            consumer_group="orders",
            consumer_name="orders-1",
        )
    return create_event_bus(kind, config)


async def _run() -> None:
    """Initiate two orders on Kafka; read their outcomes from the saga log in PostgreSQL."""
    from sagaz.choreography._transaction import status_from_log
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore
    from sagaz.demonstrations.topologies.choreography_redis.main import checkout

    intro(
        "Choreography over Kafka, state in PostgreSQL",
        "choreography_kafka",
        "Kafka, PostgreSQL, the participants and a tracker",
    )
    log = PostgreSQLSagaLogStore(DATABASE_URL)
    ending = checkout().completion_events
    try:
        await initiate(
            initiator_bus(BUS),
            lambda saga_id: status_from_log(log, saga_id, ending),
            saga_log=log,  # the order begins on the log too, published by its relay
        )
    finally:
        await log.close()


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
