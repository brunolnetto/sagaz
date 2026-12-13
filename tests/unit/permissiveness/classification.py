"""What each invalid input sagaz still accepts is, and which issue refuses it (#660, #728).

``known_accepted.json`` measures what sagaz accepts. This file says, for every entry,
whether it is:

- ``invalid``: wrong input sagaz must refuse; ``issue`` is the sub-issue that does it;
- ``deferred``: wrong input that cannot be refused without a feature another issue
  delivers; ``issue`` is that issue;
- ``by-design``: input that looks wrong but is accepted on purpose. Such an entry does
  not belong in ``known_accepted.json``: it moves to :data:`BY_DESIGN`, and
  ``test_classification`` checks that sagaz keeps accepting it.

``python -m tests.unit.permissiveness.classification`` prints what is left per issue.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Literal, NamedTuple

KNOWN = Path(__file__).with_name("known_accepted.json")


class Verdict(NamedTuple):
    kind: Literal["invalid", "deferred", "by-design"]
    issue: int
    reason: str


DEFINITIONS = 729  # saga definitions, decorators, steps and run() inputs
CONFIGURATION = 730  # configuration, environment, YAML, storage and other constructors
CHOREOGRAPHY = 731  # choreography: participants, engine, tracker, events, state
CLI = 732  # numeric command-line options

_NUMBER = "a negative or zero number where only positive ones mean anything"


def _invalid(issue: int, reason: str = _NUMBER) -> Verdict:
    return Verdict("invalid", issue, reason)


#: Every case of ``cases.py`` that sagaz accepts today.
CASES: dict[str, Verdict] = {
    # Configuration (#730) and choreography (#731): all refused now; the typo'd
    # event type waits for #626
    'begin("order.craeted") for an event type nobody handles': Verdict(
        "deferred",
        626,
        "handlers may live in other services: the engine can tell an unknown event type "
        "only once a choreography's protocol is declared",
    ),
}

#: Configuration fields, by ``Class.field``: every invalid value of the field.
FIELDS: dict[str, Verdict] = {}

#: Inputs accepted on purpose, each with its reason. None yet: every entry of the
#: inventory was found to be wrong input (or deferred).
BY_DESIGN: dict[str, str] = {}


def verdict(kind: str, entry: str) -> Verdict | None:
    """The verdict for one entry of ``known_accepted.json``."""
    if kind == "cases":
        return CASES.get(entry)
    if kind == "configuration_fields":
        return FIELDS.get(entry.split("=", 1)[0])
    if kind == "cli_options":
        return _invalid(CLI, "a numeric option with no range")
    return None


def remaining() -> Counter[int]:
    """How many known entries each issue still has to refuse."""
    known = json.loads(KNOWN.read_text())
    left: Counter[int] = Counter()
    for kind, entries in known.items():
        for entry in entries:
            found = verdict(kind, entry)
            if found is not None:
                left[found.issue] += 1
    return left


if __name__ == "__main__":
    for issue, count in sorted(remaining().items()):
        sys.stdout.write(f"#{issue}: {count}\n")
