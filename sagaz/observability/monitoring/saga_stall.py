"""Stalled-saga and waiting-saga gauges, polled from saga storage (#734, #674).

A saga left ``executing`` or ``compensating`` by a crashed process is in storage, not
in any process's ``sagaz_saga_active_count``. :class:`SagaStallMonitor` reads the
active sagas' idle time from storage at a fixed interval and sets:

- ``sagaz_saga_max_idle_seconds{saga_name, status}``: seconds since the least recently
  updated saga of that name in that status progressed (its ``updated_at``);
- ``sagaz_saga_stalled{saga_name, status}``: how many of them have not progressed for
  longer than ``stall_after`` (default 300 s);
- ``sagaz_saga_needs_attention{saga_name, status}``: how many sagas of that name are
  ``partially_committed`` or ``forward_recovery``, waiting for a person (#674), when the
  storage implements ``saga_attention_summary`` (memory, SQLite, PostgreSQL).

A series exists only while such a saga exists. Each poll is one aggregate query over an
index of the active sagas, and one over an index of the waiting ones, run in
``system_scope()`` so they span every tenant. Every replica that runs a monitor reports
the same values: aggregate them with ``max``.

The monitor is opt-in: start one per deployment, or per process next to
``start_metrics_server``, with a storage that implements ``saga_idle_summary`` (the
memory, SQLite and PostgreSQL saga storages do; Redis does not)::

    monitor = SagaStallMonitor(storage)
    monitor.start()          # inside a running event loop
    ...
    await monitor.stop()

or ``async with SagaStallMonitor(storage):``. The gauges are process-wide: run one
monitor per process.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING

import sagaz.core._checks as _checks
from sagaz.core.tenant import system_scope

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import prometheus_client

    from sagaz.core.storage._saga_attention import SagaAttentionRow
    from sagaz.core.storage._saga_idle import SagaIdleRow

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
    """Polls a saga storage and publishes the stalled-saga gauges.

    Args:
        storage: A saga storage with ``saga_idle_summary`` (memory, SQLite,
            PostgreSQL, or a wrapper that delegates to one).
        interval: Seconds between polls (default 30).
        stall_after: Seconds without progress after which a saga is stalled
            (default 300, the same rule as the choreography tracker's ``stall_after``).

    Raises:
        TypeError: If *storage* cannot summarize its active sagas.
    """

    def __init__(
        self,
        storage: object,
        *,
        interval: float = DEFAULT_INTERVAL,
        stall_after: float = DEFAULT_STALL_AFTER,
    ) -> None:
        summary = getattr(storage, "saga_idle_summary", None)
        if not callable(summary):
            msg = (
                f"{type(storage).__name__} cannot report stalled sagas: it has no "
                "saga_idle_summary (the memory, SQLite and PostgreSQL saga storages have it)"
            )
            raise TypeError(msg)
        self._summary: Callable[[float], Awaitable[list[SagaIdleRow]]] = summary
        waiting = getattr(storage, "saga_attention_summary", None)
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

    async def __aenter__(self) -> SagaStallMonitor:
        self.start()
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.stop()


def _drop(gauges: tuple[prometheus_client.Gauge | None, ...], series: set[tuple[str, str]]) -> None:
    """Remove *series* from *gauges*: a saga name and status no longer present."""
    for labels in series:
        for gauge in gauges:
            if gauge is not None:
                with contextlib.suppress(KeyError):
                    gauge.remove(*labels)
