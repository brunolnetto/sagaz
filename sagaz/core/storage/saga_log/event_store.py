"""The ADR-033 event store as a view on the unified saga log (ADR-041 phase 2, #465).

An orchestrated saga with ``storage_layout = "unified"`` records through this
adapter. Each lifecycle event becomes **one** atomic ``LogWrite``:

- the event itself, appended to ``saga_log_event`` (kind ``lifecycle``);
- the step's ``saga_activity`` (status, attempt, region, result, error,
  duration) for step events;
- the transaction's ``saga_transaction`` row: inserted on ``SagaStarted``, and
  moved through ``executing`` → ``compensating`` → ``completed`` /
  ``rolled_back`` / ``partially_committed`` / ``failed``, or ``executing`` →
  ``forward_recovery`` (open: context written, no ``ended_at``), then back to
  ``executing`` (``SagaResumed``) or to ``completed`` / ``partially_committed``
  (``SagaResolved``) or ``compensating`` (``CompensationStarted`` with ``ordered_by``,
  #974), with version-checked status changes
  (docs/reference/saga-lifecycle.md).

So the current state and the log are written together and cannot diverge.
Reading returns the lifecycle events as ``SagaEvent``s, which is what the
projection, the recorder and ``sagaz event-log`` consume.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sagaz.core.events import (
    RESOLUTIONS,
    CompensationStarted,
    SagaCompleted,
    SagaEvent,
    SagaFailed,
    SagaPartiallyCommitted,
    SagaResolved,
    SagaResumed,
    SagaRolledBack,
    SagaStarted,
    SagaStoppedForRecovery,
    StepCompensated,
    StepCompensationFailed,
    StepExecuted,
    StepFailed,
)
from sagaz.core.storage.event_store._base import SagaEventStore, SagaSnapshot
from sagaz.core.storage.saga_log._base import SagaLogStore
from sagaz.core.storage.saga_log._model import (
    ORCHESTRATOR,
    Activity,
    Coordination,
    EventKind,
    LogEvent,
    LogWrite,
    NotAwaitingRecoveryError,
    Snapshot,
    SnapshotKind,
    StatusChange,
    Transaction,
    ended_at,
)
from sagaz.kernel._journal import RECORD

if TYPE_CHECKING:
    from sagaz.core.outbox.publication import Publication

#: Transaction status after each saga-level event.
_STATUS: dict[type[SagaEvent], str] = {
    CompensationStarted: "compensating",
    SagaCompleted: "completed",
    SagaRolledBack: "rolled_back",
    SagaFailed: "failed",
    SagaPartiallyCommitted: "partially_committed",
    SagaStoppedForRecovery: "forward_recovery",
    SagaResumed: "executing",
}
#: The events that leave ``forward_recovery``, and only it: the first operator wins (#715).
_RECOVERY_EXITS = (SagaResumed, SagaResolved)
#: Statuses a saga does not leave: the row gets ``ended_at`` and the context.
_ENDED = frozenset({"completed", "rolled_back", "partially_committed", "failed"})
#: Open statuses that still write the context: a person, or a later resume, needs it.
_STOPPED = frozenset({"forward_recovery"})
#: Activity status after each step-level event.
_ACTIVITY: dict[type[SagaEvent], str] = {
    StepExecuted: "completed",
    StepFailed: "failed",
    StepCompensated: "compensated",
    StepCompensationFailed: "compensation_failed",
}


def _status_of(event: SagaEvent) -> str | None:
    """The transaction status *event* moves to, or None when it moves none."""
    if isinstance(event, SagaResolved):
        if event.resolution not in RESOLUTIONS:
            msg = f"SagaResolved.resolution must be one of {RESOLUTIONS}, not {event.resolution!r}"
            raise ValueError(msg)
        return event.resolution
    return _STATUS.get(type(event))


def _leaves_recovery(event: SagaEvent) -> bool:
    """A person's decision on a stopped saga: a resume, a resolution, a compensation (#974)."""
    ordered = isinstance(event, CompensationStarted) and bool(event.ordered_by)
    return ordered or isinstance(event, _RECOVERY_EXITS)


def _check_awaiting(event: SagaEvent, current: Transaction | None) -> None:
    """Refuse a resume or a resolution unless the transaction is in ``forward_recovery``."""
    if current is None or current.status != "forward_recovery":
        found = None if current is None else current.status
        msg = f"{event.event_type} of {event.saga_id}: its status is {found}, not forward_recovery"
        raise NotAwaitingRecoveryError(msg)


