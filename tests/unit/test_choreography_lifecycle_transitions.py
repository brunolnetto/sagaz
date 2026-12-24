"""Every choreographed transition of the saga lifecycle contract (#723).

The rows come from docs/reference/saga-lifecycle.md ("Transitions: choreographed
transactions"). A transaction's status is a function of the facts the tracker has
seen, so each row's ``Fact`` is a list of events. They are written to the unified log
(memory, SQLite; PostgreSQL in the integration suite) and observed by a tracker, which
records each change as a ``TransactionStatusChanged`` entry; the classic tracker, with
no log, derives the same status.

The scenario: ``orders`` starts the transaction, ``payments`` charges (the pivot) and
``shipping`` fails, so ``orders`` and ``payments`` are the participants expected to
report their compensation.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sagaz.choreography import (
    COMPENSATE,
    COMPENSATED,
    PIVOTED,
    STOPPED,
    ChoreographyTracker,
    Event,
)
from sagaz.choreography import _status as choreography_status
from sagaz.choreography.events import RESOLVED, RESUMED, EventBus
from sagaz.choreography.state.saga_log import to_log_event
from sagaz.core.storage.saga_log import (
    STATUS_CHANGED,
    Coordination,
    InMemorySagaLogStore,
    LogWrite,
    SagaLogStore,
    Transaction,
)
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from tests.unit._blueprint import ending
from tests.unit.core._lifecycle_contract import choreographed, statuses, table

TID = "t-1"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
COMPLETION = "order.shipped"


def created() -> list[tuple[str, dict[str, Any], str]]:
    return [("order.created", {}, "orders")]


def captured() -> list[tuple[str, dict[str, Any], str]]:
    return [("payment.captured", {}, "payments")]


def compensate() -> list[tuple[str, dict[str, Any], str]]:
    return [(COMPENSATE, {"participant": "shipping", "reason": "no truck"}, "shipping")]


def reports(*, failed: str | None = None) -> list[tuple[str, dict[str, Any], str]]:
    return [
        (COMPENSATED, {"participant": p, **({"failed": True} if p == failed else {})}, p)
        for p in ("orders", "payments")
    ]


def pivot() -> list[tuple[str, dict[str, Any], str]]:
    return [(PIVOTED, {"participant": "payments", "lineage": []}, "payments")]


STOP_ID = "stop-1"
#: A second stop, of a parallel branch: ``invoicing`` also handles ``payment.captured``.
OTHER_STOP_ID = "stop-2"


def stopped(
    participant: str = "shipping", stop_id: str = STOP_ID
) -> list[tuple[str, dict[str, Any], str]]:
    data = {
        "participant": participant,
        "stop_id": stop_id,
        "failed_event_type": "payment.captured",
        "failed_event_id": "e-captured",
        "error_type": "RuntimeError",
        "error_message": "no carrier",
        "reason": "manual_intervention",
        "attempts": 4,
        "pivots": [{"participant": "payments", "pivot_event_type": "stock.reserved"}],
        "nested_saga_id": None,
    }
    return [(STOPPED, data, participant)]


def resumed() -> list[tuple[str, dict[str, Any], str]]:
    data = {
        "participant": "shipping",
        "stop_id": STOP_ID,
        "request_id": "r-1",
        "failed_event_type": "payment.captured",
        "resumed_by": "ops",
        "note": "",
        "data_update": {"carrier": "backup"},
        "skipped": False,
        "suspended_seconds": 60.0,
    }
    return [(RESUMED, data, "shipping")]


def resolved(
    resolution: str, participant: str = "shipping", stop_id: str = STOP_ID
) -> list[tuple[str, dict[str, Any], str]]:
    data = {
        "participant": participant,
        "stop_id": stop_id,
        "request_id": "r-1",
        "resolution": resolution,
        "resolved_by": "ops",
        "note": "",
        "replayed_as": None,
    }
    return [(RESOLVED, data, participant)]


def completion() -> list[tuple[str, dict[str, Any], str]]:
    return [(COMPLETION, {}, "shipping")]


#: The events that lead to each ``From`` status of the table.
PATHS = {
    "(none)": [],
    "executing": created() + captured(),
    "compensating": created() + captured() + compensate(),
    "forward_recovery": created() + captured() + pivot() + stopped(),
}
#: The status a transaction entered ``forward_recovery`` from, on that path.
ENTERED_FROM = "executing"
TWO_RESOLUTIONS = "choreography.resolved for two open stops, resolutions differ"
#: Each ``Fact`` of the table, as the events that state it.
FACTS = {
    "first event": created(),
    "a completion event": [(COMPLETION, {}, "shipping")],
    "choreography.compensate": compensate(),
    "every expected participant reported, no pivot notice": reports(),
    "every expected participant reported, a pivot notice seen": pivot() + reports(),
    "a report says a compensation failed": reports(failed="orders"),
    "choreography.stopped": pivot() + stopped(),
    "choreography.resumed answers the open stop": resumed(),
    "choreography.resumed answers one of two open stops": resumed(),
    "choreography.resumed answers the open stop, a completion event seen": resumed(),
    "choreography.resolved, resolution completed": resolved("completed"),
    "choreography.resolved, resolution partially_committed": resolved("partially_committed"),
    TWO_RESOLUTIONS: (
        resolved("completed") + resolved("partially_committed", "invoicing", OTHER_STOP_ID)
    ),
}
#: Events seen after the ``From`` path and before the ``Fact``, for the facts that need
#: more than the path: they leave the transaction in its ``From`` status.
SETUP = {
    "choreography.resumed answers one of two open stops": stopped("invoicing", OTHER_STOP_ID),
    "choreography.resumed answers the open stop, a completion event seen": completion(),
    TWO_RESOLUTIONS: stopped("invoicing", OTHER_STOP_ID),
}
ROWS = choreographed()


def row_id(row: dict[str, str]) -> str:
    return f"{row['From']}-{row['Fact']}"


def previous(row: dict[str, str]) -> str | None:
    """The ``previous`` of the last change entry once *row*'s fact was seen."""
    if row["From"] == "(none)":
        return None
    if row["Fact"] == TWO_RESOLUTIONS:
        return "completed"  # the first resolution ended it, the second differed
    # A row that keeps its status records no change: the last one is still the entry.
    return ENTERED_FROM if row["To"] == row["From"] else row["From"]


