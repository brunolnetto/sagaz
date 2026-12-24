#!/usr/bin/env python3
"""
Choreography on Redpanda: a schema registry for every event, two trackers sharing work

The order choreography on Redpanda's Kafka API, on a topic with four partitions. Every
event, the business ones and the engine's control events, is serialised against its
schema in Redpanda's schema registry, so a participant that sends a malformed payload is
refused at the producer. Two trackers share one consumer group: the bus keys each message
by correlation id, so a transaction stays on one partition and is folded by the one
tracker that owns it. Participants, trackers and this initiator share one saga log in
PostgreSQL, where this process reads the outcomes.

Template: ``sagaz/deployment/resources/local/choreography_redpanda/`` (``redpanda``,
``topic``, ``postgres``, ``inventory``, ``payments``, ``tracker-1``, ``tracker-2``).
Topologies: "Schema registry" and "Partitioned trackers" in
``docs/infrastructure/topologies.md``. Needs the ``schema-registry`` extra.

Usage:
    cd sagaz/deployment/resources/local/choreography_redpanda && docker compose up -d --wait
    sagaz demo run choreography_redpanda
"""

from __future__ import annotations

import asyncio
import json
import os
import urllib.request
from dataclasses import replace
from typing import TYPE_CHECKING

from sagaz.demonstrations.topologies._template import check, eventually, intro
from sagaz.demonstrations.topologies.choreography_kafka.main import DATABASE_URL, TOPIC
from sagaz.demonstrations.topologies.choreography_redis.main import checkout, initiate

if TYPE_CHECKING:
    from sagaz.choreography.events import AbstractEventBus

REGISTRY_URL = os.getenv("SCHEMA_REGISTRY_URL", "http://localhost:8081")
KAFKA = os.getenv("SAGAZ_BUS_KAFKA_BOOTSTRAP_SERVERS", "localhost:9092")
ORDER: dict[str, object] = {
    "type": "record",
    "name": "Order",
    "fields": [{"name": "order_id", "type": "string"}, {"name": "amount", "type": "long"}],
}
PAYLOADS: dict[str, str | dict[str, object]] = {"order.created": ORDER}


def registry_bus() -> AbstractEventBus:
    """The initiator's Kafka bus, its events serialised against the registry."""
    from sagaz.choreography.buses.kafka import KafkaEventBus, KafkaEventBusConfig
    from sagaz.integrations.schema_registry import SchemaRegistrySerializer

    config = replace(
        KafkaEventBusConfig.from_env(),
        bootstrap_servers=KAFKA,
        topic=os.getenv("SAGAZ_BUS_KAFKA_TOPIC", TOPIC),
        consumer_group="orders",
        consumer_name="orders-1",
        serializer=SchemaRegistrySerializer(REGISTRY_URL, PAYLOADS, envelope="choreography"),
    )
    return KafkaEventBus(config)


def subjects() -> list[str]:
    """The subjects the schema registry holds."""
    if not REGISTRY_URL.startswith(("http://", "https://")):
        msg = f"SCHEMA_REGISTRY_URL must be an http(s) URL, not {REGISTRY_URL!r}"
        raise ValueError(msg)
    url = f"{REGISTRY_URL}/subjects"
    with urllib.request.urlopen(url, timeout=10) as response:  # nosec B310 - http(s), checked
        found: list[str] = json.loads(response.read())
    return found


async def _run() -> None:
    """Initiate two orders through the registry; check their schemas and outcomes."""
    from sagaz.choreography._transaction import status_from_log
    from sagaz.core.storage.saga_log.postgresql import PostgreSQLSagaLogStore

    intro(
        "Choreography on Redpanda",
        "choreography_redpanda",
        "Redpanda (Kafka API and schema registry), PostgreSQL, the participants, two trackers",
    )
    log = PostgreSQLSagaLogStore(DATABASE_URL)
    ending = checkout().completion_events
    try:
        await initiate(
            registry_bus(),
            lambda saga_id: status_from_log(log, saga_id, ending),
            saga_log=log,  # the order begins on the log too, published by its relay
        )
    finally:
        await log.close()

    print("4. Every event type was registered with its schema:")

    async def registered() -> list[str] | None:
        found = await asyncio.to_thread(subjects)
        wanted = ("order.created", "stock.reserved", "payment.charged", "choreography.compensate")
        names = " ".join(found)
        keys = [w.replace(".", "_") for w in wanted]
        return found if all(k in names for k in keys) else None

    found = await eventually(registered, "the schemas in the registry", timeout=30)
    check(True, f"the registry holds {len(found)} subjects, among them {sorted(found)[:4]}")


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    main()
