"""``sagaz.kernel`` has no side-effect site (ADR-046, #1116).

``scripts/check_side_effects.py`` is the inventory of the whole library; here its per-package
counts must show nothing for ``kernel``: no clock, id, sleep or scheduling call, and no
``default_factory`` that reads one.
"""

from __future__ import annotations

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
