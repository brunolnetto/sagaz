"""What the services of the approval example share: the protocol and the bus.

    orders ──approval.requested──▶ approvals  (a person answers, minutes or days later)
                                   approvals ──order.approved──▶ shipping
                                   approvals ──order.refused───▶ orders, which undoes it

Each service is a FastAPI app of its own (``uvicorn approvals:app``), with its own saga
log. They share only the bus: a Redis stream that each reads in a consumer group of its
own, so that each sees every event.
"""

import os

from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig, RedisStreamsEventBus
from sagaz.choreography.protocol import Choreography, Role

# The answers are the approval service's own initiative, not a handler's.
APPROVAL = Choreography(
    "approval",
    roles={
        "orders": Role(
            emits={"order.submitted"},
            handles={"order.submitted": {"approval.requested"}, "order.refused": set()},
            compensates={"order.submitted"},
        ),
        "approvals": Role(
            emits={"order.approved", "order.refused"},
            handles={"approval.requested": set()},
            compensates={"approval.requested"},
        ),
        "shipping": Role(handles={"order.approved": {"order.shipped"}}),
    },
    completion_events={"order.shipped"},
)


def bus(service: str) -> RedisStreamsEventBus:
    """The bus, read in the consumer group of *service*."""
    config = RedisStreamsBusConfig(
        url=os.getenv("REDIS_URL", "redis://localhost:6379"),
        stream_name=os.getenv("STREAM", "approval"),
        consumer_group=service,
        consumer_name=f"{service}-1",
        block_timeout_ms=100,
    )
    return RedisStreamsEventBus(config)


def saga_log(service: str) -> str:
    """Where *service* keeps its saga log: ``SAGA_LOG_URL``, or a SQLite file of its own."""
    return os.getenv("SAGA_LOG_URL", f"sqlite://{service}.db")
