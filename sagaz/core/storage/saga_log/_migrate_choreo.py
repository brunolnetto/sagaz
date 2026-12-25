"""Choreography participant state of the old layout into the saga log, for ``unify``.

Each ``choreography_*`` table becomes what a :class:`SagaLogParticipantState` keeps
(ADR-041, #466, #701):

- ``choreography_actions``: an action activity of the participant, its event the result;
- ``choreography_transactions``: the participant's ``__transaction__`` marker, and the
  ``finish:`` claim, so a later end of its part returns no action a second time;
- ``choreography_deadlines``: a ``saga_deadline`` row, suspended if a stop held it;
- ``choreography_stops`` (#665): a ``__stop__`` activity, and for an answered stop the
  ``__stop_answer__`` activity of the request that won it;
- ``choreography_settled`` (#676): the ``undo:`` claim of the action, so an action the
  end of its transaction returned, or a late one already undone, is not undone again.

Nothing already in the log is overwritten: an activity is written only if its id is new,
a deadline only if the participant has none and has not ended its part (3.0 clears a
deadline when the part ends), and stops and answers are claimed (insert-if-absent).
What the log holds and differs is counted in :attr:`MigrationReport.kept`.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Protocol

from sagaz.core.storage.saga_log import _migrate_rows as rows
from sagaz.core.storage.saga_log._base import SagaLogStore
from sagaz.core.storage.saga_log._model import (
    STOP_ACTIVITY,
    STOP_ANSWER_ACTIVITY,
    STOPPED,
    TRANSACTION_MARKER,
    Activity,
    Deadline,
    LogWrite,
)
from sagaz.core.storage.saga_log._old_tables import OldTables
from sagaz.core.tenant import tenant_scope

#: The claim that makes the end of a participant's part return its actions once (#676).
FINISH = "finish:{}"
#: The claim of an action undone late, after its transaction was compensated (#676).
UNDO = "undo:{}"


class Report(Protocol):
    """What the copier counts in (``MigrationReport``)."""

    @property
    def dry_run(self) -> bool: ...

    def add(self, kind: str, n: int = 1) -> None: ...

    def keep(self, kind: str) -> None: ...


class Writer(Protocol):
    """What the copier writes through (``migrate.Unifier``)."""

    @property
    def log(self) -> SagaLogStore: ...

    @property
    def report(self) -> Report: ...

    async def activities(self, tenant: str, activities: list[Activity], kind: str) -> None: ...

    async def claim(
        self, tenant: str, participant: str, event_id: str, kind: str | None = ...
    ) -> None: ...


@dataclass(frozen=True)
class OldStop:
    """A ``choreography_stops`` row: *record* is what ``Stop.to_record()`` stored."""

    tenant_id: str
    participant: str
    stop_id: str
    correlation_id: str
    event_id: str
    record: dict[str, Any]
    answered_by: str | None
    answer: str | None
    answered_at: datetime | None

    @classmethod
    def of(cls, row: dict[str, Any]) -> OldStop:
        return cls(
            row["tenant_id"],
            row["participant"],
            str(row["stop_id"]),
            row["correlation_id"],
            row["event_id"],
            dict(rows.json_value(row["body"])),
            row.get("answered_by"),
            row.get("answer"),
            rows.when(row.get("answered_at")),
        )

    @property
    def stopped_at(self) -> datetime | None:
        return rows.when(self.record.get("stopped_at"))

    def activity(self, earlier: int) -> Activity:
        """The ``__stop__`` activity 3.0 writes for it (``_log_stops.stop_activity``);
        *earlier* counts the log's stops of the same failed event."""
        who, failed = self.participant, self.event_id
        return Activity(
            self.correlation_id,
            f"{who}:{STOP_ACTIVITY}:{failed}:{earlier}",
            who,
            STOP_ACTIVITY,
            status=STOPPED,
            attempt=max(int(self.record.get("attempts") or 1), 1),
            triggered_by=self.event_id,
            result={"stop_id": self.stop_id, **self.record},
            error=self.record.get("error_message") or None,
            started_at=self.stopped_at,
        )

    def answer_activity(self, request_id: str, kind: str) -> Activity:
        """The ``__stop_answer__`` activity of the request that won it, when it won."""
        at, who, stop_id = self.answered_at or self.stopped_at, self.participant, self.stop_id
        return Activity(
            self.correlation_id,
            f"{who}:{STOP_ANSWER_ACTIVITY}:{stop_id}",
            who,
            STOP_ANSWER_ACTIVITY,
            status=kind,
            triggered_by=request_id,
            result={"stop_id": stop_id},
            started_at=at,
            ended_at=at,
        )


