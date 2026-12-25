"""How many sagas wait for a person, per saga name and status (#674).

A saga that fails after a pivot ends ``partially_committed`` or stops in
``forward_recovery``; nothing moves it on its own (docs/reference/saga-lifecycle.md).
Every saga log implements ``saga_attention_summary`` (``sagaz.core.storage.saga_log._summary``),
and so do the memory, SQLite and PostgreSQL saga storages, for records left by 2.x.
:class:`SagaStallMonitor <sagaz.observability.monitoring.saga_stall.SagaStallMonitor>`
reads the saga log's rows into the ``sagaz_saga_needs_attention`` gauge
(docs/reference/metrics.md, "Sagas that wait for a person").

The summary covers the current scope; call it in ``system_scope()`` to span every
tenant. sagaz's own records (reserved saga names) are left out. Records a 2.x
``ChoreographyTracker`` kept in the storage count under the saga name ``choreography``
(3.0 trackers keep statuses on the saga log). A saga stops counting when its record leaves the storage
(``cleanup_completed_sagas(statuses=[...])`` or ``delete_saga_state``).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from sagaz.core.storage._reserved import is_reserved_saga_name

#: The statuses that wait for a person.
WAITING_STATUSES = ("partially_committed", "forward_recovery")
#: ``WAITING_STATUSES`` as an SQL list, for the backends' queries and partial indexes.
WAITING_STATUSES_SQL = "('partially_committed', 'forward_recovery')"


@dataclass(frozen=True)
class SagaAttentionRow:
    """The sagas of one name that wait for a person in one status.

    Attributes:
        saga_name: The sagas' name.
        status: ``"partially_committed"`` or ``"forward_recovery"``.
        sagas: How many there are.
    """

    saga_name: str
    status: str
    sagas: int


def count_waiting(sagas: Iterable[tuple[str, str]]) -> list[SagaAttentionRow]:
    """Rows from the ``(saga_name, status)`` of every saga, as the SQL backends give them."""
    counts = Counter(
        (name, status)
        for name, status in sagas
        if status in WAITING_STATUSES and not is_reserved_saga_name(name)
    )
    return [SagaAttentionRow(name, status, n) for (name, status), n in sorted(counts.items())]
