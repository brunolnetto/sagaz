"""Saga events through a real schema registry: Redpanda's (ADR-014, #502)."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("confluent_kafka.schema_registry")
kafka = pytest.importorskip("testcontainers.kafka")

from sagaz.core.outbox.brokers.factory import create_broker  # noqa: E402
from sagaz.core.outbox.types import OutboxEvent  # noqa: E402
from sagaz.integrations.schema_registry import (  # noqa: E402
    SchemaRegistrySerializer,
    envelope_schema,
    registry_client,
)

pytestmark = pytest.mark.integration

ORDER = {
    "type": "record",
    "name": "OrderCreated",
    "fields": [{"name": "order_id", "type": "string"}, {"name": "amount", "type": "int"}],
}


@pytest.fixture(scope="module")
def redpanda():
    container = kafka.RedpandaContainer()
    try:
        container.start()
    except Exception as exc:  # Docker unavailable
        pytest.skip(f"Redpanda container unavailable: {exc}")
    yield container
    container.stop()


@pytest.fixture
def registry_url(redpanda):
    return redpanda.get_schema_registry_address()


async def test_publish_register_and_evolve(registry_url):
    from confluent_kafka.schema_registry import Schema

    serializer = SchemaRegistrySerializer(registry_url, {"order.created": ORDER})
    broker = create_broker("memory", serializer=serializer)
    await broker.connect()
    await broker.publish_event(
        OutboxEvent(
            saga_id="s-1", event_type="order.created", payload={"order_id": "o", "amount": 1}
        )
    )
    (message,) = broker.get_messages("order.created")
    record = await SchemaRegistrySerializer(registry_url, {}).deserialize(
        "order.created", message["message"]
    )
    assert record["payload"] == {"order_id": "o", "amount": 1}

    client = registry_client(registry_url)
    subject = "order.created-sagaz.outbox.order_created"
    assert subject in await client.get_subjects()
    added_optional = {
        **ORDER,
        "fields": [*ORDER["fields"], {"name": "note", "type": ["null", "string"], "default": None}],
    }
    changed_type = {**ORDER, "fields": [{"name": "order_id", "type": "int"}]}
    compatible = Schema(envelope_schema("order.created", added_optional), "AVRO")
    breaking = Schema(envelope_schema("order.created", json.dumps(changed_type)), "AVRO")
    assert await client.test_compatibility(subject, compatible)
    assert not await client.test_compatibility(subject, breaking)


async def test_control_events_cross_a_kafka_bus_through_the_registry(redpanda, registry_url):
    """#768: the engine's control events, on a real broker with a strict serializer."""
    import asyncio

    from confluent_kafka.schema_registry import Schema

    from sagaz.choreography import Event
    from sagaz.choreography.buses.kafka import KafkaEventBus, KafkaEventBusConfig
    from sagaz.integrations.schema_registry import CONTROL_EVENT_TYPES, control_payload_schema
    from tests.unit.test_choreography_pivot import Run, Shop

    run = Run(Shop(fails="ship"))  # a pivot, then a failure: compensate and compensated
    await run.go()
    sent = [e for e in run.seen if e.event_type in CONTROL_EVENT_TYPES]
    assert {e.event_type for e in sent} >= {
        "choreography.compensate",
        "choreography.compensated",
        "choreography.pivoted",
    }
    serializer = SchemaRegistrySerializer(registry_url, {}, envelope="choreography")
    bus = KafkaEventBus(
        KafkaEventBusConfig(
            bootstrap_servers=redpanda.get_bootstrap_server(),
            topic="sagaz.control",
            consumer_group="control-768",
            auto_offset_reset="earliest",
            serializer=serializer,
        )
    )
    received: list[Event] = []

    async def handler(event: Event) -> None:
        received.append(event)

    try:
        await bus.start()
        for event_type in CONTROL_EVENT_TYPES:
            bus.subscribe(event_type, handler)
        for event in sent:
            await bus.publish(event)
        for _ in range(300):
            if len(received) >= len(sent):
                break
            await asyncio.sleep(0.1)
    finally:
        await bus.stop()
    by_id = {e.event_id: e.to_dict() for e in received}
    assert by_id == {e.event_id: e.to_dict() for e in sent}

    client = registry_client(registry_url)
    subject = "sagaz.control-sagaz.choreography.choreography_compensate"
    assert subject in await client.get_subjects()
    payload = control_payload_schema("choreography.compensate")
    added = {
        **payload,
        "fields": [*payload["fields"], {"name": "x", "type": ["null", "string"], "default": None}],
    }
    compatible = envelope_schema("choreography.compensate", added, envelope="choreography")
    assert await client.test_compatibility(subject, Schema(compatible, "AVRO"))
