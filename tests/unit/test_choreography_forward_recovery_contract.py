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
    ENTERED_FROM,
    OTHER_STOP_ID,
    PATHS,
    Recorder,
    check_row,
    completion,
    recorder,  # noqa: F401 - the fixture
    resolved,
    resumed,
    stopped,
)

#: Each planned ``Fact``, as the events that state it.
FACTS = {
    "choreography.resumed answers the open stop": resumed(),
    "choreography.resumed answers the open stop, a completion event seen": resumed(),
    "choreography.resolved, resolution completed": resolved("completed"),
    "choreography.resolved, resolution partially_committed": resolved("partially_committed"),
    "choreography.resolved for two open stops, resolutions differ": (
        resolved("completed") + resolved("partially_committed", "invoicing", OTHER_STOP_ID)
    ),
}
#: Events seen after the ``From`` path and before the ``Fact``, for the facts that need
#: more than the path: they leave the transaction in its ``From`` status.
SETUP = {
    "choreography.resumed answers the open stop, a completion event seen": completion(),
    "choreography.resolved for two open stops, resolutions differ": stopped(
        "invoicing", OTHER_STOP_ID
    ),
}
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
