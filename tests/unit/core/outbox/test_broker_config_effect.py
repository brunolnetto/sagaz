"""The ``BrokerConfig`` settings take effect in every broker (#962).

``publish_timeout_seconds`` bounds each publish; ``retry_count`` and
``retry_backoff_seconds`` retry a failed connect, waiting between attempts; the Redis
broker's ``ssl`` and ``ssl_cert_reqs`` reach the redis client. No network: the clients
are mocked.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from sagaz.core.outbox.brokers.base import BrokerConnectionError, BrokerPublishError


async def _hang(*args: object, **kwargs: object) -> None:
    await asyncio.sleep(60)


@pytest.fixture
def sleeps():
    """The waits between connect attempts, without waiting."""
    with patch("sagaz.core.outbox.brokers.base.asyncio.sleep", new=AsyncMock()) as sleep:
        yield sleep


def _waits(sleep: AsyncMock) -> list[float]:
    return [call.args[0] for call in sleep.await_args_list]


# --- Kafka --------------------------------------------------------------------------


def _kafka(**settings: object):
    from sagaz.core.outbox.brokers.kafka import KafkaBroker, KafkaBrokerConfig

    return KafkaBroker(KafkaBrokerConfig(bootstrap_servers="kafka:9092", **settings))


async def test_kafka_publish_is_bounded_by_publish_timeout():
    broker = _kafka(publish_timeout_seconds=0.01)
    broker._connected = True
    broker._producer = MagicMock(send_and_wait=_hang)
    with pytest.raises(BrokerPublishError, match="0.01"):
        await broker.publish("orders", b"m")


async def test_kafka_connect_retries_with_backoff(sleeps):
    from aiokafka.errors import KafkaConnectionError

    broker = _kafka(retry_count=2, retry_backoff_seconds=0.5)
    failing = MagicMock(start=AsyncMock(side_effect=KafkaConnectionError("down")))
    working = MagicMock(start=AsyncMock())
    with patch(
        "sagaz.core.outbox.brokers.kafka.AIOKafkaProducer",
        side_effect=[failing, failing, working],
    ):
        await broker.connect()
    assert broker.is_connected
    assert _waits(sleeps) == [0.5, 1.0]


async def test_kafka_connect_gives_up_after_retry_count(sleeps):
    from aiokafka.errors import KafkaConnectionError

    broker = _kafka(retry_count=1, retry_backoff_seconds=0.25)
    failing = MagicMock(start=AsyncMock(side_effect=KafkaConnectionError("down")))
    with (
        patch("sagaz.core.outbox.brokers.kafka.AIOKafkaProducer", return_value=failing),
        pytest.raises(BrokerConnectionError),
    ):
        await broker.connect()
    assert failing.start.await_count == 2
    assert _waits(sleeps) == [0.25]


async def test_no_retry_count_connects_once(sleeps):
    from aiokafka.errors import KafkaConnectionError

    broker = _kafka(retry_count=0)
    failing = MagicMock(start=AsyncMock(side_effect=KafkaConnectionError("down")))
    with (
        patch("sagaz.core.outbox.brokers.kafka.AIOKafkaProducer", return_value=failing),
        pytest.raises(BrokerConnectionError),
    ):
        await broker.connect()
    assert failing.start.await_count == 1
    assert _waits(sleeps) == []


# --- RabbitMQ -----------------------------------------------------------------------


def _rabbitmq(**settings: object):
    from sagaz.core.outbox.brokers.rabbitmq import RabbitMQBroker, RabbitMQBrokerConfig

    return RabbitMQBroker(RabbitMQBrokerConfig(**settings))


async def test_rabbitmq_publish_is_bounded_by_publish_timeout():
    broker = _rabbitmq(publish_timeout_seconds=0.01)
    broker._connected = True
    broker._exchange = MagicMock(publish=_hang)
    with pytest.raises(BrokerPublishError, match="0.01"):
        await broker.publish("orders.created", b"m")


async def test_rabbitmq_connect_retries_with_backoff(sleeps):
    broker = _rabbitmq(retry_count=3, retry_backoff_seconds=1.0)
    connection = MagicMock(channel=AsyncMock(return_value=AsyncMock()))
    connect = AsyncMock(side_effect=[OSError("down"), connection])
    with patch("sagaz.core.outbox.brokers.rabbitmq.aio_pika.connect_robust", connect):
        await broker.connect()
    assert broker.is_connected
    assert connect.await_count == 2
    assert _waits(sleeps) == [1.0]


async def test_rabbitmq_connects_with_the_heartbeat():
    """``heartbeat`` was validated, and never given to the connection (#964)."""
    broker = _rabbitmq(heartbeat=15)
    connection = MagicMock(channel=AsyncMock(return_value=AsyncMock()))
    connect = AsyncMock(return_value=connection)
    with patch("sagaz.core.outbox.brokers.rabbitmq.aio_pika.connect_robust", connect):
        await broker.connect()
    assert connect.await_args.kwargs["heartbeat"] == 15


# --- Redis --------------------------------------------------------------------------


def _redis(**settings: object):
    from sagaz.core.outbox.brokers.redis import RedisBroker, RedisBrokerConfig

    return RedisBroker(RedisBrokerConfig(**settings))


async def test_redis_publish_is_bounded_by_publish_timeout():
    broker = _redis(publish_timeout_seconds=0.01)
    broker._connected = True
    broker._client = MagicMock(xadd=_hang)
    with pytest.raises(BrokerPublishError, match="0.01"):
        await broker.publish("orders", b"m")


async def test_redis_connect_retries_with_backoff(sleeps):
    broker = _redis(retry_count=2, retry_backoff_seconds=2.0)
    client = MagicMock(ping=AsyncMock(side_effect=[OSError("down"), OSError("down"), True]))
    with patch("sagaz.core.outbox.brokers.redis.redis.from_url", return_value=client):
        await broker.connect()
    assert broker.is_connected
    assert _waits(sleeps) == [2.0, 4.0]


def _client_kwargs(broker) -> dict[str, object]:
    client = MagicMock(ping=AsyncMock(return_value=True))
    with patch("sagaz.core.outbox.brokers.redis.redis.from_url", return_value=client) as made:
        asyncio.run(broker.connect())
    return made.call_args.kwargs


def test_redis_ssl_builds_a_tls_client():
    import redis.asyncio

    kwargs = _client_kwargs(_redis(ssl=True, ssl_cert_reqs="none"))
    assert kwargs["connection_class"] is redis.asyncio.SSLConnection
    assert kwargs["ssl_cert_reqs"] == "none"


def test_redis_ssl_defaults_to_verifying_the_certificate():
    kwargs = _client_kwargs(_redis(ssl=True))
    assert kwargs["ssl_cert_reqs"] == "required"


def test_a_rediss_url_takes_ssl_cert_reqs():
    kwargs = _client_kwargs(_redis(url="rediss://cache:6380/0", ssl_cert_reqs="optional"))
    assert kwargs["ssl_cert_reqs"] == "optional"


def test_redis_without_ssl_builds_a_plain_client():
    kwargs = _client_kwargs(_redis())
    assert "connection_class" not in kwargs
    assert "ssl_cert_reqs" not in kwargs
