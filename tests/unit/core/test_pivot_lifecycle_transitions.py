"""Every orchestrated transition of the saga lifecycle contract, on each store (#723).

The rows come from docs/reference/saga-lifecycle.md ("The statuses", "Transitions:
orchestrated sagas"). Each recorded transition is driven through the unified log's
event store adapter; the ``saga_transaction`` row and the summary projection must
both reach the row's ``To``, ended or open as the statuses table says. A row whose
``To`` names two statuses (``SagaResolved``) is one case per status (#715).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sagaz.choreography import _status as choreography_status
from sagaz.core.events import SagaEvent, event_class
from sagaz.core.storage.saga_log import (
    InMemorySagaLogStore,
    SagaLogStore,
    Transaction,
)
from sagaz.core.storage.saga_log import _migrate_rows as migrate_rows
from sagaz.core.storage.saga_log import event_store as adapter
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.projections import SagaSummaryProjection, build_projection
from sagaz.projections import summary as projection_module
from tests.unit.core._lifecycle_contract import (
    choreographed,
    orchestrated,
    statuses,
    targets,
)

T0 = datetime(2026, 1, 1, tzinfo=UTC)
CONTEXT = {"order": 7}
FAILURE = {"failed_step": "ship", "error_type": "RuntimeError", "error_message": "no truck"}
#: The payload each event of the table is recorded with.
PAYLOADS: dict[str, dict[str, Any]] = {
    "SagaStarted": {"initial_context": CONTEXT},
    "SagaCompleted": {"duration_ms": 5.0},
    "CompensationStarted": FAILURE,
    "SagaRolledBack": {"duration_ms": 5.0},
    "SagaFailed": {"error_message": "conveyor jammed", "duration_ms": 5.0},
    "SagaPartiallyCommitted": {
        **FAILURE,
        "pivot_steps": ["charge"],
        "kept_steps": ["reserve", "charge"],
        "duration_ms": 5.0,
    },
    "SagaStoppedForRecovery": {
        **FAILURE,
        "pivot_steps": ["charge"],
        "reason": "manual_intervention",
        "attempts": 1,
        "duration_ms": 5.0,
    },
    "SagaResumed": {
        "failed_step": "ship",
        "resumed_by": "ops",
        "context_update": {"carrier": "backup"},
    },
    "SagaResolved": {"resolved_by": "ops", "note": "shipped by hand"},
}
#: What a resume adds to the context: the alternative the failed step reads.
RESUMED_CONTEXT = {**CONTEXT, "carrier": "backup"}
#: The events that lead to each ``From`` status of the table.
PATHS: dict[str, list[str]] = {
    "(none)": [],
    "executing": ["SagaStarted"],
    "compensating": ["SagaStarted", "CompensationStarted"],
    "forward_recovery": ["SagaStarted", "SagaStoppedForRecovery"],
    "completed": ["SagaStarted", "SagaCompleted"],  # a node compensated later (#713)
}
ROWS = orchestrated()
#: One case per row and status it may reach: ``SagaResolved`` ends in either of two.
RECORDED = [{**row, "To": to} for row in ROWS for to in targets(row)]


def row_id(row: dict[str, str]) -> str:
    return f"{row['From']}-{row['Event']}-{row['To']}"


#: A table cell that names an event with a field set: a person's compensation (#974).
ORDERED = " with ordered_by"


def make(cell: str, tid: str, n: int, to: str = "") -> SagaEvent:
    name = cell.removesuffix(ORDERED)
    cls = event_class(name)
    assert cls is not None, f"the contract names {name}, which is not registered"
    at = T0 + timedelta(seconds=n)
    extra: dict[str, Any] = {"resolution": to} if name == "SagaResolved" else {}
    if cell.endswith(ORDERED):
        extra["ordered_by"] = "ops"
    return cls(tid, saga_name="order", occurred_at=at, **PAYLOADS[name], **extra)


async def drive(
    log: SagaLogStore, row: dict[str, str], tid: str
) -> tuple[Transaction, SagaSummaryProjection]:
    """Record the path to the row's ``From``, check it, then record its ``Event``."""
    store = SagaLogEventStore(log)
    path = PATHS[row["From"]]
    for n, name in enumerate(path):
        await store.append(make(name, tid, n))
    if path:
        before = await log.get_transaction(tid)
        assert before is not None
        assert before.status == row["From"]
    await store.append(make(row["Event"], tid, len(path), row["To"]))
    transaction = await log.get_transaction(tid)
    assert transaction is not None
    return transaction, build_projection(tid, await store.load_stream(tid))


