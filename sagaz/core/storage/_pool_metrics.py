"""The asyncpg pools sagaz creates, read on scrape (#735).

``sagaz_db_pool_available{backend, pool}`` is the number of connections that can still
be acquired: the pool's maximum size minus the connections in use, so 0 means the next
acquire waits. ``sagaz_db_pool_max{backend, pool}`` is the maximum size.

A store calls :func:`track_pool` when it has created its pool, and :func:`untrack_pool`
before it closes it. ``pool`` is the component that owns the pool (``saga``,
``outbox``, ``snapshot``, ``event_store``, ``saga_log``, or ``shared`` for the pool a
:class:`~sagaz.core.storage.manager.StorageManager` gives its saga and outbox stores),
never a DSN. Pools with the same name (two saga stores in one process) are added up.

The collector reads the pools' counters when Prometheus scrapes, with no I/O. A pool
closed without :func:`untrack_pool` is dropped at the next scrape, and only a real
asyncpg pool is tracked (not a test double).
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import TYPE_CHECKING, Protocol, cast

if TYPE_CHECKING:
    from prometheus_client.core import GaugeMetricFamily

#: The ``pool`` label values (docs/reference/metrics.md, "Signals contract").
POOLS = ("saga", "outbox", "snapshot", "event_store", "saga_log", "shared")
BACKEND = "postgresql"


class _Pool(Protocol):
    def get_size(self) -> int: ...
    def get_idle_size(self) -> int: ...
    def get_max_size(self) -> int: ...
    def is_closing(self) -> bool: ...


_tracked: dict[int, tuple[_Pool, str]] = {}
_lock = threading.Lock()


def _is_asyncpg_pool(pool: object) -> bool:
    return type(pool).__module__.split(".")[0] == "asyncpg"


def track_pool(pool: object, name: str) -> None:
    """Export *pool* as ``pool=name`` until it is closed."""
    if name not in POOLS:
        msg = f"unknown pool name {name!r}: expected one of {POOLS}"
        raise ValueError(msg)
    if not _is_asyncpg_pool(pool):
        return
    with _lock:
        _tracked[id(pool)] = (cast("_Pool", pool), name)


def untrack_pool(pool: object) -> None:
    """Stop exporting *pool* (it is being closed). Unknown pools are ignored."""
    with _lock:
        _tracked.pop(id(pool), None)


def tracked_pools() -> dict[str, int]:
    """How many open pools are exported under each name."""
    counts: dict[str, int] = {}
    for _, name in _open_pools():
        counts[name] = counts.get(name, 0) + 1
    return counts


def _open_pools() -> list[tuple[_Pool, str]]:
    """The tracked pools still open; closed ones are forgotten."""
    with _lock:
        for key, (pool, _) in list(_tracked.items()):
            if pool.is_closing():
                del _tracked[key]
        return list(_tracked.values())


def pool_sizes() -> dict[str, tuple[int, int]]:
    """``{pool name: (available, max)}`` over the open pools."""
    sizes: dict[str, tuple[int, int]] = {}
    for pool, name in _open_pools():
        maximum = pool.get_max_size()
        in_use = pool.get_size() - pool.get_idle_size()
        available, total = sizes.get(name, (0, 0))
        sizes[name] = (available + max(maximum - in_use, 0), total + maximum)
    return sizes


class PoolCollector:
    """Prometheus collector of the tracked pools."""

    def describe(self) -> Iterator[GaugeMetricFamily]:
        yield from self._families({})

    def collect(self) -> Iterator[GaugeMetricFamily]:
        yield from self._families(pool_sizes())

    @staticmethod
    def _families(sizes: dict[str, tuple[int, int]]) -> Iterator[GaugeMetricFamily]:
        from prometheus_client.core import GaugeMetricFamily

        labels = ["backend", "pool"]
        available = GaugeMetricFamily(
            "sagaz_db_pool_available",
            "Connections that can still be acquired from the pool (max size - in use)",
            labels=labels,
        )
        maximum = GaugeMetricFamily(
            "sagaz_db_pool_max", "Maximum size of the connection pool", labels=labels
        )
        for name, (free, total) in sorted(sizes.items()):
            available.add_metric([BACKEND, name], free)
            maximum.add_metric([BACKEND, name], total)
        yield available
        yield maximum


def _register() -> None:
    try:
        from prometheus_client import REGISTRY
    except ImportError:  # pragma: no cover - prometheus-client is optional
        return
    try:
        REGISTRY.register(PoolCollector())
    except ValueError:  # pragma: no cover - already registered (module reloaded)
        pass


_register()
