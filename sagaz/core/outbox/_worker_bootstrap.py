"""
Environment-driven construction of the outbox worker's storage and broker.

Used by the ``python -m sagaz.core.outbox.worker`` entry point; the public
factories are re-exported from :mod:`sagaz.core.outbox.worker`.
"""

import os
import sys
from typing import TYPE_CHECKING

from sagaz.core.outbox._worker_logging import logger
from sagaz.core.outbox.types import OutboxConfig, _env

if TYPE_CHECKING:
    from sagaz.core.outbox.brokers.base import BaseBroker
    from sagaz.core.outbox.brokers.kafka import KafkaBroker
    from sagaz.core.outbox.brokers.rabbitmq import RabbitMQBroker
    from sagaz.core.outbox.brokers.redis import RedisBroker
    from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage
    from sagaz.integrations.cdc import CDCSource


def database_url() -> str | None:
    """``DATABASE_URL``, the database holding the outbox table.

    ``POSTGRES_URL``, which earlier ``sagaz deploy`` releases wrote, is read
    with a ``DeprecationWarning`` until 3.0; ``DATABASE_URL`` wins when both are set (#954).
    """
    found = _env("DATABASE_URL", old="POSTGRES_URL")
    return found[1] if found and found[1] else None


def get_storage() -> "PostgreSQLOutboxStorage":
    """Create storage backend from environment (``DATABASE_URL``)."""
    url = database_url()

    if not url:
        logger.error("DATABASE_URL environment variable is required")
        sys.exit(1)

    from sagaz.core.storage.backends.postgresql.outbox import PostgreSQLOutboxStorage

    return PostgreSQLOutboxStorage(connection_string=url)


_BROKER_URL_VARS = {
    "kafka": "KAFKA_BOOTSTRAP_SERVERS",
    "rabbitmq": "RABBITMQ_URL",
    "redis": "REDIS_URL",
}


def _get_broker_url(broker_type: str) -> str:
    """Get broker URL from environment based on broker type (``BROKER_URL`` as fallback)."""
    specific = _BROKER_URL_VARS.get(broker_type, "KAFKA_BOOTSTRAP_SERVERS")
    return os.getenv(specific, "") or os.getenv("BROKER_URL", "")


def _create_kafka_broker(broker_url: str) -> "KafkaBroker":
    """Create Kafka broker instance."""
    from sagaz.core.outbox.brokers.kafka import KafkaBroker, KafkaBrokerConfig

    config = KafkaBrokerConfig(bootstrap_servers=broker_url)
    return KafkaBroker(config=config)


def _create_rabbitmq_broker(broker_url: str) -> "RabbitMQBroker":
    """Create RabbitMQ broker instance."""
    from sagaz.core.outbox.brokers.rabbitmq import RabbitMQBroker, RabbitMQBrokerConfig

    config = RabbitMQBrokerConfig(
        url=broker_url,
        exchange_name=os.getenv("RABBITMQ_EXCHANGE", "saga-events"),
    )
    return RabbitMQBroker(config=config)


def _create_redis_broker(broker_url: str) -> "RedisBroker":
    """Create Redis Streams broker instance (``REDIS_STREAM`` overrides the stream name)."""
    from sagaz.core.outbox.brokers.redis import RedisBroker, RedisBrokerConfig

    config = RedisBrokerConfig(url=broker_url)
    if stream := os.getenv("REDIS_STREAM"):
        config.stream_name = stream
    return RedisBroker(config=config)


_BROKER_FACTORIES = {
    "kafka": _create_kafka_broker,
    "rabbitmq": _create_rabbitmq_broker,
    "redis": _create_redis_broker,
}


def get_broker() -> "BaseBroker":
    """Create broker from environment."""
    broker_type = os.getenv("BROKER_TYPE", "kafka").lower()
    broker_url = _get_broker_url(broker_type)

    if not broker_url:
        specific = _BROKER_URL_VARS.get(broker_type, "BROKER_URL")
        logger.error(f"No broker URL configured. Set {specific} or BROKER_URL")
        sys.exit(1)

    factory = _BROKER_FACTORIES.get(broker_type)
    if not factory:
        logger.error(f"Unknown broker type: {broker_type}")
        sys.exit(1)

    return factory(broker_url)


def get_cdc_source() -> "CDCSource | None":
    """The CDC source selected by the environment, or ``None`` for polling mode.

    ``SAGAZ_OUTBOX_MODE=cdc`` enables CDC (ADR-011); ``SAGAZ_CDC_SOURCE`` picks
    ``pg_logical`` (default: PostgreSQL logical replication of ``SAGAZ_CDC_DSN`` or
    ``DATABASE_URL``, slot ``SAGAZ_CDC_SLOT``, publication
    ``SAGAZ_CDC_PUBLICATION``) or ``debezium`` (Kafka at
    ``KAFKA_BOOTSTRAP_SERVERS``, topic prefix ``SAGAZ_CDC_TOPIC_PREFIX``,
    consumer group ``SAGAZ_CDC_GROUP_ID``; with ``SAGAZ_CDC_CONNECT_URL`` the
    worker polls connector ``SAGAZ_CDC_CONNECTOR`` in Kafka Connect for
    ``sagaz_cdc_connector_status``).
    """
    mode = os.getenv("SAGAZ_OUTBOX_MODE", "polling").lower()
    if mode == "polling":
        return None
    if mode != "cdc":
        logger.error(f"SAGAZ_OUTBOX_MODE must be 'polling' or 'cdc', not {mode!r}")
        sys.exit(1)

    kind = os.getenv("SAGAZ_CDC_SOURCE", "pg_logical").lower()
    if kind == "pg_logical":
        from sagaz.integrations.cdc.pg_logical import PgLogicalSource

        dsn = os.getenv("SAGAZ_CDC_DSN") or database_url()
        if not dsn:
            logger.error("SAGAZ_CDC_DSN or DATABASE_URL is required for pg_logical CDC")
            sys.exit(1)
        return PgLogicalSource(
            dsn,
            slot=os.getenv("SAGAZ_CDC_SLOT", "sagaz_outbox"),
            publication=os.getenv("SAGAZ_CDC_PUBLICATION", "sagaz_outbox_pub"),
        )
    if kind == "debezium":
        from sagaz.integrations.cdc.debezium import DebeziumKafkaSource

        return DebeziumKafkaSource(
            os.getenv("KAFKA_BOOTSTRAP_SERVERS", "localhost:9092"),
            topic_prefix=os.getenv("SAGAZ_CDC_TOPIC_PREFIX", "sagaz"),
            group_id=os.getenv("SAGAZ_CDC_GROUP_ID", "sagaz-cdc"),
            connect_url=os.getenv("SAGAZ_CDC_CONNECT_URL") or None,
            connector_name=os.getenv("SAGAZ_CDC_CONNECTOR", "sagaz-outbox"),
        )
    logger.error(f"SAGAZ_CDC_SOURCE must be 'pg_logical' or 'debezium', not {kind!r}")
    sys.exit(1)


def cdc_config_from_env() -> dict:
    """``OutboxConfig`` overrides for the CDC sweep (seconds; ``0`` disables the sweep).

    Read by :meth:`OutboxConfig.from_env`, which the worker uses (#773).
    """
    config = OutboxConfig.from_env()
    return {
        "cdc_sweep_interval_seconds": config.cdc_sweep_interval_seconds,
        "cdc_sweep_min_age_seconds": config.cdc_sweep_min_age_seconds,
    }