def check_reached(row: dict[str, str], transaction: Transaction, projection) -> None:
    to = row["To"]
    ended = statuses()[to]
    assert transaction.status == to
    assert (transaction.ended_at is not None) is ended
    if ended or to == "forward_recovery":  # the context is written: a person needs it
        assert transaction.context == (RESUMED_CONTEXT if resumed(row) else CONTEXT)
    elif resumed(row):  # the run goes on from the stored context and the person's changes
        assert transaction.context == RESUMED_CONTEXT
    assert projection.status == to
    assert projection.ended is ended
    assert projection.awaiting_recovery is (to == "forward_recovery")


def resumed(row: dict[str, str]) -> bool:
    return row["Event"] == "SagaResumed"


@pytest.fixture(params=["memory", "sqlite"])
async def log(request, tmp_path):
    if request.param == "memory":
        yield InMemorySagaLogStore()
        return
    store = SQLiteSagaLogStore(str(tmp_path / "log.db"))
    yield store
    await store.close()


class TestTheContractReadsAsTheCode:
    def test_the_tables_are_read(self):
        assert len(ROWS) == 11
        assert len(RECORDED) == 12  # SagaResolved: completed or partially_committed
        leaving = {r["Event"] for r in ROWS if r["From"] == "forward_recovery"}
        assert leaving == {"SagaResumed", "SagaResolved", "CompensationStarted" + ORDERED}
        assert len(choreographed()) == 15

    def test_every_status_of_a_transition_is_in_the_statuses_table(self):
        known = set(statuses())
        for row in [*ROWS, *choreographed()]:
            for status in [row["From"], *targets(row)]:
                assert status == "(none)" or status in known, row

    def test_the_ended_statuses_are_the_codes(self):
        ended = {status for status, is_ended in statuses().items() if is_ended}
        assert ended == adapter._ENDED
        assert ended == projection_module.ENDED
        assert ended == set(choreography_status.ENDED)
        assert ended == migrate_rows.FINISHED - {"compensated"}  # the 1.x name, still read
        open_statuses = {s for s, is_ended in statuses().items() if not is_ended}
        stopped = open_statuses - {"executing", "compensating"}
        assert stopped == adapter._STOPPED  # open, but the context is written

    def test_each_recorded_event_sets_the_status_of_its_row(self):
        for n, row in enumerate(RECORDED):
            if row["Event"] != "SagaStarted":  # it inserts the row, as executing
                event = make(row["Event"], "s-1", n, row["To"])
                assert adapter._status_of(event) == row["To"], row


class TestRecordedTransitions:
    @pytest.mark.parametrize("row", RECORDED, ids=row_id)
    async def test_the_row_and_the_projection_reach_its_status(self, log, row):
        transaction, projection = await drive(log, row, "s-1")
        check_reached(row, transaction, projection)

    @pytest.mark.parametrize("row", RECORDED, ids=row_id)
    async def test_the_projection_alone_agrees(self, row):
        """Event sourced without the log: the same events, the same status."""
        path = [*PATHS[row["From"]], row["Event"]]
        events = [make(n, "s-1", i, row["To"]) for i, n in enumerate(path)]
        projection = build_projection("s-1", events)
        to = row["To"]
        assert (projection.status, projection.ended) == (to, statuses()[to])
