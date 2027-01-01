"""The kernel factories the conformance harness names as ``module:factory`` (#1118)."""

from __future__ import annotations

from sagaz import kernel as k


def orchestration() -> k.Step:
    """The orchestration kernel of ADR-046 section 3: ``sagaz.kernel.step``."""
    return k.step
