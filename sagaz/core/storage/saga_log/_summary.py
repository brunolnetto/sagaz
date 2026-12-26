"""Stalled and waiting orchestrated sagas on the saga log, for ``SagaStallMonitor`` (#630).

Since 3.0 the saga log is the only record of a saga's state, so the stalled-saga and
waiting-saga gauges are read from it. Every :class:`SagaLogStore
<sagaz.core.storage.saga_log.SagaLogStore>` answers ``saga_idle_summary`` and
``saga_attention_summary`` with the rows the 2.x saga storages gave:

- **Idle**: the orchestrated transactions ``executing`` or ``compensating``, per flow
  (the saga name) and status. A transaction's last write is the latest of its
  ``updated_at`` (moved by each status change) and its activities' ``started_at`` and
  ``ended_at`` (each step start, result, failure and compensation): a long saga that
  keeps completing steps is not stalled.
- **Waiting**: the orchestrated transactions ``partially_committed`` or
  ``forward_recovery``, per flow and status.

Choreographed transactions are left out, as the gauges' docs say: their status moves
only when a ``ChoreographyTracker`` records it, and the tracker reports its own stalled
transactions (``stall_after``). sagaz's reserved names are left out too.

The defaults here read through ``list_transactions`` and ``activities`` (memory, Redis):
their cost grows with the transactions in the log. SQLite and PostgreSQL answer each
summary with one query.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol

from sagaz.core.storage._reserved import is_reserved_saga_name
from sagaz.core.storage._saga_attention import WAITING_STATUSES, SagaAttentionRow, count_waiting
from sagaz.core.storage._saga_idle import ACTIVE_STATUSES, SagaIdleRow, summarize
from sagaz.core.storage.saga_log._model import Coordination

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sagaz.core.storage.saga_log._model import Activity, Transaction

__all__ = [
    "attention_summary",
    "idle_summary",
    "last_write",
]


class _Log(Protocol):
    """The reads of a ``SagaLogStore`` the defaults use (no import of ``_base``: a cycle)."""

    async def list_transactions(
        self,
        *,
        flow: str | None = None,
        coordination: str | None = None,
        status: str | None = None,
        limit: int = 1000,
    ) -> list[Transaction]: ...

    async def activities(self, transaction_id: str) -> list[Activity]: ...


#: ``list_transactions`` limit of the defaults: every matching transaction.
_ALL = 2**31 - 1


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def last_write(updated_at: datetime, activity_times: Iterable[datetime | None]) -> datetime:
    """The latest of a transaction's ``updated_at`` and its activities' times."""
    return max([_aware(updated_at), *(_aware(t) for t in activity_times if t is not None)])


def _times(activities: list[Activity]) -> list[datetime | None]:
    return [t for a in activities for t in (a.started_at, a.ended_at)]


async def _orchestrated(log: _Log, statuses: tuple[str, ...]) -> list[Transaction]:
    """The orchestrated transactions in *statuses*: one listing (Redis scans every key)."""
    found = await log.list_transactions(coordination=Coordination.ORCHESTRATED, limit=_ALL)
    return [t for t in found if t.status in statuses and not is_reserved_saga_name(t.flow)]


async def idle_summary(log: _Log, stall_after: float) -> list[SagaIdleRow]:
    """``saga_idle_summary`` through ``list_transactions`` and ``activities``."""
    from sagaz.core.tenant import tenant_scope

    active = []
    for t in await _orchestrated(log, ACTIVE_STATUSES):
        with tenant_scope(t.tenant_id):  # its own activities, in the system scope too
            activities = await log.activities(t.transaction_id)
        active.append((t.flow, t.status, last_write(t.updated_at, _times(activities))))
    return summarize(active, datetime.now(UTC), stall_after)


async def attention_summary(log: _Log) -> list[SagaAttentionRow]:
    """``saga_attention_summary`` through ``list_transactions``."""
    return count_waiting((t.flow, t.status) for t in await _orchestrated(log, WAITING_STATUSES))
