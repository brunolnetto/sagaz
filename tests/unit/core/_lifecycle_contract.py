"""The tables of docs/reference/saga-lifecycle.md, read from the page itself (#723).

The transition tests are generated from these rows, so a row added to the contract
without a test, or a test for a row the contract dropped, fails.
"""

from __future__ import annotations

from pathlib import Path

CONTRACT = Path(__file__).parents[3] / "docs/reference/saga-lifecycle.md"


def _cell(text: str) -> str:
    return text.strip().replace("`", "").replace("**", "")


def table(heading: str, index: int = 0) -> list[dict[str, str]]:
    """The *index*-th table under the ``## heading`` of the contract, as rows by column."""
    lines = CONTRACT.read_text(encoding="utf-8").splitlines()
    start = lines.index(f"## {heading}")
    tables: list[list[str]] = []
    current: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("## "):
            break
        if line.startswith("|"):
            current.append(line)
        elif current:
            tables.append(current)
            current = []
    if current:
        tables.append(current)
    header, _rule, *body = tables[index]
    names = [_cell(c) for c in header.strip().strip("|").split("|")]
    return [
        dict(zip(names, (_cell(c) for c in row.strip().strip("|").split("|")), strict=True))
        for row in body
    ]


def statuses() -> dict[str, bool]:
    """Each status of the contract, and whether it is ended."""
    return {row["Status"]: row["Ended"] == "yes" for row in table("The statuses")}


def orchestrated() -> list[dict[str, str]]:
    """The orchestrated transitions: ``From``, ``Event``, ``To``, ``When``."""
    return table("Transitions: orchestrated sagas")


def choreographed() -> list[dict[str, str]]:
    """The choreographed transitions: ``From``, ``Fact``, ``To``."""
    return table("Transitions: choreographed transactions")


def planned_choreographed() -> list[dict[str, str]]:
    """The choreographed transitions #665 plans (ADR-045), not implemented: ``From``,
    ``Fact``, ``To``. Kept apart from :func:`choreographed` until they are."""
    return table("Choreographed forward recovery (planned)")


def targets(row: dict[str, str]) -> list[str]:
    """The ``To`` cell's statuses: ``SagaResolved`` may end in more than one (#715)."""
    return [s.strip() for s in row["To"].split(",")]
