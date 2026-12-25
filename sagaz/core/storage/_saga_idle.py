"""How long active sagas have gone without progress, per saga name (#734).

Every saga log implements ``saga_idle_summary`` (``sagaz.core.storage.saga_log._summary``),
and so do the memory, SQLite and PostgreSQL saga storages, for records left by 2.x.
:class:`SagaStallMonitor <sagaz.observability.monitoring.saga_stall.SagaStallMonitor>`
reads the saga log's rows into the ``sagaz_saga_max_idle_seconds`` and
``sagaz_saga_stalled`` gauges (docs/reference/metrics.md, "Stalled sagas").

Progress is a saga's ``updated_at``: every saved state and step update moves it. The
summary covers the current scope; call it in ``system_scope()`` to span every tenant.
sagaz's own records (reserved saga names) are left out.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Protocol, runtime_checkable

#: The statuses a saga makes progress in: one that stays in them too long is stalled.
ACTIVE_STATUSES = ("executing", "compensating")
#: ``ACTIVE_STATUSES`` as an SQL list, for the backends' queries and partial indexes.
ACTIVE_STATUSES_SQL = "('executing', 'compensating')"


@dataclass(frozen=True)
class SagaIdleRow:
    """The active sagas of one name in one status.

    Attributes:
        saga_name: The sagas' name.
        status: ``"executing"`` or ``"compensating"``.
        max_idle_seconds: Seconds since the least recently updated of them progressed.
        stalled: How many have not progressed for longer than ``stall_after``.
    """

    saga_name: str
    status: str
    max_idle_seconds: float
    stalled: int


@runtime_checkable
class SagaIdleSource(Protocol):
    """A saga log (or 2.x saga storage) that can summarize its active sagas' idle time."""

    async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
        """One row per (saga name, active status) that has at least one saga."""
        ...


def summarize(
    sagas: Iterable[tuple[str, str, datetime]], now: datetime, stall_after: float
) -> list[SagaIdleRow]:
    """Rows from ``(saga_name, status, updated_at)`` of active sagas, as the SQL backends do."""
    oldest: dict[tuple[str, str], datetime] = {}
    stalled: dict[tuple[str, str], int] = {}
    cutoff = now - timedelta(seconds=stall_after)
    for name, status, updated_at in sagas:
        key = (name, status)
        if key not in oldest or updated_at < oldest[key]:
            oldest[key] = updated_at
        stalled[key] = stalled.get(key, 0) + (updated_at < cutoff)
    return [
        SagaIdleRow(name, status, max(0.0, (now - since).total_seconds()), stalled[(name, status)])
        for (name, status), since in sorted(oldest.items())
    ]
