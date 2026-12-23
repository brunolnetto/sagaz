"""
sagaz.choreography — Saga Choreography Pattern.

Choreography is an alternative to orchestration where services react to events
independently. Unlike ``Saga`` (which has a central coordinator), a
``ChoreographedSaga`` declares event handlers using the ``@on_event`` decorator
and publishes new events via an ``AbstractEventBus`` implementation.

Public API::

    from sagaz.choreography import (
        AbstractEventBus,
        BusBackend,
        ChoreographedSaga,
        Event,
        EventBus,
        ChoreographyEngine,
        KafkaEventBus,
        KafkaEventBusConfig,
        RabbitMQEventBus,
        RabbitMQEventBusConfig,
        RedisStreamsBusConfig,
        RedisStreamsEventBus,
        create_event_bus,
        on_event,
    )

The protocol every participant shares (#626): ``Choreography``, ``Role``, and the
``Choreographer`` with its ``RoleScript`` skeletons (``@handles``, ``@compensates``).
``Choreography.check_graph()`` / ``validate()`` check its event graph (``GraphFinding``,
``ChoreographyGraphError``). ``ChoreographyEngine(bus, choreography=...)`` enforces each
participant's role (#757; ``ContractViolationError``) and stamps its events with the
blueprint's ``"<name>@<version>"``; ``Choreography.release_diff()`` / ``check_release()``
class the changes between two releases (#758; ``ReleaseDiff``, ``ProtocolChange``,
``ChoreographyReleaseError``).

Quick start (in-process bus)::

    bus = EventBus()
    engine = ChoreographyEngine(bus)

    class OrderSaga(ChoreographedSaga):
        @on_event("order.created")
        async def handle_order_created(self, event: Event) -> None:
            await bus.publish(Event("inventory.reserve", {"order_id": event.data["order_id"]}))

    saga = OrderSaga()
    engine.register(saga)
    await engine.start()
    await bus.publish(Event("order.created", {"order_id": "ORD-1"}))
    await engine.stop()

Selecting a broker at runtime::

    from sagaz.choreography import create_event_bus, BusBackend

    bus = create_event_bus(BusBackend.REDIS)          # Redis Streams
    bus = create_event_bus(BusBackend.KAFKA)          # Apache Kafka
    bus = create_event_bus(BusBackend.RABBITMQ)       # RabbitMQ / AMQP
    bus = create_event_bus(BusBackend.MEMORY)         # in-process (default)
"""

from typing import TYPE_CHECKING

from sagaz.choreography._diagram import choreography_mermaid
from sagaz.choreography._join_names import join_key
from sagaz.choreography._lateness import EVENT_TIME, LATE_EVENT, PROCESSING_TIME, DeadlinePolicy
from sagaz.choreography._partition import PartitionedBus, PartitionedTrackers, partition_of
from sagaz.choreography._roles import ContractViolationError
from sagaz.choreography._shared_deadline import SharedDeadline
from sagaz.choreography.buses import BusBackend, create_event_bus
from sagaz.choreography.choreographer import Choreographer, RoleScript, compensates, handles
from sagaz.choreography.decorators import compensate, forward_recovery, on_all, on_event
from sagaz.choreography.engine import ChoreographyEngine
from sagaz.choreography.events import (
    COMPENSATE,
    COMPENSATED,
    PIVOTED,
    STOPPED,
    AbstractEventBus,
    Event,
    EventBus,
)
from sagaz.choreography.protocol import (
    GRAPH_RULES,
    Choreography,
    ChoreographyGraphError,
    ChoreographyReleaseError,
    GraphFinding,
    ProtocolChange,
    ReleaseDiff,
    Role,
)
from sagaz.choreography.registry import (
    InMemoryManifestRegistry,
    Manifest,
    ManifestRegistry,
    StorageManifestRegistry,
)
from sagaz.choreography.saga import ChoreographedSaga
from sagaz.choreography.tracker import ChoreographyTracker, TransactionStatus, load_status

if TYPE_CHECKING:
    from sagaz.choreography.buses.kafka import KafkaEventBus, KafkaEventBusConfig
    from sagaz.choreography.buses.rabbitmq import RabbitMQEventBus, RabbitMQEventBusConfig
    from sagaz.choreography.buses.redis_streams import (
        RedisStreamsBusConfig,
        RedisStreamsEventBus,
    )

__all__ = [
    "COMPENSATE",
    "COMPENSATED",
    "EVENT_TIME",
    "GRAPH_RULES",
    "LATE_EVENT",
    "PIVOTED",
    "PROCESSING_TIME",
    "STOPPED",
    "AbstractEventBus",
    "BusBackend",
    "ChoreographedSaga",
    "Choreographer",
    "Choreography",
    "ChoreographyEngine",
    "ChoreographyGraphError",
    "ChoreographyReleaseError",
    "ChoreographyTracker",
    "ContractViolationError",
    "DeadlinePolicy",
    "Event",
    "EventBus",
    "GraphFinding",
    "InMemoryManifestRegistry",
    "KafkaEventBus",
    "KafkaEventBusConfig",
    "Manifest",
    "ManifestRegistry",
    "PartitionedBus",
    "PartitionedTrackers",
    "ProtocolChange",
    "RabbitMQEventBus",
    "RabbitMQEventBusConfig",
    "RedisStreamsBusConfig",
    "RedisStreamsEventBus",
    "ReleaseDiff",
    "Role",
    "RoleScript",
    "SharedDeadline",
    "StorageManifestRegistry",
    "TransactionStatus",
    "choreography_mermaid",
    "compensate",
    "compensates",
    "create_event_bus",
    "forward_recovery",
    "handles",
    "join_key",
    "load_status",
    "on_all",
    "on_event",
    "partition_of",
]

# Each bus imports its broker client (aiokafka, aio_pika, redis), which is slow to
# import: load a bus on first use, not with ``import sagaz``.
_LAZY_BUSES = {
    "KafkaEventBus": "sagaz.choreography.buses.kafka",
    "KafkaEventBusConfig": "sagaz.choreography.buses.kafka",
    "RabbitMQEventBus": "sagaz.choreography.buses.rabbitmq",
    "RabbitMQEventBusConfig": "sagaz.choreography.buses.rabbitmq",
    "RedisStreamsBusConfig": "sagaz.choreography.buses.redis_streams",
    "RedisStreamsEventBus": "sagaz.choreography.buses.redis_streams",
}


def __getattr__(name: str) -> object:
    if name in _LAZY_BUSES:
        import importlib

        return getattr(importlib.import_module(_LAZY_BUSES[name]), name)
    msg = f"module {__name__!r} has no attribute {name!r}"
    raise AttributeError(msg)
