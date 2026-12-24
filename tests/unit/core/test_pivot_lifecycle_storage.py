"""The pivot lifecycle in the event registry and the unified log (#720).

docs/reference/saga-lifecycle.md: the two events, the log statuses they set, the
``pivot`` log kind with its read rule, the writer constant and ``migrate``.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

import sagaz.core.events as events_module
from sagaz.choreography.events import COMPENSATE, COMPENSATED, PIVOTED, Event
from sagaz.choreography.state.saga_log import to_log_event
from sagaz.core.events import (
    TERMINAL_EVENTS,
    SagaEvent,
    SagaPartiallyCommitted,
    SagaStarted,
    SagaStoppedForRecovery,
    event_class,
)
from sagaz.core.outbox.publication import Publication, identity_payload
from sagaz.core.storage.saga_log import (
    PIVOT_NOTICE,
    Coordination,
    EventKind,
    InMemorySagaLogStore,
    LogEvent,
    LogWrite,
    Transaction,
    _model,
    choreography_kind,
)
from sagaz.core.storage.saga_log import _migrate_rows as migrate_rows
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore

PARTIAL = {
    "failed_step": "ship",
    "error_type": "RuntimeError",
    "error_message": "no truck",
    "pivot_steps": ["charge"],
    "kept_steps": ["reserve", "charge"],
    "duration_ms": 12.5,
}
STOPPED = {
    "failed_step": "ship",
    "error_type": "RuntimeError",
    "error_message": "no truck",
    "pivot_steps": ["charge"],
    "reason": "retries_exhausted",
    "attempts": 3,
    "duration_ms": 12.5,
    "reversible": False,
}


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    store = SQLiteSagaLogStore(str(tmp_path / "log.db"))
    yield store
    await store.close()


class TestEvents:
    def test_registered_with_their_payloads(self):
        for cls, payload in ((SagaPartiallyCommitted, PARTIAL), (SagaStoppedForRecovery, STOPPED)):
            assert event_class(cls.__name__) is cls
            assert cls.__name__ in events_module.__all__
            event = cls("s-1", saga_name="order", **payload)
            assert event.payload == payload
            back = SagaEvent.from_dict(event.to_dict())
            assert (type(back), back.payload, back.event_id) == (cls, payload, event.event_id)

    def test_partially_committed_ends_a_saga_and_a_stop_does_not(self):
        assert SagaPartiallyCommitted in TERMINAL_EVENTS
        assert SagaStoppedForRecovery not in TERMINAL_EVENTS

    def test_resume_and_resolve_are_registered(self):
        """Reserved by #720, defined by #715: tests/unit/core/test_forward_recovery_model.py."""
        assert event_class("SagaResumed") is not None
        assert event_class("SagaResolved") is not None


class TestPublication:
    def test_both_are_saga_events_a_publication_selects(self):
        publication = Publication(
            {
                "SagaPartiallyCommitted": "order.partially_committed",
                "SagaStoppedForRecovery": "order.needs_attention",
            }
        )
        partial = SagaPartiallyCommitted("s-1", saga_name="order", **PARTIAL)
        stopped = SagaStoppedForRecovery("s-1", saga_name="order", **STOPPED)
        assert publication.public_type(partial) == "order.partially_committed"
        assert publication.public_type(stopped) == "order.needs_attention"
        assert identity_payload(stopped)["error_type"] == "RuntimeError"
        assert "step_name" not in identity_payload(partial)

    def test_they_name_no_step(self):
        with pytest.raises(ValueError, match="names no step"):
            Publication({"SagaStoppedForRecovery:ship": "x"})


async def record(log, *events: SagaEvent) -> Transaction:
    store = SagaLogEventStore(log)
    for event in events:
        await store.append(event)
    transaction = await log.get_transaction(events[0].saga_id)
    assert transaction is not None
    return transaction


class TestUnifiedLogTransitions:
    async def test_partially_committed_is_ended(self, log):
        transaction = await record(
            log,
            SagaStarted("s-1", saga_name="order", initial_context={"order": 7}),
            SagaPartiallyCommitted("s-1", saga_name="order", **PARTIAL),
        )
        assert transaction.status == "partially_committed"
        assert transaction.ended_at is not None
        assert transaction.context == {"order": 7}

    async def test_forward_recovery_is_open_with_its_context(self, log):
        transaction = await record(
            log,
            SagaStarted("s-1", saga_name="order", initial_context={"order": 7}),
            SagaStoppedForRecovery("s-1", saga_name="order", **STOPPED),
        )
        assert transaction.status == "forward_recovery"
        assert transaction.ended_at is None
        assert transaction.context == {"order": 7}
        assert transaction.version == 2  # the stop is a status change: updated_at is its time

    async def test_the_events_read_back(self, log):
        await record(
            log,
            SagaStarted("s-1", saga_name="order"),
            SagaStoppedForRecovery("s-1", saga_name="order", **STOPPED),
        )
        stream = await SagaLogEventStore(log).load_stream("s-1")
        assert [type(e) for e in stream] == [SagaStarted, SagaStoppedForRecovery]
        assert stream[-1].payload == STOPPED


