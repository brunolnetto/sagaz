"""Stalled-saga and waiting-saga gauges, polled from the saga log (#734, #674, #630).

A saga left ``executing`` or ``compensating`` by a crashed process is on the saga log, not
in any process's ``sagaz_saga_active_count``. :class:`SagaStallMonitor` reads the
active sagas' idle time from the saga log at a fixed interval and sets:

- ``sagaz_saga_max_idle_seconds{saga_name, status}``: seconds since the least recently
  written saga of that name in that status progressed (its last status change or step);
- ``sagaz_saga_stalled{saga_name, status}``: how many of them have not progressed for
  longer than ``stall_after`` (default 300 s);
- ``sagaz_saga_needs_attention{saga_name, status}``: how many sagas of that name are
  ``partially_committed`` or ``forward_recovery``, waiting for a person (#674).

They count orchestrated sagas; choreographed transactions have the tracker's
``stall_after`` (``sagaz.core.storage.saga_log._summary``). A series exists only while
such a saga exists. Each poll runs in ``system_scope()``, so it spans every tenant. Every
replica that runs a monitor reports the same values: aggregate them with ``max``.

The monitor is opt-in: start one per deployment, or per process next to
``start_metrics_server``, with the saga log the sagas record on (a ``SagaLogStore`` or
its URL; every backend answers the summaries)::

    monitor = SagaStallMonitor(saga_log)
    monitor.start()          # inside a running event loop
    ...
    await monitor.stop()

or ``async with SagaStallMonitor(saga_log):``. The gauges are process-wide: run one
monitor per process. A 2.x saga storage (``SagaConfig.storage``) is refused: since 3.0 it
holds no saga state.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, cast

import sagaz.core._checks as _checks
from sagaz.core.tenant import system_scope

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import prometheus_client

    from sagaz.core.storage._saga_attention import SagaAttentionRow
    from sagaz.core.storage._saga_idle import SagaIdleRow, SagaIdleSource
    from sagaz.core.storage.saga_log import SagaLogStore

logger = logging.getLogger(__name__)

#: Seconds between polls.
DEFAULT_INTERVAL = 30.0
#: Seconds without progress after which an active saga counts as stalled.
DEFAULT_STALL_AFTER = 300.0

SAGA_MAX_IDLE: prometheus_client.Gauge | None
SAGA_STALLED: prometheus_client.Gauge | None
SAGA_NEEDS_ATTENTION: prometheus_client.Gauge | None

try:
    from prometheus_client import Gauge

    SAGA_MAX_IDLE = Gauge(
        "sagaz_saga_max_idle_seconds",
        "Seconds since the least recently updated saga in this status progressed",
        ["saga_name", "status"],
    )
    SAGA_STALLED = Gauge(
        "sagaz_saga_stalled",
        "Sagas in this status with no progress for longer than stall_after",
        ["saga_name", "status"],
    )
    SAGA_NEEDS_ATTENTION = Gauge(
        "sagaz_saga_needs_attention",
        "Sagas partially_committed or in forward_recovery: waiting for a person",
        ["saga_name", "status"],
    )
except ImportError:  # pragma: no cover - prometheus-client is optional
    SAGA_MAX_IDLE = None
    SAGA_STALLED = None
    SAGA_NEEDS_ATTENTION = None


class SagaStallMonitor:
    """Polls a saga log and publishes the stalled-saga gauges.

    Args:
        saga_log: The saga log the sagas record on: a ``SagaLogStore`` (any backend, or
            a wrapper such as ``EncryptedSagaLogStore``) or its URL. A log opened from a
            URL is closed by :meth:`stop`.
        interval: Seconds between polls (default 30).
        stall_after: Seconds without progress after which a saga is stalled
            (default 300, the same rule as the choreography tracker's ``stall_after``).

    Raises:
        TypeError: If *saga_log* is a saga storage, or cannot summarize its sagas.
    """

    def __init__(
        self,
        saga_log: object,
        *,
        interval: float = DEFAULT_INTERVAL,
        stall_after: float = DEFAULT_STALL_AFTER,
    ) -> None:
        self._owned: SagaLogStore | None = None  # opened from a URL: stop() closes it
        if isinstance(saga_log, str):
            from sagaz.core.storage.saga_log import create_saga_log_store

            saga_log = self._owned = create_saga_log_store(saga_log)
        source = _source(saga_log)
        self._summary: Callable[[float], Awaitable[list[SagaIdleRow]]] = source.saga_idle_summary
        waiting = getattr(source, "saga_attention_summary", None)
        self._waiting: Callable[[], Awaitable[list[SagaAttentionRow]]] | None = (
            waiting if callable(waiting) else None
        )
        self.interval = float(_checks.number("interval", interval))
        self.stall_after = float(_checks.number("stall_after", stall_after, inclusive=True))
        self._series: set[tuple[str, str]] = set()
        self._waiting_series: set[tuple[str, str]] = set()
        self._task: asyncio.Task[None] | None = None

    async def poll(self) -> list[SagaIdleRow]:
        """Read the summaries once, across tenants, and publish them.

        Returns the active sagas' rows; the waiting ones set ``sagaz_saga_needs_attention``.
        """
        with system_scope():
            rows = await self._summary(self.stall_after)
            waiting = await self._waiting() if self._waiting is not None else None
        self._publish(rows)
        if waiting is not None:
            self._publish_waiting(waiting)
        return rows

    def _publish_waiting(self, rows: list[SagaAttentionRow]) -> None:
        if SAGA_NEEDS_ATTENTION is None:
            return
        current = set()
        for row in rows:
            labels = (row.saga_name, row.status)
            current.add(labels)
            SAGA_NEEDS_ATTENTION.labels(*labels).set(row.sagas)
        _drop((SAGA_NEEDS_ATTENTION,), self._waiting_series - current)
        self._waiting_series = current

    def _publish(self, rows: list[SagaIdleRow]) -> None:
        if SAGA_MAX_IDLE is None or SAGA_STALLED is None:
            return
        current = set()
        for row in rows:
            labels = (row.saga_name, row.status)
            current.add(labels)
            SAGA_MAX_IDLE.labels(*labels).set(row.max_idle_seconds)
            SAGA_STALLED.labels(*labels).set(row.stalled)
        self._remove(self._series - current)
        self._series = current

    def _remove(self, series: set[tuple[str, str]]) -> None:
        _drop((SAGA_MAX_IDLE, SAGA_STALLED), series)

    async def _run(self) -> None:
        while True:
            try:
                await self.poll()
            except Exception as error:  # a failed poll keeps the last values; try again
                logger.warning(f"Stalled-saga poll failed: {error!r}")
            await asyncio.sleep(self.interval)

    @property
    def running(self) -> bool:
        """Whether the polling task runs."""
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        """Poll in a background task of the running event loop (no-op if it runs)."""
        if not self.running:
            self._task = asyncio.get_running_loop().create_task(self._run())

    async def stop(self) -> None:
        """Stop polling and remove the series this monitor published."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._remove(self._series)
        self._series = set()
        _drop((SAGA_NEEDS_ATTENTION,), self._waiting_series)
        self._waiting_series = set()
        if self._owned is not None:
            await self._owned.close()

    async def __aenter__(self) -> SagaStallMonitor:
        self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()


def _source(saga_log: object) -> SagaIdleSource:
    """*saga_log*, if it can be polled."""
    from sagaz.core.storage.interfaces import SagaStorage

    if isinstance(saga_log, SagaStorage):
        msg = (
            f"SagaStallMonitor reads the saga log, not a saga storage ({type(saga_log).__name__}):"
            " since 3.0 SagaConfig.storage holds no saga state. Pass the saga log the sagas"
            " record on (SagaConfig.saga_log: a SagaLogStore or its URL)"
        )
        raise TypeError(msg)
    if not callable(getattr(saga_log, "saga_idle_summary", None)):
        msg = (
            f"{type(saga_log).__name__} cannot report stalled sagas: pass a saga_log"
            " (a SagaLogStore or its URL)"
        )
        raise TypeError(msg)
    return cast("SagaIdleSource", saga_log)


def _drop(gauges: tuple[prometheus_client.Gauge | None, ...], series: set[tuple[str, str]]) -> None:
    """Remove *series* from *gauges*: a saga name and status no longer present."""
    for labels in series:
        for gauge in gauges:
            if gauge is not None:
                with contextlib.suppress(KeyError):
                    gauge.remove(*labels)
