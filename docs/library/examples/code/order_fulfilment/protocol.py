"""What the services of order fulfilment share: the protocol and the bus.

    orders ──order.created──▶ inventory ──stock.reserved──▶ payments ──payment.captured──▶ shipping
                                                                                              │
    orders ◀────────────────────────────── order.shipped ◀────────────────────────────────────┘

Each service is a FastAPI app of its own (``uvicorn inventory:app``), with its own saga
log. They share only the bus: a Redis stream that each reads in a consumer group of its
own, so that each sees every event.
"""

import os

from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus
from sagaz.choreography.protocol import Choreography, Role

FULFILMENT = Choreography(
    "order-fulfilment",
    roles={
        "orders": Role(emits={"order.created"}),
        "inventory": Role(
            handles={"order.created": {"stock.reserved"}}, compensates={"order.created"}
        ),
        "payments": Role(
            handles={"stock.reserved": {"payment.captured"}}, pivots={"stock.reserved"}
        ),
        "shipping": Role(handles={"payment.captured": {"order.shipped"}}),
    },
    completion_events={"order.shipped"},
)


def bus(service: str) -> RedisStreamsEventBus:
    """The bus, read in the consumer group of *service*."""
    config = RedisStreamsBusConfig(
        url=os.getenv("REDIS_URL", "redis://localhost:6379"),
        stream_name=os.getenv("STREAM", "order-fulfilment"),
        consumer_group=service,
        consumer_name=f"{service}-1",
        block_timeout_ms=100,
    )
    return RedisStreamsEventBus(config)


def saga_log(service: str) -> str:
    """Where *service* keeps its saga log: ``SAGA_LOG_URL``, or a SQLite file of its own."""
    return os.getenv("SAGA_LOG_URL", f"sqlite://{service}.db")
