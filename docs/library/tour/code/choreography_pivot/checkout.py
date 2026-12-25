"""What every service of this step shares: the protocol, and how to reach the bus."""

import os

from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus
from sagaz.choreography.protocol import Choreography, Role

# The protocol, declared once: who handles what, who emits what, and what ends it.
CHECKOUT = Choreography(
    "checkout",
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
    """The Redis stream every service shares, read by *service*'s own consumer group."""
    config = RedisStreamsBusConfig(
        url=os.getenv("REDIS_URL", "redis://localhost:6379"),
        stream_name=os.getenv("STREAM", "tour.checkout"),
        consumer_group=service,  # each service sees every event
        consumer_name=f"{service}-1",
    )
    return RedisStreamsEventBus(config)


def saga_log(service: str) -> str:
    """*service*'s own saga log: a SQLite file of its own (PostgreSQL in production)."""
    return os.getenv("SAGA_LOG_URL", f"sqlite://{service}.db")
