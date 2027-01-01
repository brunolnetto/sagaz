"""Hold the library's side-effect sites to a baseline that can only go down (ADR-046).

ADR-046 moves the saga engine towards a deterministic kernel: decisions that do not read
the clock, mint ids, sleep or schedule tasks themselves. Phase 0 is this ratchet. It parses
every module of ``sagaz/`` with ``ast`` (so comments, docstrings and strings do not count),
without ``sagaz/examples`` and ``sagaz/demonstrations``, and counts the call sites of each
category per package:

- ``clock``: ``datetime.now/utcnow/today``, ``date.today``, ``time.time/monotonic/
  perf_counter`` (and their ``_ns`` forms), ``loop.time()``;
- ``ids``: ``uuid1``, ``uuid4``, ``secrets.*``, ``random.*``, ``os.urandom``;
- ``indirect``: calls to local clock or id helpers (``_now()``, ``utcnow()``,
  ``_new_id()``) and ``field(default_factory=_now)`` style references, which read the
  clock or mint an id whenever a record is built without that field. A bare ``utcnow()``
  counts as ``clock`` and ``indirect``, as in the ADR's inventory;
- ``sleep``: ``asyncio.sleep``, ``time.sleep``, ``asyncio.wait_for``, ``asyncio.timeout``,
  ``asyncio.timeout_at``, ``loop.call_later/call_at``;
- ``sched``: ``asyncio.gather/create_task/ensure_future/as_completed/wait/shield``,
  ``asyncio.TaskGroup``, ``asyncio.Queue`` and its variants, ``<any>.create_task``.

``scripts/side_effects_baseline.json`` records the counts per package and per file. The
check fails when they differ:

- a count went up: a new site was added. Inject the clock, id source or scheduler instead,
  or, when the site belongs in the shell, raise the baseline with ``--update`` and say why
  in the PR;
- a count went down: lower the baseline with ``--update``, so the gain is kept;
- sites moved between files of a package: refresh the baseline with ``--update``.

    python scripts/check_side_effects.py            # check against the baseline
    python scripts/check_side_effects.py --update   # rewrite the baseline
    python scripts/check_side_effects.py --report   # print the table per package
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "sagaz"
EXCLUDED = ("examples", "demonstrations")
BASELINE = Path("scripts") / "side_effects_baseline.json"
ABOUT = (
    "Side-effect sites per package and per file (ADR-046, phase 0). Written by "
    "`python scripts/check_side_effects.py --update`; do not edit by hand."
)
CATEGORIES = ("clock", "ids", "indirect", "sleep", "sched")

CLOCK_ATTRS = {
    ("datetime", "now"),
    ("datetime", "utcnow"),
    ("datetime", "today"),
    ("date", "today"),
    ("time", "time"),
    ("time", "time_ns"),
    ("time", "monotonic"),
    ("time", "monotonic_ns"),
    ("time", "perf_counter"),
    ("time", "perf_counter_ns"),
}
CLOCK_BARE = {"monotonic", "perf_counter", "utcnow"}
ID_ATTRS = {"uuid4", "uuid1", "urandom"}
ID_BARE = {"uuid4", "uuid1", "urandom", "token_hex", "token_bytes", "token_urlsafe"}
ID_MODULES = {"secrets", "random"}
SLEEP_ATTRS = {
    ("asyncio", "sleep"),
    ("time", "sleep"),
    ("asyncio", "wait_for"),
    ("asyncio", "timeout"),
    ("asyncio", "timeout_at"),
}
SLEEP_METHODS = {"call_later", "call_at"}
SLEEP_BARE = {"sleep", "_sleep", "wait_for"}
SCHED_ASYNCIO = {
    "gather",
    "create_task",
    "ensure_future",
    "as_completed",
    "wait",
    "shield",
    "TaskGroup",
    "Queue",
    "PriorityQueue",
    "LifoQueue",
}
SCHED_BARE = {"gather", "create_task", "as_completed", "ensure_future"}
HELPER = re.compile(r"^_?(now|utcnow|utc_now|now_utc|new_id)$")
FACTORY_REFS = {"datetime.now", "datetime.utcnow", "uuid.uuid4", "time.time"}


@dataclass(frozen=True, order=True)
class Site:
    """One side-effect call site."""

    path: str
    line: int
    category: str
    name: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.category}: {self.name}"


def dotted(node: ast.AST) -> str:
    """``a.b.c`` for a name or attribute chain; ``f()`` for a call; ``?`` otherwise."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{dotted(node.value)}.{node.attr}"
    if isinstance(node, ast.Call):
        return dotted(node.func) + "()"
    return "?"


