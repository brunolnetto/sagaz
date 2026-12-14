"""``sagaz_broker_connection_errors_total``: the outbox brokers' lost connections (#736).

Each outbox broker counts a failed connect, a publish on a broker that is not
connected, and a health check whose probe failed, once per occurrence, labelled
by ``broker`` (``kafka``, ``rabbitmq``, ``redis``, ``memory``) and ``operation``
(``connect``, ``publish``, ``health_check``, ``declare``). A connect, publish or
RabbitMQ ``declare_queue`` is counted where it raises ``BrokerConnectionError``; a
health check returns ``False`` instead of raising, and is counted when its probe fails.
"""

from __future__ import annotations

from sagaz.core.outbox._metrics import Counter

BROKER_CONNECTION_ERRORS = Counter(
    "sagaz_broker_connection_errors_total",
    "Outbox broker connection errors: failed connects, and publishes or health checks "
    "on a lost connection",
    ["broker", "operation"],
)


def record_connection_error(broker: str, operation: str) -> None:
    """Count one connection error of ``broker`` during ``operation``."""
    BROKER_CONNECTION_ERRORS.labels(broker=broker, operation=operation).inc()
