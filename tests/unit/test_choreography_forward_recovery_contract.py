"""The planned choreographed transitions of forward recovery (#665, ADR-045).

The rows come from docs/reference/saga-lifecycle.md ("Choreographed forward recovery
(planned)"). Nothing implements them yet, so each generated case is a strict expected
failure: once the implementation makes one pass, the suite fails, and the row moves to
"Transitions: choreographed transactions", whose tests must pass.

The scenario is the one of test_choreography_lifecycle_transitions: ``orders`` starts the
transaction, ``payments`` charges (the pivot) and ``shipping`` stops after it.
"""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.core._lifecycle_contract import choreographed, planned_choreographed, statuses
from tests.unit.test_choreography_lifecycle_transitions import (
    COMPLETION,
    Recorder,
    captured,
    check_row,
    compensate,
    created,
    pivot,
    recorder,  # noqa: F401 - the fixture
)

#: The event types ADR-045 names. Not defined in sagaz.choreography until #665.
STOPPED = "choreography.stopped"
RESUMED = "choreography.resumed"
RESOLVED = "choreography.resolved"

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


#: The events that lead to each ``From`` status of the planned table.
PATHS = {
    "executing": created() + captured() + pivot(),
    "forward_recovery": created() + captured() + pivot() + stopped(),
}


def completion() -> list[tuple[str, dict[str, Any], str]]:
    return [(COMPLETION, {}, "shipping")]


#: Each planned ``Fact``, as the events that state it.
FACTS = {
    "choreography.stopped": stopped(),
    "choreography.resumed answers the open stop": resumed(),
    "choreography.resumed answers one of two open stops": resumed(),
    "a completion event": completion(),
    "choreography.resumed answers the open stop, a completion event seen": resumed(),
    "choreography.resolved, resolution completed": resolved("completed"),
    "choreography.resolved, resolution partially_committed": resolved("partially_committed"),
    "choreography.resolved for two open stops, resolutions differ": (
        resolved("completed") + resolved("partially_committed", "invoicing", OTHER_STOP_ID)
    ),
    "choreography.compensate": compensate(),
}
#: Events seen after the ``From`` path and before the ``Fact``, for the facts that need
#: more than the path: they leave the transaction in its ``From`` status.
SETUP = {
    "choreography.resumed answers one of two open stops": stopped("invoicing", OTHER_STOP_ID),
    "choreography.resumed answers the open stop, a completion event seen": completion(),
    "choreography.resolved for two open stops, resolutions differ": stopped(
        "invoicing", OTHER_STOP_ID
    ),
}
#: The status a transaction entered ``forward_recovery`` from, on every planned path.
ENTERED_FROM = "executing"
ROWS = planned_choreographed()


def row_id(row: dict[str, str]) -> str:
    return f"{row['From']}-{row['Fact']}"


class TestThePlannedTable:
    def test_every_fact_has_its_events(self):
        assert {row["Fact"] for row in ROWS} == set(FACTS)
        assert set(SETUP) <= set(FACTS)

    def test_every_status_is_one_of_the_contract(self):
        known = statuses()
        for row in ROWS:
            assert row["From"] in known
            assert row["To"] in known

    def test_forward_recovery_is_open(self):
        assert statuses()["forward_recovery"] is False

    def test_the_planned_rows_are_not_in_the_tested_table(self):
        tested = {(row["From"], row["Fact"]) for row in choreographed()}
        assert not tested & {(row["From"], row["Fact"]) for row in ROWS}


class TestPlannedTransitions:
    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="#665: planned in ADR-045; move the row to the tested table once it passes",
    )
    @pytest.mark.parametrize("row", ROWS, ids=row_id)
    async def test_the_facts_move_it_to_its_status(self, recorder: Recorder, row):
        await recorder.see(PATHS[row["From"]] + SETUP.get(row["Fact"], []))
        assert await recorder.status() == row["From"]
        await recorder.see(FACTS[row["Fact"]])
        # A row that keeps its status records no change: the last one is still the entry.
        previous = ENTERED_FROM if row["To"] == row["From"] else row["From"]
        await check_row(recorder, row["To"], previous)
