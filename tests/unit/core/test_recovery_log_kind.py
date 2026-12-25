"""The ``recovery`` log kind of a choreography's forward recovery (#665, ADR-045 section 4).

Rolled out as ``pivot`` was (#720): v2.7.0 reads ``recovery`` and classifies the six
events by event type, and kept writing ``business``; v2.8.0 writes ``recovery`` (#910).
The PostgreSQL migration is in tests/integration/test_choreography_stops_postgresql.py.
"""

from __future__ import annotations

import pytest

from sagaz.analytics._choreography import _kind
from sagaz.choreography.events import Event
from sagaz.choreography.state.saga_log import to_log_event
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
)
from sagaz.core.storage.saga_log import _migrate_rows as migrate_rows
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

    def test_writers_write_recovery_from_v2_8(self):
        """The live log and ``migrate`` alike (#910)."""
        assert _model.RECOVERY_KIND == EventKind.RECOVERY
        for event_type in SIX:
            assert choreography_kind(event_type) == EventKind.RECOVERY
            assert to_log_event(Event(event_type, {}, saga_id="t-1")).kind == EventKind.RECOVERY
        tracked = migrate_rows.tracked_events(
            "t-1", {"events": [{"event_type": "choreography.stopped"}]}
        )
        assert tracked[0].kind == EventKind.RECOVERY

    def test_the_other_kinds_do_not_change(self):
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


async def test_a_live_stop_is_stored_with_the_recovery_kind(tmp_path):
    """The column itself, as a v2.7.0 reader finds it: it reads ``recovery`` (#910)."""
    import sqlite3
    from contextlib import closing

    from tests.unit.test_choreography_resume_resolve import Desk
    from tests.unit.test_choreography_stop_notice import stopping

    path = tmp_path / "log.db"
    async with SQLiteSagaLogStore(str(path)) as store, Desk(stopping(), saga_log=store) as desk:
        await desk.begin()
        assert await desk.status() == "forward_recovery"
        read = {e.event_type: e for e in await store.events("t-1")}
    assert read["choreography.stopped"].classified_kind == EventKind.RECOVERY
    with closing(sqlite3.connect(path)) as db, db:
        rows = dict(db.execute("SELECT event_type, kind FROM saga_log_event"))
    assert rows["choreography.stopped"] == "recovery"
    assert rows["order.created"] == "business"