def stops_in(activities: list[Activity], participant: str, name: str) -> dict[str, Activity]:
    """*participant*'s stop (or answer) activities among *activities*, by stop id."""
    return {
        str(a.result["stop_id"]): a
        for a in activities
        if a.participant == participant and a.name == name and isinstance(a.result, dict)
    }


def ended(activities: list[Activity], participant: str) -> bool:
    """True if *participant*'s marker is among *activities*: its part has ended."""
    return any(a.participant == participant and a.name == TRANSACTION_MARKER for a in activities)


def same_deadline(found: Deadline, copied: Deadline) -> bool:
    """True if the log's deadline is the copy, unchanged (not claimed, moved or resumed)."""
    return found.claimed_until is None and (
        found.due_at,
        found.event_due_at,
        found.suspended_at,
    ) == (copied.due_at, copied.event_due_at, copied.suspended_at)


class ParticipantCopier:
    """Copies the ``choreography_*`` tables through a :class:`Writer`."""

    def __init__(self, unifier: Writer) -> None:
        self.unifier = unifier
        self.log, self.report = unifier.log, unifier.report

    async def copy(self, source: OldTables) -> None:
        async for batch in source.batches("choreography_actions"):
            for row in batch:
                await self.unifier.activities(row["tenant_id"], [rows.action(row)], "actions")
        async for batch in source.batches("choreography_transactions"):
            for row in batch:
                await self.unifier.activities(row["tenant_id"], [rows.marker(row)], "markers")
                finish = FINISH.format(row["correlation_id"])
                await self.unifier.claim(row["tenant_id"], row["participant"], finish, None)
        await self.recovery(source)

    async def recovery(self, source: OldTables) -> None:
        """Deadlines, stops and settled actions: what forward recovery and undo need."""
        async for batch in source.batches("choreography_deadlines"):
            for row in batch:
                await self.deadline(row["tenant_id"], rows.deadline(row))
        async for batch in source.batches("choreography_stops"):
            for row in batch:
                await self.stop(OldStop.of(row))
        async for batch in source.batches("choreography_settled"):
            for row in batch:
                undo = UNDO.format(row["event_id"])
                await self.unifier.claim(row["tenant_id"], row["participant"], undo, "settled")

    async def deadline(self, tenant: str, copied: Deadline) -> None:
        self.report.add("deadlines")
        if self.report.dry_run:
            return
        with tenant_scope(tenant):
            found = await self.log.deadline(copied.owner, copied.transaction_id)
            if found is None:
                if ended(await self.log.activities(copied.transaction_id), copied.owner):
                    self.report.keep("deadlines")  # 3.0 ended the part and cleared it
                    return
                # A write sets a deadline running: its suspension is set after it.
                await self.log.write(LogWrite(deadline=copied, guard=copied.owner))
                found = replace(copied, suspended_at=None)
            if same_deadline(found, replace(copied, suspended_at=None)):
                await self._suspend(copied)  # the copy, written now or by a run cut short
            elif not same_deadline(found, copied):
                self.report.keep("deadlines")

    async def _suspend(self, copied: Deadline) -> None:
        if copied.suspended_at is not None:
            await self.log.suspend_deadline(
                copied.owner, copied.transaction_id, copied.suspended_at
            )

    async def stop(self, found: OldStop) -> None:
        self.report.add("stops")
        if self.report.dry_run:
            return
        with tenant_scope(found.tenant_id):
            activities = await self.log.activities(found.correlation_id)
            have = stops_in(activities, found.participant, STOP_ACTIVITY)
            if found.stop_id not in have:
                earlier = [a for a in have.values() if a.triggered_by == found.event_id]
                await self.log.claim_activity(found.activity(len(earlier)))
            if found.answered_by is None:
                return
            kind = found.answer or ""
            stored = await self.log.claim_activity(found.answer_activity(found.answered_by, kind))
            if (stored.triggered_by, stored.status) != (found.answered_by, kind):
                self.report.keep("stop answers")
