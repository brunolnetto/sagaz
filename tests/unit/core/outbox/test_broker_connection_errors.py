"""``sagaz_broker_connection_errors_total`` at the outbox brokers' raise points (#736).

One increment per ``BrokerConnectionError`` a broker raises (a failed connect, a
publish while not connected), labelled ``broker`` and ``operation``; a health check
returns ``False`` rather than raising and is counted when its probe fails.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from prometheus_client import REGISTRY

from sagaz.core.outbox.brokers.base import BrokerConnectionError, BrokerError
from sagaz.core.outbox.brokers.memory import InMemoryBroker


def _errors(broker: str, operation: str) -> float:
    labels = {"broker": broker, "operation": operation}
    return REGISTRY.get_sample_value("sagaz_broker_connection_errors_total", labels) or 0.0


class Counted:
    """Assert the counter of ``broker``/``operation`` grows by exactly ``by``."""

    def __init__(self, broker: str, operation: str, by: int = 1) -> None:
        self.labels = (broker, operation)
        self.by = by

    def __enter__(self) -> Counted:
        self.before = _errors(*self.labels)
        return self

    def __exit__(self, *exc: object) -> None:
        assert _errors(*self.labels) == self.before + self.by


async def test_memory_publish_while_disconnected():
    broker = InMemoryBroker()
    with Counted("memory", "publish"), pytest.raises(BrokerConnectionError):
        await broker.publish("t", b"m")


async def test_memory_publish_while_connected_counts_nothing():
    broker = InMemoryBroker()
    await broker.connect()
    with Counted("memory", "publish", by=0):
        await broker.publish("t", b"m")


class TestKafka:
    @pytest.fixture
    def broker(self):
        from sagaz.core.outbox.brokers.kafka import KafkaBroker, KafkaBrokerConfig

        return KafkaBroker(KafkaBrokerConfig(bootstrap_servers="kafka:9092", retry_count=0))

    async def test_a_failed_connect(self, broker):
        from aiokafka.errors import KafkaConnectionError

        producer = MagicMock(start=AsyncMock(side_effect=KafkaConnectionError("down")))
        with (
            patch("sagaz.core.outbox.brokers.kafka.AIOKafkaProducer", return_value=producer),
            Counted("kafka", "connect"),
            pytest.raises(BrokerConnectionError),
        ):
            await broker.connect()

    async def test_publish_while_disconnected(self, broker):
        with Counted("kafka", "publish"), pytest.raises(BrokerConnectionError):
            await broker.publish("t", b"m")

    async def test_a_failed_health_check(self, broker):
        broker._connected = True
        broker._producer = MagicMock()
        broker._producer.client.fetch_all_metadata = AsyncMock(side_effect=OSError("lost"))
        with Counted("kafka", "health_check"):
            assert await broker.health_check() is False

    async def test_a_health_check_before_connect_counts_nothing(self, broker):
        with Counted("kafka", "health_check", by=0):
            assert await broker.health_check() is False


class TestRabbitMQ:
    @pytest.fixture
    def broker(self):
        from sagaz.core.outbox.brokers.rabbitmq import RabbitMQBroker, RabbitMQBrokerConfig

        return RabbitMQBroker(RabbitMQBrokerConfig(url="amqp://rabbit/", retry_count=0))

    async def test_a_failed_connect(self, broker):
        connect = AsyncMock(side_effect=ConnectionError("refused"))
        with (
            patch("sagaz.core.outbox.brokers.rabbitmq.aio_pika.connect_robust", connect),
            Counted("rabbitmq", "connect"),
            pytest.raises(BrokerConnectionError),
        ):
            await broker.connect()

    async def test_publish_while_disconnected(self, broker):
        with Counted("rabbitmq", "publish"), pytest.raises(BrokerConnectionError):
            await broker.publish("t", b"m")

    async def test_declare_queue_while_disconnected(self, broker):
        with Counted("rabbitmq", "declare"), pytest.raises(BrokerConnectionError):
            await broker.declare_queue("q", "rk")

    async def test_a_closed_connection_fails_the_health_check(self, broker):
        broker._connected = True
        broker._connection = MagicMock(is_closed=True)
        with Counted("rabbitmq", "health_check"):
            assert await broker.health_check() is False

    async def test_an_open_connection_passes_the_health_check(self, broker):
        broker._connected = True
        broker._connection = MagicMock(is_closed=False)
        with Counted("rabbitmq", "health_check", by=0):
            assert await broker.health_check() is True


class TestRedis:
    @pytest.fixture
    def broker(self):
        from sagaz.core.outbox.brokers.redis import RedisBroker, RedisBrokerConfig

        return RedisBroker(RedisBrokerConfig(url="redis://redis:6379", retry_count=0))

    async def test_a_failed_connect(self, broker):
        client = MagicMock(ping=AsyncMock(side_effect=ConnectionError("refused")))
        with (
            patch("sagaz.core.outbox.brokers.redis.redis.from_url", return_value=client),
            Counted("redis", "connect"),
            pytest.raises(BrokerConnectionError),
        ):
            await broker.connect()

    async def test_publish_while_disconnected_is_a_connection_error(self, broker):
        with Counted("redis", "publish"), pytest.raises(BrokerConnectionError) as raised:
            await broker.publish("t", b"m")
        assert isinstance(raised.value, BrokerError)  # what it raised before #736

    async def test_a_failed_ping_fails_the_health_check(self, broker):
        broker._client = MagicMock(ping=AsyncMock(side_effect=ConnectionError("lost")))
        with Counted("redis", "health_check"):
            assert await broker.health_check() is False
