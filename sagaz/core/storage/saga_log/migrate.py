"""Copy the old storage layout into the unified saga log (ADR-041, #464, #698).

``unify(saga_storage, log, old_tables)`` reads, from the database the old layout is in:

- sagas and their steps (any saga storage, through ``export_all()``), including
  the 2.x ``ChoreographyTracker``'s records, but not sagaz's own records (``__sagaz_``
  names), which stay in the saga storage;
- the ADR-033 event store (``saga_events``, ``saga_event_snapshots``);
- choreography participant state (``choreography_*``, stops and settled actions
  included: :mod:`._migrate_choreo`), the outbox consumers' ``consumer_inbox`` and the
  replay snapshots (``saga_snapshots``);

and writes them into the unified tables of the same database or another. The old tables
are read a batch at a time (:func:`open_old_tables`) and left untouched. Running it again
changes nothing already in the log: transactions are inserted once, activities and stops
only if new, deadlines only where the participant has none and has not ended its part,
deliveries are claimed once, and a transaction's log is only filled while empty; so a
run that stopped part way is finished by running it again, and a run after 3.0 processes
wrote keeps what they wrote. What the log holds and differs from the old row is counted
in :attr:`MigrationReport.kept`. :func:`check` then confirms the log holds everything.
Copied events keep ``occurred_at``; their ``recorded_at`` (#747) is the copy's time.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from sagaz.core._choreography_status import RECORD_NAME
from sagaz.core.events import SagaEvent
from sagaz.core.storage._reserved import is_reserved_saga_name
from sagaz.core.storage.saga_log import _migrate_rows as rows
from sagaz.core.storage.saga_log._base import SagaLogStore
from sagaz.core.storage.saga_log._migrate_check import check
from sagaz.core.storage.saga_log._migrate_choreo import ParticipantCopier
from sagaz.core.storage.saga_log._model import (
    ORCHESTRATOR,
    Activity,
    Coordination,
    LogWrite,
    Snapshot,
    Transaction,
)
from sagaz.core.storage.saga_log._old_tables import (
    OLD_TABLES,
    ListedOldTables,
    OldTables,
    open_old_tables,
    read_old_tables,
    streams,
)
from sagaz.core.tenant import system_scope, tenant_scope

__all__ = [
    "OLD_TABLES",
    "MigrationReport",
    "OldTables",
    "check",
    "open_old_tables",
    "read_old_tables",
    "unify",
]


@dataclass
class MigrationReport:
    """What was (or, in a dry run, would be) copied, by kind.

    *progress*, if given, is called with a kind and its count every ``progress_every``
    items of that kind, so a long run shows it is moving. *kept* counts, by kind, the
    rows the log already held with other values (written by 3.0 since an earlier copy):
    they were left as they are.
    """

    counts: Counter[str] = field(default_factory=Counter)
    kept: Counter[str] = field(default_factory=Counter)
    dry_run: bool = False
    progress: Callable[[str, int], None] | None = None
    progress_every: int = 1000

    def add(self, kind: str, n: int = 1) -> None:
        before = self.counts[kind]
        self.counts[kind] += n
        if (
            self.progress
            and before // self.progress_every < self.counts[kind] // self.progress_every
        ):
            self.progress(kind, self.counts[kind])

    def keep(self, kind: str) -> None:
        self.kept[kind] += 1


class Unifier:
    """Copies old-layout rows into a :class:`SagaLogStore` (see :func:`unify`)."""

    def __init__(self, log: SagaLogStore, report: MigrationReport) -> None:
        self.log, self.report = log, report

    async def _write(self, tenant: str, batch: LogWrite, kind: str, kept: str = "") -> None:
        self.report.add(kind)
        if self.report.dry_run:
            return
        with tenant_scope(tenant):
            if batch.events and await self.log.events(batch.events[0].transaction_id):
                batch.events = []  # this transaction's log was already copied
            batch.activities = await self._new(batch.activities, kept or kind)
            await self.log.write(batch)

    async def _new(self, activities: list[Activity], kind: str) -> list[Activity]:
        """The *activities* the log does not hold yet; the others are left as they are."""
        held: dict[str, Activity] = {}
        for tid in {a.transaction_id for a in activities}:
            held.update({a.activity_id: a for a in await self.log.activities(tid)})
        new = []
        for activity in activities:
            found = held.get(activity.activity_id)
            if found is None:
                new.append(activity)
            elif found.status != activity.status:
                self.report.keep(kind)
        return new

    async def activities(self, tenant: str, activities: list[Activity], kind: str) -> None:
        await self._write(tenant, LogWrite(activities=activities), kind)

    async def sagas(self, records: AsyncIterator[dict[str, Any]]) -> None:
        async for record in records:
            name = record.get("saga_name")
            tenant = record.get("tenant_id") or "default"
            if is_reserved_saga_name(name):
                continue  # sagaz's own records (versions, tenants, keys...) stay where they are
            if name == RECORD_NAME:
                await self._write(tenant, rows.choreographed(record), "choreographed transactions")
            else:
                batch = rows.orchestrated(record)
                await self._write(tenant, batch, "orchestrated transactions", "steps")

    async def event_store(self, source: OldTables) -> None:
        """Copy each saga's event stream, whole, in sequence."""
        async for stream in streams(source):
            await self._stream(stream)

    async def _stream(self, stream: list[dict[str, Any]]) -> None:
        tenant, tid = stream[0]["tenant_id"], stream[0]["saga_id"]
        events = [rows.lifecycle(r) for r in sorted(stream, key=lambda r: r["sequence"])]
        first = SagaEvent.from_dict(rows.json_value(stream[0]["body"]))
        status = rows.status_from(events)
        transaction = Transaction(
            tid,
            first.saga_name or "unknown",
            Coordination.ORCHESTRATED,
            status=status,
            initiator=ORCHESTRATOR,
            started_at=events[0].occurred_at,
            ended_at=events[-1].occurred_at if status in rows.FINISHED else None,
        )
        await self._write(tenant, LogWrite(transaction=transaction, events=events), "event streams")

    async def participant_state(self, source: OldTables) -> None:
        await ParticipantCopier(self).copy(source)

    async def deliveries(self, source: OldTables) -> None:
        async for batch in source.batches("choreography_deliveries"):
            for r in batch:
                await self.claim(r["tenant_id"], r["participant"], r["event_id"])
        async for batch in source.batches("consumer_inbox"):
            for r in batch:
                # Each row keeps its tenant (#796); an inbox from before tenancy has none.
                await self.claim(
                    r.get("tenant_id") or "default", r["consumer_name"], str(r["event_id"])
                )

    async def claim(
        self, tenant: str, participant: str, event_id: str, kind: str | None = "deliveries"
    ) -> None:
        """Claim *event_id* for *participant*; counted as *kind*, unless ``None``."""
        if kind is not None:
            self.report.add(kind)
        if not self.report.dry_run:
            with tenant_scope(tenant):
                await self.log.claim_delivery(participant, event_id)

    async def snapshots(self, source: OldTables) -> None:
        async for batch in source.batches("saga_event_snapshots"):
            for r in batch:
                await self._save(rows.projection(r))
        async for batch in source.batches("saga_snapshots"):
            for r in batch:
                await self._save(rows.replay(r))

    async def _save(self, snapshot: Snapshot) -> None:
        self.report.add("snapshots")
        if not self.report.dry_run:
            with tenant_scope(snapshot.tenant_id):
                await self.log.save_snapshot(snapshot)


async def unify(
    saga_storage: Any,
    log: SagaLogStore,
    old_tables: OldTables | Mapping[str, list[dict[str, Any]]],
    *,
    dry_run: bool = False,
    progress: Callable[[str, int], None] | None = None,
) -> MigrationReport:
    """Copy *saga_storage*'s sagas and the *old_tables* rows into *log*.

    *old_tables* is read a batch at a time (:func:`open_old_tables`); a mapping of rows
    in memory works too. An interrupted run can be run again: what it copied is skipped
    or rewritten to the same values, and the rest is copied.
    """
    source = old_tables if isinstance(old_tables, OldTables) else ListedOldTables(old_tables)
    report = MigrationReport(dry_run=dry_run, progress=progress)
    unifier = Unifier(log, report)
    with system_scope():
        await unifier.sagas(saga_storage.export_all())
    await unifier.event_store(source)
    await unifier.participant_state(source)
    await unifier.deliveries(source)
    await unifier.snapshots(source)
    return report
