"""After ``unify``: is everything the old layout holds in the unified log? (ADR-041, #698).

:func:`check` reads the old layout again and looks each item up in the log, without
writing. It reports what is missing by kind; an empty result means every transaction,
event, activity, deadline, stop and snapshot is there. A deadline of a participant that
ended its part since (3.0 clears it then) is not missing. Deliveries and settled actions
are not checked: the log can only test one by claiming it, which would write.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

from sagaz.core._choreography_status import RECORD_NAME
from sagaz.core.storage._reserved import is_reserved_saga_name
from sagaz.core.storage.interfaces.saga import SagaStorage
from sagaz.core.storage.saga_log import _migrate_choreo as choreo
from sagaz.core.storage.saga_log import _migrate_rows as rows
from sagaz.core.storage.saga_log._base import SagaLogStore
from sagaz.core.storage.saga_log._model import (
    STOP_ACTIVITY,
    STOP_ANSWER_ACTIVITY,
    Activity,
    LogWrite,
    SnapshotKind,
)
from sagaz.core.storage.saga_log._old_tables import OldTables, streams
from sagaz.core.tenant import system_scope, tenant_scope


class _Checker:
    def __init__(self, log: SagaLogStore) -> None:
        self.log, self.missing = log, Counter[str]()

    async def transaction(self, tenant: str, batch: LogWrite, kind: str) -> None:
        assert batch.transaction is not None
        with tenant_scope(tenant):
            found = await self.log.get_transaction(batch.transaction.transaction_id)
        if found is None:
            self.missing[kind] += 1

    async def stream(self, stream: list[dict[str, Any]]) -> None:
        tenant, tid = stream[0]["tenant_id"], stream[0]["saga_id"]
        wanted = {rows.lifecycle(r).event_id for r in stream}
        with tenant_scope(tenant):
            have = {e.event_id for e in await self.log.events(tid)}
        self.missing["events"] += len(wanted - have)

    async def activity(self, tenant: str, expected: Activity, kind: str) -> None:
        with tenant_scope(tenant):
            have = {a.activity_id for a in await self.log.activities(expected.transaction_id)}
        if expected.activity_id not in have:
            self.missing[kind] += 1

    async def deadline(self, row: dict[str, Any]) -> None:
        participant, tid = row["participant"], row["correlation_id"]
        with tenant_scope(row["tenant_id"]):
            found = await self.log.deadline(participant, tid)
            if found is None and not choreo.ended(await self.log.activities(tid), participant):
                self.missing["deadlines"] += 1

    async def stop(self, row: dict[str, Any]) -> None:
        expected = choreo.OldStop.of(row)
        with tenant_scope(expected.tenant_id):
            activities = await self.log.activities(expected.correlation_id)
        who = expected.participant
        if expected.stop_id not in choreo.stops_in(activities, who, STOP_ACTIVITY):
            self.missing["stops"] += 1
        elif expected.answered_by is not None and expected.stop_id not in choreo.stops_in(
            activities, who, STOP_ANSWER_ACTIVITY
        ):
            self.missing["stop answers"] += 1

    async def snapshot(self, tenant: str, tid: str, kind: SnapshotKind) -> None:
        with tenant_scope(tenant):
            found = await self.log.latest_snapshot(tid, kind)
        if found is None:
            self.missing["snapshots"] += 1


async def check(saga_storage: SagaStorage, log: SagaLogStore, source: OldTables) -> Counter[str]:
    """What *log* misses of *saga_storage* and *source*, by kind: empty if nothing."""
    checker = _Checker(log)
    with system_scope():
        async for record in saga_storage.export_all():
            name, tenant = record.get("saga_name"), record.get("tenant_id") or "default"
            if name == RECORD_NAME:
                await checker.transaction(
                    tenant, rows.choreographed(record), "choreographed transactions"
                )
            elif not is_reserved_saga_name(name):
                await checker.transaction(
                    tenant, rows.orchestrated(record), "orchestrated transactions"
                )
    await _check_tables(checker, source)
    return +checker.missing


async def _check_tables(checker: _Checker, source: OldTables) -> None:
    async for stream in streams(source):
        await checker.stream(stream)
    async for batch in source.batches("choreography_actions"):
        for row in batch:
            await checker.activity(row["tenant_id"], rows.action(row), "actions")
    async for batch in source.batches("choreography_transactions"):
        for row in batch:
            await checker.activity(row["tenant_id"], rows.marker(row), "markers")
    async for batch in source.batches("choreography_deadlines"):
        for row in batch:
            await checker.deadline(row)
    async for batch in source.batches("choreography_stops"):
        for row in batch:
            await checker.stop(row)
    await _check_snapshots(checker, source)


async def _check_snapshots(checker: _Checker, source: OldTables) -> None:
    async for batch in source.batches("saga_event_snapshots"):
        for row in batch:
            await checker.snapshot(row["tenant_id"], row["saga_id"], SnapshotKind.PROJECTION)
    async for batch in source.batches("saga_snapshots"):
        for row in batch:
            snapshot = rows.replay(row)
            await checker.snapshot(snapshot.tenant_id, snapshot.transaction_id, SnapshotKind.REPLAY)