def _classify_attribute(func: ast.Attribute) -> str | None:
    base = dotted(func.value)
    last = base.split(".")[-1].rstrip("()")
    pair = (last, func.attr)
    if pair in CLOCK_ATTRS or (func.attr == "time" and "loop" in base):
        return "clock"
    if func.attr in ID_ATTRS or last in ID_MODULES:
        return "ids"
    if pair in SLEEP_ATTRS or func.attr in SLEEP_METHODS:
        return "sleep"
    if (last == "asyncio" and func.attr in SCHED_ASYNCIO) or func.attr == "create_task":
        return "sched"
    return None


def _classify_name(func: ast.Name) -> str | None:
    table = {"clock": CLOCK_BARE, "ids": ID_BARE, "sleep": SLEEP_BARE, "sched": SCHED_BARE}
    return next((category for category, names in table.items() if func.id in names), None)


def classify(call: ast.Call) -> str | None:
    """The category of a direct side-effect call, or None."""
    if isinstance(call.func, ast.Attribute):
        return _classify_attribute(call.func)
    if isinstance(call.func, ast.Name):
        return _classify_name(call.func)
    return None


def is_factory_ref(node: ast.AST) -> bool:
    """A reference (not a call) to a clock or id source, as in ``default_factory=_now``."""
    if isinstance(node, ast.Name):
        return bool(HELPER.match(node.id)) or node.id in ("uuid4", "utcnow")
    return isinstance(node, ast.Attribute) and dotted(node) in FACTORY_REFS


class _Visitor(ast.NodeVisitor):
    def __init__(self, path: str) -> None:
        self.path = path
        self.sites: list[Site] = []

    def _add(self, category: str, node: ast.AST, name: str) -> None:
        self.sites.append(Site(self.path, getattr(node, "lineno", 0), category, name))

    def visit_keyword(self, node: ast.keyword) -> None:
        if node.arg == "default_factory" and is_factory_ref(node.value):
            self._add("indirect", node.value, "default_factory=" + dotted(node.value))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if isinstance(node.func, ast.Name) and HELPER.match(node.func.id):
            self._add("indirect", node, node.func.id + "()")
        category = classify(node)
        if category:
            self._add(category, node, dotted(node.func) + "()")
        self.generic_visit(node)


def sites_in(source: str, path: str) -> list[Site]:
    """The side-effect sites of one module's source."""
    visitor = _Visitor(path)
    visitor.visit(ast.parse(source))
    return visitor.sites


def package_of(relative: Path) -> str:
    """The inventory row of a module path relative to ``sagaz/``."""
    parts = relative.parts
    if len(parts) == 1:
        return "sagaz (top-level modules)"
    if parts[0] == "core":
        return f"core/{parts[1]}" if len(parts) > 2 else "core (top-level modules)"
    return parts[0]


def modules(root: Path) -> list[Path]:
    """The library's modules under *root*/sagaz, without examples and demonstrations."""
    package = root / PACKAGE
    return [
        path
        for path in sorted(package.rglob("*.py"))
        if path.relative_to(package).parts[0] not in EXCLUDED
    ]


def collect(root: Path) -> list[Site]:
    """Every side-effect site of the library, in path order."""
    found: list[Site] = []
    for path in modules(root):
        found += sites_in(path.read_text(encoding="utf-8"), path.relative_to(root).as_posix())
    return sorted(found)


def _nested(pairs: Counter[tuple[str, str]]) -> dict[str, dict[str, int]]:
    table: dict[str, dict[str, int]] = defaultdict(dict)
    for (key, category), count in sorted(pairs.items()):
        table[key][category] = count
    return dict(table)


