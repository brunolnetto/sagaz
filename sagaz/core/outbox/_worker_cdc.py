"""CDC mode of the outbox worker (ADR-011, #50).

In CDC mode the worker does not poll ``saga_outbox`` for new events: a
:class:`~sagaz.integrations.cdc.CDCSource` streams inserted rows from the
database's change log, and the worker publishes each one through the same path
as polled events (tenant scope, broker, ``SENT`` status, failure handling).

**Hybrid recovery.** A failed publish moves the event back to ``PENDING`` with
an ``UPDATE``, which is not a new insert, so the change stream never delivers
it again. A slow sweep therefore claims events that have been pending for
longer than ``cdc_sweep_min_age_seconds`` and processes them as polling would:
retries, events the stream missed, and anything inserted while the worker was
down. Fresh events are left to the stream, so the two paths rarely meet; when
they do (a stream lagging behind the sweep age), the event is published twice,
which the outbox's at-least-once contract already allows.
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sagaz.core.outbox._worker_failures import OutboxWorkerFailureMixin
from sagaz.core.outbox._worker_logging import logger
from sagaz.core.outbox._worker_order import by_saga
from sagaz.core.tenant import system_scope, tenant_scope

if TYPE_CHECKING:
    import prometheus_client

    from sagaz.core.outbox.types import OutboxConfig, OutboxEvent
    from sagaz.core.storage.interfaces.outbox import OutboxStorage
    from sagaz.integrations.cdc import CDCChange, CDCSource

CDC_LAG: prometheus_client.Histogram | None
CDC_EVENTS: prometheus_client.Counter | None
CDC_ERRORS: prometheus_client.Counter | None
CDC_CONNECTOR_STATUS: prometheus_client.Gauge | None

try:
    from prometheus_client import Counter, Gauge, Histogram

    CDC_LAG = Histogram(
        "sagaz_cdc_lag_seconds",
        "Time from the commit of an outbox insert to the end of its processing",
        ["source"],
        buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.2, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0),
    )
    CDC_EVENTS = Counter(
        "sagaz_cdc_events_total",
        "Outbox events received from the CDC source and processed",
        ["source"],
    )
    CDC_ERRORS = Counter(
        "sagaz_cdc_errors_total",
        "CDC errors: events whose processing raised, SENT marking and source stream failures",
        ["source", "kind"],
    )
    CDC_CONNECTOR_STATUS = Gauge(
        "sagaz_cdc_connector_status",
        "1 while the CDC source runs, 0 otherwise (pg_logical: the worker consumes the "
        "replication stream; debezium: Kafka Connect reports the connector RUNNING)",
        ["source", "connector"],
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    CDC_LAG = CDC_EVENTS = CDC_ERRORS = CDC_CONNECTOR_STATUS = None


def _set_stream_status(source: CDCSource, running: bool) -> None:
    """``sagaz_cdc_connector_status`` of a source the worker consumes itself (#736).

    Only ``pg_logical``, labelled with its replication slot: Debezium's status is
    Kafka Connect's, polled by the worker's health poll.
    """
    if CDC_CONNECTOR_STATUS is None or source.name != "pg_logical":
        return
    connector = str(getattr(source, "slot", source.name))
    CDC_CONNECTOR_STATUS.labels(source=source.name, connector=connector).set(int(running))


def _record_change(source: str, change: CDCChange, now: datetime, failed: bool) -> None:
    if (
        CDC_EVENTS is None or CDC_LAG is None or CDC_ERRORS is None
    ):  # pragma: no cover - prometheus_client is installed in tests
        return
    CDC_EVENTS.labels(source=source).inc()
    if failed:
        CDC_ERRORS.labels(source=source, kind="event").inc()
    if change.committed_at is not None:
        CDC_LAG.labels(source=source).observe(max(0.0, (now - change.committed_at).total_seconds()))


class OutboxWorkerCDCMixin(OutboxWorkerFailureMixin):
    """``run_cdc`` and ``process_changes`` for :class:`OutboxWorker` (failures: its base)."""

    config: OutboxConfig
    worker_id: str
    storage: OutboxStorage
    broker: Any
    _running: bool
    _shutdown_event: asyncio.Event
    _events_processed: int
    _on_event_published: Any

    if TYPE_CHECKING:  # provided by OutboxWorker

        async def process_batch(self, older_than_seconds: float = 0.0) -> int: ...

    async def _publish_change(self, event: OutboxEvent) -> bool:
        """Publish in the event's tenant scope; a failure goes to retry/DLQ handling."""
        with tenant_scope(event.tenant_id):
            try:
                await self.broker.publish_event(event)
                return True
            except Exception as error:
                await self._handle_publish_failure(event, error)
                return False

    async def _mark_sent(self, sent: list[OutboxEvent], source: str, started: float) -> None:
        """Mark a batch's published events SENT in one call, then record them."""
        try:
            with system_scope():
                await self.storage.mark_sent_batch([event.event_id for event in sent])
        except Exception as error:
            # Published but still PENDING: the sweep republishes them later
            # (at least once). Keep streaming rather than stop the worker.
            logger.error(f"CDC worker {self.worker_id} could not mark {len(sent)} sent: {error}")
            if CDC_ERRORS is not None:
                CDC_ERRORS.labels(source=source, kind="mark_sent").inc()
            return
        for event in sent:
            self._events_processed += 1
            self._record_published(event.event_type or "unknown", started)
            if self._on_event_published:
                await self._on_event_published(event)

    async def process_changes(self, changes: list[CDCChange], source: str = "cdc") -> int:
        """Publish a batch of captured inserts; return how many were published.

        Sagas are published concurrently, the events of one in order (#920), each in its
        tenant's scope; the ones published are marked SENT with a single storage call,
        and failures take the usual retry/DLQ path (and are swept back later). The events
        of a saga after a failed one stay PENDING and are swept back with it.
        """
        started = time.time()
        outcomes: dict[str, bool | Exception] = {}
        await asyncio.gather(
            *(
                self._publish_saga(saga, outcomes)
                for saga in by_saga(change.event for change in changes)
            )
        )
        sent = [c.event for c in changes if outcomes.get(c.event.event_id) is True]
        if sent:
            await self._mark_sent(sent, source, started)
        now = datetime.now(UTC)
        for change in changes:
            outcome = outcomes.get(change.event.event_id)
            if isinstance(outcome, Exception):
                logger.error(f"CDC event {change.event.event_id} failed: {outcome}")
            _record_change(source, change, now, failed=isinstance(outcome, Exception))
        return len(sent)

    async def _publish_saga(
        self, events: list[OutboxEvent], outcomes: dict[str, bool | Exception]
    ) -> None:
        """Publish one saga's captured *events* in order, up to the first that fails."""
        for event in events:
            try:
                outcome: bool | Exception = await self._publish_change(event)
            except Exception as error:
                outcome = error
            outcomes[event.event_id] = outcome
            if outcome is not True:
                return

    async def run_cdc(self, source: CDCSource) -> None:
        """Consume ``source`` until :meth:`stop`; sweep stale pending events meanwhile."""
        try:
            await source.start()
        except BaseException:
            _set_stream_status(source, running=False)
            raise
        _set_stream_status(source, running=True)
        consumer = asyncio.create_task(self._consume(source))
        tasks: set[asyncio.Task[Any]] = {consumer, asyncio.create_task(self._shutdown_event.wait())}
        if self.config.cdc_sweep_interval_seconds:
            tasks.add(asyncio.create_task(self._sweep_loop()))
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if consumer in done and consumer.exception() is not None:
                if CDC_ERRORS is not None:
                    CDC_ERRORS.labels(source=source.name, kind="stream").inc()
                raise consumer.exception()  # type: ignore[misc]
        finally:
            _set_stream_status(source, running=False)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await source.stop()

    async def _consume(self, source: CDCSource) -> None:
        async for batch in source.changes():
            if not batch:
                continue
            await self.process_changes(batch, source.name)
            # Acknowledge only after the whole batch was handled (published, or
            # recorded as failed for the sweep to retry): at least once.
            await source.ack(batch[-1].position)

    async def _sweep_loop(self) -> None:
        interval = float(self.config.cdc_sweep_interval_seconds or 0)
        while not self._shutdown_event.is_set():
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            try:
                with system_scope():
                    swept = await self.process_batch(
                        older_than_seconds=self.config.cdc_sweep_min_age_seconds
                    )
                if swept:
                    logger.info(f"Worker {self.worker_id} swept {swept} stale pending events")
            except Exception as e:  # keep sweeping; the stream is the main path
                logger.error(f"Worker {self.worker_id} sweep failed: {e}")
