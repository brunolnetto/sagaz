"""Every input sagaz wrongly accepts has a verdict and an owner (#660, #728)."""

from __future__ import annotations

import json

import pytest

from tests.unit.permissiveness import classification
from tests.unit.permissiveness.cases import CASES, accepted

KNOWN = json.loads(classification.KNOWN.read_text())
OWNERS = {
    "invalid": {
        classification.DEFINITIONS,
        classification.CONFIGURATION,
        classification.CHOREOGRAPHY,
        classification.CLI,
    },
}


@pytest.mark.parametrize("kind", sorted(KNOWN))
def test_every_known_entry_has_a_verdict(kind):
    unclassified = [e for e in KNOWN[kind] if classification.verdict(kind, e) is None]
    assert unclassified == [], "classify them in classification.py"


@pytest.mark.parametrize("kind", sorted(KNOWN))
def test_invalid_entries_belong_to_a_sub_issue_of_the_epic(kind):
    for entry in KNOWN[kind]:
        found = classification.verdict(kind, entry)
        assert found is not None
        assert found.kind != "by-design", f"{entry}: accepted on purpose, move it to BY_DESIGN"
        if found.kind == "invalid":
            assert found.issue in OWNERS["invalid"], entry
        assert found.reason, entry


def test_no_verdict_is_left_for_an_entry_that_is_gone():
    """A fixed entry leaves known_accepted.json: its verdict goes too."""
    known_fields = {e.split("=", 1)[0] for e in KNOWN["configuration_fields"]}
    assert sorted(set(classification.CASES) - set(KNOWN["cases"])) == []
    assert sorted(set(classification.FIELDS) - known_fields) == []


@pytest.mark.parametrize("what", sorted(classification.BY_DESIGN))
def test_inputs_accepted_by_design_stay_accepted(what):
    assert classification.BY_DESIGN[what], "say why it is accepted"
    assert accepted(CASES[what]), f"{what} is now refused: drop it from BY_DESIGN"


def test_by_design_inputs_are_not_counted_as_wrong():
    assert set(classification.BY_DESIGN).isdisjoint(KNOWN["cases"])


def test_what_is_left_adds_up():
    total = sum(len(entries) for entries in KNOWN.values())
    assert sum(classification.remaining().values()) == total