def notice(kind: EventKind) -> LogEvent:
    return LogEvent("t-1", PIVOT_NOTICE, kind, source="payments", payload={"lineage": ["e-1"]})


class TestPivotKind:
    def test_the_notice_constant_is_the_choreography_event_type(self):
        assert PIVOT_NOTICE == PIVOTED
        assert choreography_kind(COMPENSATE) == EventKind.COMPENSATE
        assert choreography_kind(COMPENSATED) == EventKind.COMPENSATED
        assert choreography_kind("order.placed") == EventKind.BUSINESS

    def test_writers_keep_writing_business_in_this_release(self):
        assert _model.PIVOT_NOTICE_KIND == EventKind.BUSINESS
        assert to_log_event(Event(PIVOTED, {}, saga_id="t-1")).kind == EventKind.BUSINESS
        assert migrate_rows.tracked_events("t-1", {"events": [{"event_type": PIVOTED}]})[
            0
        ].kind == (EventKind.BUSINESS)

    def test_writers_write_pivot_when_switched(self, monkeypatch):
        monkeypatch.setattr(_model, "PIVOT_NOTICE_KIND", EventKind.PIVOT)
        assert to_log_event(Event(PIVOTED, {}, saga_id="t-1")).kind == EventKind.PIVOT
        assert to_log_event(Event("order.placed", {}, saga_id="t-1")).kind == EventKind.BUSINESS
        tracked = migrate_rows.tracked_events("t-1", {"events": [{"event_type": PIVOTED}]})
        assert tracked[0].kind == EventKind.PIVOT

    @pytest.mark.parametrize("kind", [EventKind.BUSINESS, EventKind.PIVOT])
    async def test_a_notice_reads_as_a_pivot_notice_whatever_its_kind(self, log, kind):
        await log.write(
            LogWrite(
                transaction=Transaction("t-1", "order.placed", Coordination.CHOREOGRAPHED),
                events=[
                    LogEvent("t-1", "order.placed", EventKind.BUSINESS, source="orders"),
                    notice(kind),
                ],
            )
        )
        placed, read = await log.events("t-1")
        assert read.kind == kind  # read as it was written: nothing is rewritten
        assert read.is_pivot_notice
        assert read.classified_kind == EventKind.PIVOT
        assert not placed.is_pivot_notice
        assert placed.classified_kind == EventKind.BUSINESS


class TestMigrate:
    def test_partially_committed_is_finished_and_forward_recovery_is_not(self):
        assert "partially_committed" in migrate_rows.FINISHED
        assert "forward_recovery" not in migrate_rows.FINISHED

    def test_the_status_of_a_copied_stream(self):
        def stream(last: str) -> list[LogEvent]:
            return [
                LogEvent("s-1", "SagaStarted", EventKind.LIFECYCLE),
                LogEvent("s-1", last, EventKind.LIFECYCLE),
            ]

        assert migrate_rows.status_from(stream("SagaPartiallyCommitted")) == "partially_committed"
        assert migrate_rows.status_from(stream("SagaStoppedForRecovery")) == "forward_recovery"

    def test_classic_records_keep_their_status(self):
        at = datetime(2026, 1, 1, tzinfo=UTC)
        for status, ended in (("partially_committed", True), ("forward_recovery", False)):
            record = {"saga_id": "s-1", "status": status, "created_at": at, "updated_at": at}
            transaction = migrate_rows.orchestrated(record).transaction
            assert transaction is not None
            assert transaction.status == status
            assert (transaction.ended_at is not None) is ended

    def test_a_flow_is_named_by_its_first_business_event_not_a_pivot_notice(self):
        events = [notice(EventKind.BUSINESS), LogEvent("t-1", "order.placed", EventKind.BUSINESS)]
        transaction = migrate_rows.flow_transaction("t-1", "executing", events)
        assert transaction.flow == "order.placed"
