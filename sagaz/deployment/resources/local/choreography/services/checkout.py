"""What the checkout services share: the protocol, the bus and where each keeps its log.

Each service of the choreography templates is a FastAPI app in this folder, run by uvicorn
in its own container: ``orders`` (the initiator, ``POST /orders``), the participants
``inventory`` and ``payments``, and ``tracker`` (``GET /transactions/{id}``). They share
nothing but the bus and this contract. The environment picks the topology
(``local/choreography/`` and its siblings):

- ``BUS``: ``redis`` (the default, Redis Streams at ``REDIS_URL``), ``kafka``
  (``SAGAZ_BUS_KAFKA_*``) or ``rabbitmq`` (``SAGAZ_BUS_RABBITMQ_*``);
- ``SAGA_LOG_URL``: this service's own saga log (a ``redis://``, ``postgresql://`` or
  ``sqlite://`` URL), shared only by its replicas. Without it the service keeps its state
  in memory, and a restart forgets it;
- ``SCHEMA_REGISTRY_URL``: on Kafka, every event is checked against its schema in this
  registry (``PAYLOADS``);
- ``CONSUMER_NAME``: this process's name in its consumer group (default: the host name).
"""

from __future__ import annotations

import os
import socket
from dataclasses import replace

from sagaz.choreography.buses.factory import create_event_bus
from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus
from sagaz.choreography.events import AbstractEventBus
from sagaz.choreography.protocol import Choreography, Role

BUS = os.getenv("BUS", "redis")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")
STREAM = os.getenv("STREAM", "sagaz.orders")
SAGA_LOG_URL = os.getenv("SAGA_LOG_URL") or None
SCHEMA_REGISTRY_URL = os.getenv("SCHEMA_REGISTRY_URL") or None
CONSUMER_NAME = os.getenv("CONSUMER_NAME") or socket.gethostname()

#: The protocol every service plays its part of.
CHECKOUT = Choreography(
    "checkout",
    roles={
        "orders": Role(emits={"order.created"}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
        ),
        "payments": Role(handles={"stock.reserved": {"payment.charged"}}),
    },
    completion_events={"payment.charged"},
)

#: The payload schema of each business event, for a schema registry (Avro).
ORDER: dict[str, object] = {
    "type": "record",
    "name": "Order",
    "fields": [{"name": "order_id", "type": "string"}, {"name": "amount", "type": "long"}],
}
PAYLOADS: dict[str, str | dict[str, object]] = {
    "order.created": ORDER,
    "stock.reserved": ORDER,
    "payment.charged": ORDER,
}


def bus(group: str) -> AbstractEventBus:
    """The bus of ``BUS``, as consumer group (or queue) *group*: one per service."""
    if BUS == "redis":
        config = RedisStreamsBusConfig(
            url=REDIS_URL, stream_name=STREAM, consumer_group=group, consumer_name=CONSUMER_NAME
        )
        return RedisStreamsEventBus(config)
    if BUS == "kafka":
        from sagaz.choreography.buses.kafka import KafkaEventBusConfig

        # A new consumer group reads the topic from its start: a service that joins after
        # the first orders still sees them. Afterwards it resumes from its commits.
        kafka = replace(
            KafkaEventBusConfig.from_env(),
            consumer_group=group,
            consumer_name=CONSUMER_NAME,
            auto_offset_reset="earliest",
        )
        if SCHEMA_REGISTRY_URL is not None:
            from sagaz.integrations.schema_registry import SchemaRegistrySerializer

            serializer = SchemaRegistrySerializer(
                SCHEMA_REGISTRY_URL, PAYLOADS, envelope="choreography"
            )
            kafka = replace(kafka, serializer=serializer)
        return create_event_bus("kafka", kafka)
    from sagaz.choreography.buses.rabbitmq import RabbitMQEventBusConfig

    rabbitmq = replace(RabbitMQEventBusConfig.from_env(), queue_name=f"sagaz.{group}")
    return create_event_bus(BUS, rabbitmq)
