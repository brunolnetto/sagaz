"""The outbox worker's health poll: backlog gauges and the Debezium connector (#736).

Every ``metrics_poll_interval_seconds`` (30 s by default) a background task of
:meth:`OutboxWorker.start` reads :meth:`OutboxStorage.get_backlog` in the
system scope (one aggregate query across tenants) and sets:

* ``sagaz_outbox_lag_seconds``: age of the oldest ``pending`` event, 0 when none.
  It is read from storage, so it keeps growing while nothing is published,
  unlike ``sagaz_cdc_lag_seconds``, which is observed when an event *is*.
* ``sagaz_dlq_oldest_message_age_seconds``: age of the oldest event in the dead
  letter queue (since ``dead_letter_at``, else ``created_at``), 0 when empty.
* ``sagaz_dlq_depth``: events in the dead letter queue. Read from storage, it
  falls when events are replayed or purged and survives a restart.

In CDC mode with Debezium, the same poll asks Kafka Connect for the
connector's status and sets ``sagaz_cdc_connector_status`` (1 running, 0 not
or unreachable). Every replica that polls reports the same values: aggregate
with ``max``/``min``, never ``sum``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sagaz.core.outbox._worker_cdc import CDC_CONNECTOR_STATUS
from sagaz.core.outbox._worker_logging import logger
from sagaz.core.outbox._worker_metrics import OUTBOX_DLQ_DEPTH
from sagaz.core.storage.interfaces.outbox import OutboxBacklog
from sagaz.core.tenant import system_scope

if TYPE_CHECKING:
    import prometheus_client

    from sagaz.core.outbox.types import OutboxConfig
    from sagaz.core.storage.interfaces.outbox import OutboxStorage
    from sagaz.integrations.cdc import CDCSource

OUTBOX_LAG: prometheus_client.Gauge | None
DLQ_OLDEST_AGE: prometheus_client.Gauge | None

try:
    from prometheus_client import Gauge

    OUTBOX_LAG = Gauge(
        "sagaz_outbox_lag_seconds",
        "Seconds since the oldest pending outbox event was created (0 when none is pending)",
    )
    DLQ_OLDEST_AGE = Gauge(
        "sagaz_dlq_oldest_message_age_seconds",
        "Seconds since the oldest event in the dead letter queue entered it (0 when empty)",
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    OUTBOX_LAG = DLQ_OLDEST_AGE = None


def _age(since: datetime | None, now: datetime) -> float:
    if since is None:
        return 0.0
    if since.tzinfo is None:  # stored naive: UTC, as every backend writes it
        since = since.replace(tzinfo=UTC)
    return max(0.0, (now - since).total_seconds())


def record_backlog(backlog: OutboxBacklog, now: datetime | None = None) -> None:
    """Set the backlog gauges from one :meth:`OutboxStorage.get_backlog` read."""
    now = now or datetime.now(UTC)
    if OUTBOX_LAG is not None:
        OUTBOX_LAG.set(_age(backlog.oldest_pending_at, now))
    if DLQ_OLDEST_AGE is not None:
        DLQ_OLDEST_AGE.set(_age(backlog.oldest_dead_letter_at, now))
    if OUTBOX_DLQ_DEPTH is not None:
        OUTBOX_DLQ_DEPTH.set(backlog.dead_letter_count)


async def debezium_connector_running(connect_url: str, name: str) -> bool:
    """Whether Kafka Connect reports connector ``name`` and all its tasks ``RUNNING``.

    An unreachable Kafka Connect, an unknown connector or any other error counts
    as not running.
    """
    try:
        from sagaz.integrations.cdc.debezium_connect import connector_status, is_running

        return is_running(await connector_status(connect_url, name=name))
    except Exception as e:
        logger.warning(f"Debezium connector {name!r} status unavailable: {e}")
        return False


class OutboxWorkerHealthMixin:
    """Poll storage (and Kafka Connect) for the worker's health gauges."""

    storage: OutboxStorage
    broker: Any
    config: OutboxConfig
    cdc_source: CDCSource | None
    worker_id: str
    _running: bool
    _shutdown_event: asyncio.Event

    def readiness(self) -> str | None:
        """Why the worker is not ready, or ``None`` when it is (``/health/ready``, #943).

        Ready: its loop runs and its broker reports a connection (a broker without
        ``is_connected`` counts as connected).
        """
        if not self._running:
            return "the worker is not running"
        if not getattr(self.broker, "is_connected", True):
            return "the broker is not connected"
        return None

    async def poll_health_metrics(self) -> None:
        """Read the backlog (and the Debezium connector's status) once; set the gauges."""
        await self._poll_backlog()
        await self._poll_cdc_connector()

    async def _poll_backlog(self) -> None:
        try:
            with system_scope():
                backlog = await self.storage.get_backlog()
        except Exception as e:  # keep the last values; storage errors are counted elsewhere
            logger.warning(f"Worker {self.worker_id} could not read the outbox backlog: {e}")
            return
        if isinstance(backlog, OutboxBacklog):  # None: the backend does not report it
            record_backlog(backlog)

    async def _poll_cdc_connector(self) -> None:
        source = self.cdc_source
        connect_url = getattr(source, "connect_url", None)
        if source is None or source.name != "debezium" or not connect_url:
            return
        name = str(getattr(source, "connector_name", "sagaz-outbox"))
        running = await debezium_connector_running(str(connect_url), name)
        if CDC_CONNECTOR_STATUS is not None:
            CDC_CONNECTOR_STATUS.labels(source="debezium", connector=name).set(int(running))

    @asynccontextmanager
    async def _health_poll(self) -> AsyncIterator[None]:
        """Run the poll in the background while the block runs (not if the interval is 0)."""
        task = None
        if self.config.metrics_poll_interval_seconds:
            task = asyncio.create_task(self._health_poll_loop())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _health_poll_loop(self) -> None:
        interval = float(self.config.metrics_poll_interval_seconds or 0)
        while not self._shutdown_event.is_set():
            await self.poll_health_metrics()
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=interval)
            except TimeoutError:
                continue
