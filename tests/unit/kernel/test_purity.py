"""``sagaz.kernel`` has no side-effect site (ADR-046, #1116).

``scripts/check_side_effects.py`` is the inventory of the whole library; here its per-package
counts must show nothing for ``kernel``: no clock, id, sleep or scheduling call, and no
``default_factory`` that reads one.
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "scripts" / "check_side_effects.py"


def _script():
    spec = importlib.util.spec_from_file_location("check_side_effects", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["check_side_effects"] = module  # dataclasses look the module up
    spec.loader.exec_module(module)
    return module


def test_the_kernel_has_modules_the_inventory_reads():
    check = _script()
    kernel = [p for p in check.modules(ROOT) if p.relative_to(ROOT / "sagaz").parts[0] == "kernel"]
    assert kernel, "the inventory no longer reads sagaz/kernel"
    assert {check.package_of(p.relative_to(ROOT / "sagaz")) for p in kernel} == {"kernel"}


def test_the_kernel_counts_zero_side_effect_sites():
    check = _script()
    sites = check.collect(ROOT)
    counts = check.count(sites)
    assert "kernel" not in counts["packages"], counts["packages"].get("kernel")
    assert [str(s) for s in sites if s.path.startswith("sagaz/kernel/")] == []


#: What the kernel may take from ``uuid``: ``uuid5`` hashes its inputs, so the same
#: transaction, participant and counter give the same id in every process (ADR-046
#: section 5, #1117). ``uuid1`` reads the clock and the MAC address, ``uuid4`` draws
#: randomness: both are id sites.
UUID_ALLOWED = {"UUID", "uuid5", "NAMESPACE_URL", "NAMESPACE_DNS", "NAMESPACE_OID"}


def _uuid_uses(tree: ast.AST) -> set[str]:
    used: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "uuid":
            used |= {alias.name for alias in node.names}
        elif isinstance(node, ast.Import) and any(a.name == "uuid" for a in node.names):
            used.add("import uuid")
        elif isinstance(node, ast.Attribute) and node.attr in {"uuid1", "uuid4", "getnode"}:
            used.add(node.attr)
        elif isinstance(node, ast.Name) and node.id in {"uuid1", "uuid4", "getnode"}:
            used.add(node.id)
    return used


def test_the_kernel_takes_only_uuid5_from_uuid():
    kernel = ROOT / "sagaz" / "kernel"
    used = {
        f"{path.name}: {name}"
        for path in sorted(kernel.rglob("*.py"))
        for name in _uuid_uses(ast.parse(path.read_text(encoding="utf-8")))
        if name not in UUID_ALLOWED
    }
    assert used == set(), "the kernel derives ids with uuid5 only"


def test_the_inventory_counts_uuid4_but_not_uuid5():
    check = _script()
    calls = {
        text: check.classify(ast.parse(text, mode="eval").body)
        for text in ("uuid.uuid4()", "uuid4()", "uuid.uuid1()", "uuid.uuid5(ns, n)", "uuid5(ns, n)")
    }
    assert calls == {
        "uuid.uuid4()": "ids",
        "uuid4()": "ids",
        "uuid.uuid1()": "ids",
        "uuid.uuid5(ns, n)": None,
        "uuid5(ns, n)": None,
    }
