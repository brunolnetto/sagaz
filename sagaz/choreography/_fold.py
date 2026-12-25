"""The tracker's incremental fold of a transaction (#738).

**On the unified saga log.** The tracker used to read and fold a transaction's whole
log for every event it observed: O(n) rows per event, O(n²) per transaction. It now
keeps, per transaction, the status folded so far and the last log ``sequence`` folded,
and reads only the entries after it. A fold applies the entries one at a time, in
sequence order, so folding the entries after *s* onto the fold of those up to *s* makes
the same calls in the same order as folding them all: the status is the same. That holds
for causal order too (#748): an effect logged before its cause is put after it when the
cause is folded, whichever read brings the cause.

A cached fold is checked before it is used: the transaction row must be the one it was
folded from (same ``started_at``), and the read starts at the last entry folded, which
must still be there with the same event id. Otherwise the transaction is folded again
from its first entry: the cache can be slow, never wrong. A
second tracker, or a restart, never makes the cache wrong: the log only grows, and the
entries another tracker adds (its lifecycle entries) are read and skipped. The cache
holds at most :data:`FOLD_LIMIT` transactions (the tracker's ``max_transactions``), the
least recently observed leaving first, and an ended one leaves after the tracker's
retention grace (#739); one that left is folded again from the start at its next event.

**On a saga storage.** The status record kept every event, so each event rewrote a
record that grew with the transaction. It now keeps at most :data:`STORED_EVENTS` of
them, the latest, plus the events that decide the status and its times (see
:func:`stored_events`), and ``event_count``, the number of events folded. Every fact
the status is derived from (failure, compensations, pivots, participants, completion)
is kept whole, so the status does not depend on the cap.
"""

from __future__ import annotations

import copy
from collections import OrderedDict
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Generic, Protocol, TypeVar

from sagaz.choreography._causal import CAUSE_PENDING, append, start_at
from sagaz.choreography._transaction_hooks import Change
from sagaz.choreography._transaction_hooks import TransactionStatus as Announced
from sagaz.choreography.events import COMPENSATE, COMPENSATED, PIVOTED, Event
from sagaz.core.storage.saga_log._model import RECOVERY_EVENTS

if TYPE_CHECKING:
    from sagaz.core.storage.saga_log import SagaLogStore
    from sagaz.core.storage.saga_log._model import LogEvent, Transaction

#: Transactions whose fold a tracker keeps between events (least recently observed out).
FOLD_LIMIT = 10_000
#: The latest events a status record in a saga storage keeps, besides the anchors.
STORED_EVENTS = 100
#: The log kind of the tracker's own status changes: not folded.
_LIFECYCLE = "lifecycle"


class Folded(Protocol):
    """What the fold needs of a ``tracker.TransactionStatus`` (no import: no cycle)."""

    def apply(
        self, event: Event, completion_events: frozenset[str], recorded_at: datetime | None = None
    ) -> None: ...


S = TypeVar("S", bound=Folded)


@dataclass
class Fold(Generic[S]):
    """A transaction's status folded from its log entries up to ``sequence``."""

    status: S
    sequence: int = 0
    #: The event id of the entry at ``sequence``: it must still be there to go on.
    last_id: str | None = None
    #: The transaction row's ``started_at`` when it was folded, if the row was known.
    started_at: datetime | None = None


async def fold_log(
    log: SagaLogStore,
    correlation_id: str,
    completion_events: frozenset[str],
    new: Callable[[str, str], S],
    fold: Fold[S] | None = None,
) -> Fold[S] | None:
    """*fold* moved on by the log entries after its ``sequence``; from the start without one.

    *new* makes an empty status from the correlation id and the tenant. ``None`` if the
    transaction has no entry. The read starts at the last entry folded, which must
    still be the one folded: otherwise the log is not the one *fold* came from, and
    the transaction is folded again from the start.
    """
    from sagaz.choreography.state.saga_log import from_log_event

    after = fold.sequence - 1 if fold is not None else 0
    entries = await log.events(correlation_id, after_sequence=after)
    if fold is not None:
        if not _follows(fold, entries):
            return await fold_log(log, correlation_id, completion_events, new)
        entries = entries[1:]
    elif not entries:
        return None
    else:
        fold = Fold(new(correlation_id, entries[0].tenant_id))
    for entry in entries:
        if entry.kind != _LIFECYCLE:  # the tracker's own status changes
            fold.status.apply(from_log_event(entry), completion_events)
        fold.sequence, fold.last_id = entry.sequence, entry.event_id
    return fold


