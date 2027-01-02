"""What the asyncio shell writes on the saga log, and how it treats a refused write (#1118).

Each kernel ``WriteLog`` becomes one ``LogWrite`` (:mod:`._kernel_log`). This adds what
the 3.x engine's recorder and its ``SagaLogEventStore`` do around the write:

- **Outbox publication** (#702, #703): the lifecycle events ``Publication`` selects are
  queued in the same ``LogWrite``, with the context the saga has so far.
- **A rerun** (``allow_rerun``): the stored transaction starts again, with a status
  change at its version, and the kernel's later versions count from there.
- **A refused write** (#688): when recording is required, a write with ``SagaStarted``,
  ``StepExecuted`` or ``SagaCompleted`` raises ``SagaPersistenceError``. Any other write
  belongs to a failing run: it is logged, and added as a note to the ``SagaFailedError``
  the run raises, which stays the original failure; the compensation goes on.
- **Summary snapshots** at each ``snapshot_threshold``-th event, as 3.x's recorder.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING

from sagaz.core.decorators._kernel_log import to_log_write
from sagaz.core.exceptions import SagaPersistenceError
from sagaz.core.logger import get_logger
from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.event_store import SagaSnapshot
from sagaz.core.storage.event_store._summary import build_projection
from sagaz.core.storage.event_store.recorder import event_sourcing_settings, recording_required
from sagaz.core.storage.saga_log import LogWrite, StatusChange
from sagaz.core.storage.saga_log.event_store import _to_saga_event
from sagaz.kernel import RECORD

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga
    from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
    from sagaz.kernel import JSON

logger = get_logger("sagaz.core.decorators")

#: The events whose write a required log must take, or the run stops (#688).
_REQUIRED = frozenset({"SagaStarted", "StepExecuted", "SagaCompleted"})


class ShellLog:
    """The saga log of one run on the shell."""

    def __init__(self, saga: Saga, store: SagaLogEventStore | None) -> None:
        self.saga, self.store = saga, store
        self.regions = {s.step_id: s.region for s in saga._steps if s.region is not None}
        #: Required writes refused while the run was failing: notes on its error.
        self.unrecorded: list[SagaPersistenceError] = []
        self._recorded = 0  # the events in the stream, for the summary snapshots
        self._version = 0  # a rerun: the stored transaction's version
        #: A rerun: the events its transaction has, so its derived ids do not repeat them.
        self.minted = 0

    @property
    def participant(self) -> str:
        return self.store.participant if self.store else "orchestrator"

    @property
    def id_owner(self) -> str:
        """Whose derived ids the run mints: the participant, in the run's tenant.

        An event id is unique across the log, and two tenants may run the same saga_id.
        """
        tenant = write_tenant()
        return self.participant if tenant == "default" else f"{self.participant}@{tenant}"

    async def open(self, rerun: bool) -> None:
        """A rerun goes on from the stored transaction, and its stream (``allow_rerun``)."""
        if self.store is None or not rerun:
            return
        existing = await self.store.log.get_transaction(self.saga._saga_id)
        if existing is not None:
            self._version = existing.version
            stream = await self.store.load_stream(self.saga._saga_id)
            self._recorded = sum(e.event_type != RECORD for e in stream)
            self.minted = len(await self.store.log.events(self.saga._saga_id))

    async def write(self, rows: Mapping[str, JSON], context: Mapping[str, object]) -> None:
        """Write a transition's *rows*; *context* is the saga's after it, for the outbox."""
        if not rows or self.store is None:
            return
        saga_id, store = self.saga._saga_id, self.store
        batch = to_log_write(rows, saga_id, store.participant, write_tenant(), self.regions)
        if self._version:
            _restart(batch, self._version)
        if store.publication is not None:
            for event in batch.events:
                if event.event_type == RECORD:
                    continue
                message = store.publication.message(_to_saga_event(event), context)
                if message is not None:
                    batch.publish.append(message)
        try:
            await store.log.write(batch)
        except Exception as error:
            self._refused(batch, error)
            return
        await self._snapshot_past(sum(e.event_type != RECORD for e in batch.events))

    def _refused(self, batch: LogWrite, error: Exception) -> None:
        saga_id = self.saga._saga_id
        assert self.store is not None
        if not recording_required(self.store, self.saga._config):
            logger.warning(f"Could not record saga {saga_id}: {error}")
            return
        kinds = [event.event_type for event in batch.events if event.event_type != RECORD]
        starts = [a.name for a in batch.activities if a.status == "executing"]
        refused = SagaPersistenceError(saga_id, _phase(kinds, starts), error)
        # A step whose start is not saved must not run (#967): it comes with SagaStarted
        # or the previous step's StepExecuted, so refusing it stops or fails the run.
        if _REQUIRED.isdisjoint(kinds) and not starts:  # the run fails already (#688)
            logger.error(str(refused))
            self.unrecorded.append(refused)
            return
        raise refused from error

    async def _snapshot_past(self, written: int) -> None:
        """Snapshot the run's summary at each ``snapshot_threshold``-th event, as 3.x's recorder."""
        settings, before = event_sourcing_settings(self.saga), self._recorded
        self._recorded += written
        if self.store is None or settings is None:
            return
        threshold = settings[1]
        if self._recorded // threshold == before // threshold:
            return
        at = self._recorded // threshold * threshold  # the last multiple this write crossed
        saga_id = self.saga._saga_id
        try:
            stream = await self.store.load_stream(saga_id)
            events = [e for e in stream if e.event_type != RECORD]  # 3.x's events only
            projection = build_projection(saga_id, events[:at])
            snapshot = SagaSnapshot(
                saga_id, projection.last_sequence, projection.to_dict(), write_tenant()
            )
            await self.store.save_snapshot(snapshot)
        except Exception as error:
            logger.warning(f"Could not snapshot saga {saga_id}: {error}")


def _restart(batch: LogWrite, version: int) -> None:
    """A rerun's rows: the transaction starts again at *version*, as 3.x's rerun does."""
    inserted = batch.transaction
    if inserted is not None:
        batch.transaction = None
        batch.status = StatusChange(
            inserted.transaction_id, "executing", version, context=inserted.context
        )
    elif batch.status is not None:
        batch.status = replace(
            batch.status, expected_version=batch.status.expected_version + version
        )


def _phase(kinds: list[str], starts: list[str]) -> str:
    """What a refused write was doing: its events, else the steps it started."""
    if kinds:
        return f"record {', '.join(kinds)}"
    return ", ".join(f"start of step {step}" for step in starts) or "record a transition"