class Recorder:
    """Writes events to the log, as the participants do, and lets a tracker observe them.

    Without a log, the classic tracker observes them in memory.
    """

    def __init__(self, log: SagaLogStore | None, tid: str = TID) -> None:
        self.log, self.tid = log, tid
        self.tracker = ChoreographyTracker(
            EventBus(), choreography=ending((COMPLETION,)), saga_log=log
        )
        self.n = 0

    async def see(self, facts: list[tuple[str, dict[str, Any], str]]) -> None:
        for event_type, data, source in facts:
            event = Event(
                event_type,
                data,
                saga_id=self.tid,
                source=source,
                created_at=T0 + timedelta(seconds=self.n),
            )
            if self.log is not None:
                first = self.n == 0
                row = Transaction(
                    self.tid,
                    event_type,
                    Coordination.CHOREOGRAPHED,
                    initiator=source,
                    started_at=T0,
                )
                await self.log.write(
                    LogWrite(transaction=row if first else None, events=[to_log_event(event)])
                )
            self.n += 1
            await self.tracker.observe(event)

    async def status(self) -> str:
        status = await self.tracker.status(self.tid)
        assert status is not None
        return status.status

    async def changes(self) -> list[dict[str, Any]]:
        assert self.log is not None
        events = await self.log.events(self.tid)
        return [e.payload for e in events if e.event_type == STATUS_CHANGED]


@pytest.fixture(params=["memory-log", "sqlite-log", "no-log"])
async def recorder(request, tmp_path):
    if request.param == "no-log":
        yield Recorder(None)
        return
    log = (
        InMemorySagaLogStore()
        if request.param == "memory-log"
        else SQLiteSagaLogStore(str(tmp_path / "log.db"))
    )
    yield Recorder(log)
    await log.close()


async def check_row(recorder: Recorder, status: str, previous: str | None) -> None:
    """The log's row has *status*, ended as the contract says, and the last change
    entry moved it from *previous* (``None``: the row was inserted with it)."""
    assert await recorder.status() == status
    if recorder.log is None:
        return
    transaction = await recorder.log.get_transaction(recorder.tid)
    assert transaction is not None
    assert transaction.status == status
    assert (transaction.ended_at is not None) is statuses()[status]
    changes = await recorder.changes()
    if previous is None:
        assert changes == []
    else:
        assert changes[-1] == {"status": status, "previous": previous}


class TestTheContract:
    def test_every_fact_of_the_table_has_its_events(self):
        assert {row["Fact"] for row in ROWS} == set(FACTS)

    def test_a_choreography_reaches_every_status(self):
        reached = {row["To"] for row in ROWS} | {"executing"}
        assert reached == {
            choreography_status.EXECUTING,
            choreography_status.COMPENSATING,
            choreography_status.FORWARD_RECOVERY,
            *choreography_status.ENDED,
        }
        differ = {row[""]: row for row in table("Transitions: choreographed transactions", 1)}
        assert differ["forward_recovery"]["Choreographed"] == "yes (#906)"


class TestTransitions:
    @pytest.mark.parametrize("row", ROWS, ids=row_id)
    async def test_the_facts_move_it_to_its_status(self, recorder, row):
        await recorder.see(PATHS[row["From"]] + SETUP.get(row["Fact"], []))
        if row["From"] != "(none)":
            assert await recorder.status() == row["From"]
        await recorder.see(FACTS[row["Fact"]])
        await check_row(recorder, row["To"], previous(row))

    async def test_with_every_report_already_in_it_skips_compensating(self, recorder):
        await recorder.see(created() + captured() + reports() + compensate())
        await check_row(recorder, "rolled_back", "executing")

    async def test_a_late_pivot_notice_moves_rolled_back_to_partially_committed(self, recorder):
        """The status is a function of the facts, not of their order."""
        await recorder.see(created() + captured() + compensate() + reports())
        await check_row(recorder, "rolled_back", "compensating")
        await recorder.see(pivot())
        await check_row(recorder, "partially_committed", "rolled_back")
        if recorder.log is not None:
            assert [c["status"] for c in await recorder.changes()] == [
                "compensating",
                "rolled_back",
                "partially_committed",
            ]

    async def test_the_pivot_notice_is_not_a_participant(self, recorder):
        """``payments`` is expected because it charged, not because it sent the notice."""
        await recorder.see(created() + pivot() + compensate())
        await recorder.see([(COMPENSATED, {"participant": "orders"}, "orders")])
        await check_row(recorder, "partially_committed", "compensating")
