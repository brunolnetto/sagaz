"""Every orchestrated transition of the saga lifecycle contract, on each store (#723).

The rows come from docs/reference/saga-lifecycle.md ("The statuses", "Transitions:
orchestrated sagas"). Each recorded transition is driven through the unified log's
event store adapter; the ``saga_transaction`` row and the summary projection must
both reach the row's ``To``, ended or open as the statuses table says. The reserved
transitions are not recorded by this version: a stream that holds one reads it as
an unknown event and leaves the saga where it was.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from sagaz.choreography import _status as choreography_status
from sagaz.core.events import SagaEvent, UnrecognizedEvent, event_class
from sagaz.core.storage.saga_log import (
    EventKind,
    InMemorySagaLogStore,
    LogEvent,
    LogWrite,
    SagaLogStore,
    Transaction,
    migrate,
)
from sagaz.core.storage.saga_log import event_store as adapter
from sagaz.core.storage.saga_log.event_store import SagaLogEventStore
from sagaz.core.storage.saga_log.sqlite import SQLiteSagaLogStore
from sagaz.projections import SagaSummaryProjection, build_projection
from sagaz.projections import summary as projection_module
from tests.unit.core._lifecycle_contract import (
    choreographed,
    orchestrated,
    reserved,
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
}
#: The events that lead to each ``From`` status of the table.
PATHS: dict[str, list[str]] = {
    "(none)": [],
    "executing": ["SagaStarted"],
    "compensating": ["SagaStarted", "CompensationStarted"],
    "forward_recovery": ["SagaStarted", "SagaStoppedForRecovery"],
}
ROWS = orchestrated()
RECORDED = [row for row in ROWS if not reserved(row)]
RESERVED = [row for row in ROWS if reserved(row)]


def row_id(row: dict[str, str]) -> str:
    return f"{row['From']}-{row['Event'].split()[0]}-{row['To'].replace(', ', '|')}"


def make(name: str, tid: str, n: int) -> SagaEvent:
    cls = event_class(name)
    assert cls is not None, f"the contract names {name}, which is not registered"
    at = T0 + timedelta(seconds=n)
    return cls(tid, saga_name="order", occurred_at=at, **PAYLOADS[name])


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
    await store.append(make(row["Event"], tid, len(path)))
    transaction = await log.get_transaction(tid)
    assert transaction is not None
    return transaction, build_projection(tid, await store.load_stream(tid))


def check_reached(row: dict[str, str], transaction: Transaction, projection) -> None:
    (to,) = targets(row)
    ended = statuses()[to]
    assert transaction.status == to
    assert (transaction.ended_at is not None) is ended
    if ended or to == "forward_recovery":  # the context is written: a person needs it
        assert transaction.context == CONTEXT
    assert projection.status == to
    assert projection.ended is ended
    assert projection.awaiting_recovery is (to == "forward_recovery")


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
        assert len(RECORDED) == 7
        assert {r["Event"].split()[0] for r in RESERVED} == {"SagaResumed", "SagaResolved"}
        assert len(choreographed()) == 6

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
        assert ended == migrate.FINISHED - {"compensated"}  # the 1.x name, still read
        open_statuses = {s for s, is_ended in statuses().items() if not is_ended}
        stopped = open_statuses - {"executing", "compensating"}
        assert stopped == adapter._STOPPED  # open, but the context is written

    def test_each_recorded_event_sets_the_status_of_its_row(self):
        by_name = {cls.__name__: status for cls, status in adapter._STATUS.items()}
        for row in RECORDED:
            if row["Event"] != "SagaStarted":  # it inserts the row, as executing
                assert by_name[row["Event"]] == row["To"], row


class TestRecordedTransitions:
    @pytest.mark.parametrize("row", RECORDED, ids=row_id)
    async def test_the_row_and_the_projection_reach_its_status(self, log, row):
        transaction, projection = await drive(log, row, "s-1")
        check_reached(row, transaction, projection)

    @pytest.mark.parametrize("row", RECORDED, ids=row_id)
    async def test_the_projection_alone_agrees(self, row):
        """Event sourced without the log: the same events, the same status."""
        path = [*PATHS[row["From"]], row["Event"]]
        projection = build_projection("s-1", [make(n, "s-1", i) for i, n in enumerate(path)])
        (to,) = targets(row)
        assert (projection.status, projection.ended) == (to, statuses()[to])


class TestReservedTransitions:
    @pytest.mark.parametrize("row", RESERVED, ids=row_id)
    async def test_not_recorded_and_read_as_unknown(self, log, row):
        """A stream from a newer writer: this version leaves the saga where it was."""
        name = row["Event"].split()[0]
        assert event_class(name) is None
        stopped = next(r for r in RECORDED if r["To"] == "forward_recovery")
        await drive(log, stopped, "s-1")
        await log.write(
            LogWrite(events=[LogEvent("s-1", name, EventKind.LIFECYCLE, payload={"note": "x"})])
        )
        stream = await SagaLogEventStore(log).load_stream("s-1")
        assert isinstance(stream[-1], UnrecognizedEvent)
        assert stream[-1].original_type == name
        transaction = await log.get_transaction("s-1")
        assert transaction is not None
        assert (transaction.status, transaction.ended_at) == ("forward_recovery", None)
        projection = build_projection("s-1", stream)
        assert (projection.status, projection.awaiting_recovery) == ("forward_recovery", True)