def _follows(fold: Fold[S], entries: list[LogEvent]) -> bool:
    """Whether *entries*, read from *fold*'s last entry on, start with that entry."""
    return bool(entries) and (entries[0].sequence, entries[0].event_id) == (
        fold.sequence,
        fold.last_id,
    )


class LogFolds(Generic[S]):
    """The tracker's folds of the transactions it observes on the log, by tenant and id."""

    def __init__(self, new: Callable[[str, str], S], limit: int = FOLD_LIMIT) -> None:
        self._new = new
        self._limit = limit
        self._folds: OrderedDict[tuple[str, str], Fold[S]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._folds)

    def forget(self, key: tuple[str, str]) -> None:
        """Drop the fold of *key* (tenant, transaction id), if held: it ended (#739)."""
        self._folds.pop(key, None)

    async def status(
        self, log: SagaLogStore, transaction: Transaction, completion_events: frozenset[str]
    ) -> S | None:
        """*transaction*'s status folded from its log, reading only what is new.

        The status returned is the cached one: the caller copies it before handing
        it out.
        """
        key = (transaction.tenant_id, transaction.transaction_id)
        cached = self._folds.pop(key, None)
        if cached is not None and cached.started_at != transaction.started_at:
            cached = None  # another transaction under the same id: fold it afresh
        fold = await fold_log(log, transaction.transaction_id, completion_events, self._new, cached)
        if fold is None:
            return None
        fold.started_at = transaction.started_at
        self._folds[key] = fold
        while len(self._folds) > self._limit:
            self._folds.popitem(last=False)
        return fold.status


class Reported(Announced, Protocol):
    """What :func:`change` copies of a ``tracker.TransactionStatus``."""

    events: list[dict[str, Any]]
    pivots: list[dict[str, Any]]
    compensated_by: dict[str, dict[str, Any]]
    stops: dict[str, dict[str, Any]]
    answers: dict[str, dict[str, Any]]


def change(started: bool, before: str | None, status: Reported) -> Change | None:
    """What observing an event did, for the listeners, if anything (#563).

    Nothing when the transaction neither started nor changed status. Else a copy of
    *status*: the tracker keeps folding the original while the listeners are told.
    """
    if not started and before == status.status:
        return None
    copied = copy.copy(status)
    copied.events, copied.participants = list(status.events), list(status.participants)
    copied.pivots, copied.compensated_by = list(status.pivots), dict(status.compensated_by)
    copied.stops, copied.answers = dict(status.stops), dict(status.answers)
    return Change(started, before, copied)


def stored_events(
    events: list[dict[str, Any]], completion_events: Collection[str]
) -> list[dict[str, Any]]:
    """The events a status record keeps: the latest :data:`STORED_EVENTS`, and the anchors.

    Anchors decide ``started_at``, ``ended_at`` and the initiators however many events
    follow: the uncaused events, the compensation orders and reports, the pivot notices,
    the forward recovery events and the completion events. The events kept stay in causal order. Once some are
    dropped, none is marked ``cause_pending``: a cause dropped cannot be told from one
    never seen (see :func:`extend`).
    """
    if len(events) <= STORED_EVENTS:
        return events
    cut = len(events) - STORED_EVENTS
    kept = [e for i, e in enumerate(events) if i >= cut or _anchor(e, completion_events)]
    return unmarked(kept)


def extend(
    events: list[dict[str, Any]], new: dict[str, Any], dropped: bool
) -> list[dict[str, Any]]:
    """*events* with *new*, in causal order; without the marks if events were *dropped*."""
    ordered = append(events, new)
    return unmarked(ordered) if dropped else ordered


def started_at(events: list[dict[str, Any]], before: str | None, dropped: bool) -> str | None:
    """When the transaction started: kept from *before* if *events* tell none, once dropped."""
    return start_at(events) or (before if dropped else None)


def unmarked(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """*events* without their ``cause_pending`` marks (the marked ones copied)."""
    if not any(CAUSE_PENDING in e for e in events):
        return events
    return [{k: v for k, v in e.items() if k != CAUSE_PENDING} for e in events]


def _anchor(event: dict[str, Any], completion_events: Collection[str]) -> bool:
    kind = event.get("event_type")
    if event.get("causation_id") is None:
        return True
    control = kind in (COMPENSATE, COMPENSATED, PIVOTED) or kind in RECOVERY_EVENTS
    return control or kind in completion_events