def count(sites: list[Site]) -> dict[str, dict[str, dict[str, int]]]:
    """Counts per package and per file, each ``{key: {category: n}}``, zeros left out."""
    per_package = Counter(
        (package_of(Path(s.path).relative_to(PACKAGE)), s.category) for s in sites
    )
    per_file = Counter((s.path, s.category) for s in sites)
    return {"packages": _nested(per_package), "files": _nested(per_file)}


def _flat(table: dict[str, dict[str, int]]) -> Counter[tuple[str, str]]:
    return Counter({(key, cat): n for key, row in table.items() for cat, n in row.items()})


def compare(recorded: dict, found: dict, sites: list[Site]) -> list[str]:
    """One message per difference between the baseline and today's counts."""
    old, new = _flat(recorded["packages"]), _flat(found["packages"])
    added, removed = [], []
    for key in sorted(old.keys() | new.keys()):
        package, category = key
        if new[key] > old[key]:
            added.append(f"{package}: {category}: {new[key]} found, baseline {old[key]}")
        elif new[key] < old[key]:
            removed.append(
                f"{package}: {category}: {new[key]} found, baseline {old[key]}: "
                f"lower it with `python scripts/check_side_effects.py --update`"
            )
    messages = added + removed
    if added:
        messages += _added_sites(recorded["files"], found["files"], sites)
    if not messages and recorded["files"] != found["files"]:
        messages.append(
            "sites moved between files: refresh the baseline with "
            "`python scripts/check_side_effects.py --update`"
        )
    return messages


def _added_sites(old_files: dict, new_files: dict, sites: list[Site]) -> list[str]:
    """The sites of each (file, category) whose count went up: the new one is among them."""
    old, new = _flat(old_files), _flat(new_files)
    grown = {key for key in new if new[key] > old[key]}
    lines = [f"  {site}" for site in sites if (site.path, site.category) in grown]
    return (
        ["Sites in the files that gained one (the new one is among them):", *lines] if lines else []
    )


def report(found: dict) -> str:
    """A markdown table per package, the largest first, with a total row."""
    rows = found["packages"]
    lines = ["| Package | " + " | ".join(CATEGORIES) + " | Total |"]
    lines.append("|---|" + "---:|" * (len(CATEGORIES) + 1))
    totals: Counter[str] = Counter()
    for package in sorted(rows, key=lambda p: (-sum(rows[p].values()), p)):
        row = Counter(rows[package])
        totals.update(row)
        cells = " | ".join(str(row[c]) for c in CATEGORIES)
        lines.append(f"| {package} | {cells} | {sum(row.values())} |")
    cells = " | ".join(f"**{totals[c]}**" for c in CATEGORIES)
    lines.append(f"| **Library total** | {cells} | **{sum(totals.values())}** |")
    return "\n".join(lines)


def write_baseline(path: Path, found: dict) -> None:
    """Write *found* as the baseline, sorted and stable."""
    document = {"about": ABOUT, **found}
    path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None, root: Path = ROOT) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--update", action="store_true", help="rewrite the baseline")
    mode.add_argument("--report", action="store_true", help="print the counts per package")
    args = parser.parse_args(argv)
    sites = collect(root)
    found = count(sites)
    baseline = root / BASELINE
    if args.report:
        print(report(found))
        return 0
    if args.update:
        write_baseline(baseline, found)
        print(f"✓ wrote {BASELINE}")
        return 0
    if not baseline.exists():
        print(f"No baseline at {BASELINE}: run with --update.")
        return 1
    messages = compare(json.loads(baseline.read_text(encoding="utf-8")), found, sites)
    for message in messages:
        print(message)
    if messages:
        print("Side-effect sites differ from the baseline (ADR-046): see the messages above.")
        return 1
    totals = Counter(site.category for site in sites)
    print("✓ side-effect sites on baseline: " + ", ".join(f"{c}={totals[c]}" for c in CATEGORIES))
    return 0


if __name__ == "__main__":
    sys.exit(main())