def _to_log_event(event: SagaEvent, participant: str) -> LogEvent:
    return LogEvent(
        transaction_id=event.saga_id,
        event_type=event.event_type,
        kind=EventKind.LIFECYCLE,
        event_id=event.event_id,
        source=participant,
        payload={**event.payload, "saga_name": event.saga_name, "metadata": event.metadata},
        occurred_at=event.occurred_at,
        event_version=event.event_version,
        tenant_id=event.tenant_id,
    )


def _to_saga_event(entry: LogEvent) -> SagaEvent:
    payload = dict(entry.payload)
    return SagaEvent.from_dict(
        {
            "event_type": entry.event_type,
            "saga_id": entry.transaction_id,
            "event_id": entry.event_id,
            "occurred_at": entry.occurred_at.isoformat(),
            "sequence": entry.sequence,
            "saga_name": payload.pop("saga_name", ""),
            "tenant_id": entry.tenant_id,
            "event_version": entry.event_version,
            "metadata": payload.pop("metadata", None) or {},
            "payload": payload,
        }
    )


class SagaLogEventStore(SagaEventStore):
    """Records and reads orchestrated saga events on a :class:`SagaLogStore`.

    Args:
        log: The unified saga log.
        participant: Who runs the steps (``Activity.participant`` and the
            events' ``source``): the service name. Defaults to ``"orchestrator"``.
        publication: The lifecycle events to publish. Each selected one is queued
            in the outbox in the same ``LogWrite`` as its transition (#703).
    """

    authoritative = True  # the saga's record of truth: a failed write fails the saga (#688)

    def __init__(
        self,
        log: SagaLogStore,
        participant: str = ORCHESTRATOR,
        *,
        publication: Publication | None = None,
    ) -> None:
        self.log = log
        self.participant = participant
        self.publication = publication
        # The context a transaction accumulates (initial context + step
        # results), written to saga_transaction when the saga ends.
        self._contexts: dict[str, dict[str, Any]] = {}

    def keep_context(self, saga_id: str, context: dict[str, Any]) -> None:
        """Write *context* when *saga_id*'s run ends: a run picked up after a restart (#716).

        A run accumulates its context here from ``SagaStarted`` or ``SagaResumed``; one
        continued by another process recorded neither, so the engine gives it back.
        """
        self._contexts[saga_id] = dict(context)

    def keep_changes(self, saga_id: str, changes: dict[str, Any]) -> None:
        """Add what a step or a hook changed to the context written at the end (#1120)."""
        if saga_id in self._contexts:
            self._contexts[saga_id].update(changes)

    async def step_started(self, saga_id: str, step_name: str, attempt: int = 1) -> None:
        """Store *step_name* as ``executing`` before its action runs (#967).

        After a crash, a step the log shows executing may have taken effect: it is in
        doubt, and a resumed compensation leaves it alone unless its compensation covers
        a start. Its ``StepExecuted`` or ``StepFailed`` replaces the row.
        """
        from datetime import UTC, datetime

        started = Activity(saga_id, step_name, self.participant, step_name,
                           status="executing", attempt=attempt,
                           started_at=datetime.now(UTC))  # fmt: skip
        await self.log.write(LogWrite(activities=[started]))

    async def append(self, event: SagaEvent) -> SagaEvent:
        batch = LogWrite(events=[_to_log_event(event, self.participant)])
        await self._add_state(batch, event)
        if self.publication is not None:
            self._add_message(batch, event)
        (stored,) = await self.log.write(batch)
        return _to_saga_event(stored)

    def _add_message(self, batch: LogWrite, event: SagaEvent) -> None:
        """Queue *event*'s outbox message in *batch*, if the publication selects it."""
        assert self.publication is not None
        ended = batch.status.context if batch.status is not None else None
        context = self._contexts.get(event.saga_id) or ended or {}
        message = self.publication.message(event, context)
        if message is not None:
            batch.publish.append(message)

    async def _add_state(self, batch: LogWrite, event: SagaEvent) -> None:
        tid = event.saga_id
        if isinstance(event, SagaStarted):
            await self._start(batch, event)
        elif type(event) in _ACTIVITY:
            batch.activities.append(self._activity(event))
            if isinstance(event, StepExecuted) and isinstance(event.step_result, dict):
                self._contexts.setdefault(tid, {}).update(event.step_result)
        elif (status := _status_of(event)) is not None:
            await self._change_status(batch, event, status)

    async def _start(self, batch: LogWrite, event: SagaStarted) -> None:
        self._contexts[event.saga_id] = dict(event.initial_context)
        existing = await self.log.get_transaction(event.saga_id)
        if existing is None:
            batch.transaction = Transaction(
                event.saga_id,
                event.saga_name or "unknown",
                Coordination.ORCHESTRATED,
                initiator=self.participant,
                started_at=event.occurred_at,
                context=dict(event.initial_context),
            )
            return
        # A re-run with the same saga id starts the transaction again.
        batch.status = StatusChange(
            event.saga_id, "executing", existing.version, context=dict(event.initial_context)
        )

    async def _change_status(self, batch: LogWrite, event: SagaEvent, status: str) -> None:
        current = await self.log.get_transaction(event.saga_id)
        if _leaves_recovery(event):  # the version check makes one writer win
            _check_awaiting(event, current)
        if current is None:  # its start was not recorded (e.g. the log was down)
            batch.transaction = Transaction(
                event.saga_id,
                event.saga_name or "unknown",
                Coordination.ORCHESTRATED,
                initiator=self.participant,
                started_at=event.occurred_at,
            )
            version, started = 1, event.occurred_at
        else:
            version, started = current.version, current.started_at
        ended = status in _ENDED
        # Never before the transaction started, whatever the wall clock did (#653).
        end = ended_at(started, event.occurred_at, getattr(event, "duration_ms", None))
        # forward_recovery is open (ended_at NULL); updated_at tells when it stopped.
        batch.status = StatusChange(
            event.saga_id,
            status,
            version,
            ended_at=end if ended else None,
            context=self._written_context(event, current, status),
        )

    def _written_context(
        self, event: SagaEvent, current: Transaction | None, status: str
    ) -> dict[str, Any] | None:
        """The context the status change writes; None keeps the stored one."""
        if isinstance(event, SagaResumed) and current is not None:
            # The run goes on from the stored context, plus the person's changes: kept
            # here as for a started run, so its end writes them (another process too).
            resumed = {**(current.context or {}), **event.context_update}
            self._contexts[event.saga_id] = dict(resumed)
            return resumed
        if status in _ENDED or status in _STOPPED:
            return self._contexts.pop(event.saga_id, None)
        return None

    def _activity(self, event: SagaEvent) -> Activity:
        payload = event.payload
        failed = isinstance(event, (StepFailed, StepCompensationFailed))
        executed = isinstance(event, StepExecuted)
        return Activity(
            event.saga_id,
            str(payload["step_name"]),
            self.participant,
            str(payload["step_name"]),
            status=_ACTIVITY[type(event)],
            attempt=int(event.metadata.get("attempt") or 1),
            region=event.metadata.get("region"),
            result=payload.get("step_result") if executed else None,
            error=f"{payload['error_type']}: {payload['error_message']}" if failed else None,
            ended_at=event.occurred_at,
            duration_ms=payload.get("duration_ms") if executed else None,
        )

    # -- reads (the ADR-033 view) ---------------------------------------------------

    async def load_stream(self, saga_id: str) -> list[SagaEvent]:
        return await self.load_stream_after(saga_id, 0)

    async def load_stream_after(self, saga_id: str, after_sequence: int) -> list[SagaEvent]:
        """The saga's lifecycle events, without the kernel's journal rows (#1119)."""
        entries = await self.log.events(saga_id, after_sequence)
        return [
            _to_saga_event(e)
            for e in entries
            if e.kind == EventKind.LIFECYCLE and e.event_type != RECORD
        ]

    async def save_snapshot(self, snapshot: SagaSnapshot) -> None:
        await self.log.save_snapshot(
            Snapshot(
                snapshot.saga_id,
                snapshot.sequence,
                snapshot.state,
                SnapshotKind.PROJECTION,
                snapshot.tenant_id,
                snapshot.created_at,
            )
        )

    async def load_latest_snapshot(self, saga_id: str) -> SagaSnapshot | None:
        snapshot = await self.log.latest_snapshot(saga_id, SnapshotKind.PROJECTION)
        if snapshot is None:
            return None
        return SagaSnapshot(
            snapshot.transaction_id,
            snapshot.sequence,
            snapshot.state,
            snapshot.tenant_id,
            snapshot.created_at,
        )

    async def close(self) -> None:
        await self.log.close()
