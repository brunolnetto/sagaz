"""The ``recovery`` log kind of a choreography's forward recovery (#665, ADR-045 section 4).

Rolled out as ``pivot`` was (#720): v2.7.0 reads ``recovery`` and classifies the six
events by event type, and writers keep ``business`` (``RECOVERY_KIND``) until v2.8.0.
The PostgreSQL migration is in tests/integration/test_choreography_stops_postgresql.py.
"""

from __future__ import annotations

import pytest

from sagaz.analytics._choreography import _kind
from sagaz.choreography.events import Event
from sagaz.choreography.state.unified import to_log_event
from sagaz.core.storage.saga_log import (
    PIVOT_NOTICE,
    RECOVERY_EVENTS,
    Coordination,
    EventKind,
    InMemorySagaLogStore,
    LogEvent,
    LogWrite,
    Transaction,
    _model,
    choreography_kind,
    migrate,
)
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore

#: The event types ADR-045 names (section 3).
SIX = {
    "choreography.stopped",
    "choreography.resume",
    "choreography.resolve",
    "choreography.resumed",
    "choreography.resolved",
    "choreography.recovery_refused",
}


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    async with SQLiteSagaLogStore(str(tmp_path / "log.db")) as store:
        yield store


class TestTheKind:
    def test_the_six_events_of_the_adr(self):
        assert RECOVERY_EVENTS == SIX
        assert EventKind("recovery") == EventKind.RECOVERY

    def test_writers_keep_writing_business_in_v2_7(self):
        assert _model.RECOVERY_KIND == EventKind.BUSINESS
        for event_type in SIX:
            assert choreography_kind(event_type) == EventKind.BUSINESS
            assert to_log_event(Event(event_type, {}, saga_id="t-1")).kind == EventKind.BUSINESS
        tracked = migrate._tracked_events(
            "t-1", {"events": [{"event_type": "choreography.stopped"}]}
        )
        assert tracked[0].kind == EventKind.BUSINESS

    def test_writers_write_recovery_when_switched(self, monkeypatch):
        """#910 (v2.8.0) flips the one constant."""
        monkeypatch.setattr(_model, "RECOVERY_KIND", EventKind.RECOVERY)
        for event_type in SIX:
            assert to_log_event(Event(event_type, {}, saga_id="t-1")).kind == EventKind.RECOVERY
        assert choreography_kind(PIVOT_NOTICE) == _model.PIVOT_NOTICE_KIND
        assert choreography_kind("order.placed") == EventKind.BUSINESS
        assert choreography_kind("choreography.compensate") == EventKind.COMPENSATE


class TestTheReadRule:
    @pytest.mark.parametrize("kind", [EventKind.BUSINESS, EventKind.RECOVERY])
    async def test_a_recovery_event_reads_as_recovery_whatever_its_kind(self, log, kind):
        await log.write(
            LogWrite(
                transaction=Transaction("t-1", "order.placed", Coordination.CHOREOGRAPHED),
                events=[
                    LogEvent("t-1", "order.placed", EventKind.BUSINESS, source="orders"),
                    LogEvent("t-1", "choreography.stopped", kind, source="shipping"),
                    LogEvent("t-1", PIVOT_NOTICE, EventKind.BUSINESS, source="payments"),
                ],
            )
        )
        placed, stopped, pivoted = await log.events("t-1")
        assert stopped.kind == kind  # read as it was written: nothing is rewritten
        assert stopped.is_recovery_event
        assert stopped.classified_kind == EventKind.RECOVERY
        assert (placed.is_recovery_event, placed.classified_kind) == (False, EventKind.BUSINESS)
        assert (pivoted.is_recovery_event, pivoted.classified_kind) == (False, EventKind.PIVOT)

    def test_the_analytics_leave_them_out_of_the_business_events(self):
        for event_type in SIX:
            assert _kind(event_type) == "recovery"
        assert _kind("order.placed") == "business"
