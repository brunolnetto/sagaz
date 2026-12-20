"""An operator in another process answers a stop over a real bus (#908).

The participants are on one bus of the service's consumer group; the operator is an
observer (``create_event_bus(observer=True)``), as the CLI is. Brokers are containers, or,
for Redis, the server in ``SAGAZ_TEST_REDIS_URL``.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import pytest
from click.testing import CliRunner

from sagaz import RecoveryAction
from sagaz.choreography import ChoreographyEngine, ChoreographyTracker, Event, create_event_bus
from sagaz.choreography.events import STOPPED
from sagaz.core.storage.saga_log import NotAwaitingRecoveryError
from tests.unit.test_choreography_recovery_handlers import COMPLETIONS, Shop

pytestmark = [pytest.mark.integration, pytest.mark.xdist_group(name="containers")]

MANUAL = RecoveryAction.MANUAL_INTERVENTION


@dataclass
class Broker:
    backend: str
    config: Any  # group -> config
    env: dict[str, str]


def _redis(request) -> Broker:
    from sagaz.choreography.buses.redis_streams import RedisStreamsBusConfig

    url = os.environ.get("SAGAZ_TEST_REDIS_URL")
    if url is None:
        server = request.getfixturevalue("redis_container")
        url = f"redis://{server.get_container_host_ip()}:{server.get_exposed_port(6379)}"
    stream = f"operator.{uuid4()}"
    return Broker(
        "redis",
        lambda: RedisStreamsBusConfig(
            url=url, stream_name=stream, consumer_group="shop", block_timeout_ms=100
        ),
        {
            "SAGAZ_BUS_REDIS_URL": url,
            "SAGAZ_BUS_REDIS_STREAM_NAME": stream,
            "SAGAZ_BUS_REDIS_CONSUMER_GROUP": "shop",
            "SAGAZ_BUS_REDIS_BLOCK_TIMEOUT_MS": "100",
        },
    )


def _kafka(request) -> Broker:
    from sagaz.choreography.buses.kafka import KafkaEventBusConfig

    server = request.getfixturevalue("kafka_container").get_bootstrap_server()
    topic = f"operator.{uuid4()}"
    return Broker(
        "kafka",
        lambda: KafkaEventBusConfig(
            bootstrap_servers=server,
            topic=topic,
            consumer_group=topic,
            auto_offset_reset="earliest",
        ),
        {
            "SAGAZ_BUS_KAFKA_BOOTSTRAP_SERVERS": server,
            "SAGAZ_BUS_KAFKA_TOPIC": topic,
            "SAGAZ_BUS_KAFKA_CONSUMER_GROUP": topic,
        },
    )


def _rabbitmq(request) -> Broker:
    from sagaz.choreography.buses.rabbitmq import RabbitMQEventBusConfig

    server = request.getfixturevalue("rabbitmq_container")
    url = f"amqp://guest:guest@{server.get_container_host_ip()}:{server.get_exposed_port(5672)}/"
    name = f"operator.{uuid4()}"
    return Broker(
        "rabbitmq",
        lambda: RabbitMQEventBusConfig(url=url, exchange_name=name, queue_name=f"{name}.queue"),
        {
            "SAGAZ_BUS_RABBITMQ_URL": url,
            "SAGAZ_BUS_RABBITMQ_EXCHANGE": name,
            "SAGAZ_BUS_RABBITMQ_QUEUE": f"{name}.queue",
        },
    )


@pytest.fixture(params=[_redis, _kafka, _rabbitmq], ids=["redis", "kafka", "rabbitmq"])
def broker(request) -> Broker:
    return request.param(request)


class Service:
    """The shop's participants and tracker on *broker*, stopped on ``t-1``."""

    def __init__(self, broker: Broker) -> None:
        self.shop = Shop([MANUAL], needs_backup=True)
        self.bus: Any = create_event_bus(broker.backend, broker.config())
        self.engine = ChoreographyEngine(
            self.bus, completion_events=COMPLETIONS, default_max_retries=0
        )
        self.tracker = ChoreographyTracker(self.bus, completion_events=COMPLETIONS)
        self.stops: list[Event] = []

    async def __aenter__(self) -> Service:
        for participant in self.shop.participants:
            self.engine.register(participant)
        self.bus.subscribe(STOPPED, self._stopped)
        await self.bus.start()
        await self.engine.start()
        await self.tracker.start()
        await self.shop.orders.begin("order.created", correlation_id="t-1")
        await self.reaches("forward_recovery")
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.tracker.stop()
        await self.engine.stop()
        await self.bus.stop()

    async def _stopped(self, event: Event) -> None:
        self.stops.append(event)

    async def reaches(self, expected: str) -> None:
        status = None
        async with asyncio.timeout(30):
            while status is None or status.status != expected:
                await asyncio.sleep(0.05)
                status = await self.tracker.status("t-1")


async def test_an_operator_on_the_bus_resumes_the_stop(broker):
    async with Service(broker) as service:
        stop = service.stops[0].event_id
        bus: Any = create_event_bus(broker.backend, broker.config(), observer=True)
        await bus.start()
        try:
            operator = ChoreographyEngine(bus)  # no participant is registered here
            fact = await operator.resume(
                "t-1", stop, data_update={"carrier": "backup"}, resumed_by="ana", wait=20
            )
            assert fact.data["participant"] == "shipping"
            await service.reaches("completed")  # the operator took none of the events
            with pytest.raises(NotAwaitingRecoveryError, match="already_answered"):
                await operator.resume("t-1", stop, resumed_by="bob", wait=20)
        finally:
            await bus.stop()


async def test_the_cli_resolves_the_transaction(broker):
    from sagaz.cli.choreography import choreography_cli

    args = ["resolve", "t-1", "--resolution", "partially_committed", "--by", "ana"]
    async with Service(broker) as service:
        result = await asyncio.to_thread(
            CliRunner(env=broker.env).invoke,
            choreography_cli,
            [*args, "--bus", broker.backend, "--json"],
        )
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"]["resolution"] == "partially_committed"
        await service.reaches("partially_committed")


async def test_an_observer_leaves_no_group_behind(request):
    broker = _redis(request)
    bus: Any = create_event_bus("redis", broker.config(), observer=True)
    await bus.start()
    client, stream = bus._client, bus._config.stream_name
    assert [g["name"] for g in await client.xinfo_groups(stream)] == [bus._group.encode()]
    await bus.stop()
    other: Any = create_event_bus("redis", broker.config())
    await other.start()
    try:
        groups = await other._client.xinfo_groups(stream)
        assert [g["name"] for g in groups] == [b"shop"]
    finally:
        await other.stop()
