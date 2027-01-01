"""The pure saga kernel of ADR-046: decisions as functions of data (phase 1, #1116).

Nothing under ``sagaz.kernel`` does I/O, reads a clock, mints an id or draws randomness:
an instant is always an argument (``now``). It imports only itself and pure modules of
the standard library (``tests/unit/test_import_layering.py``), and
``scripts/check_side_effects.py`` counts no site in it (``tests/unit/kernel``).

Phase 1 holds the helpers the engines already shared; the modules they came from
delegate here, so their import paths keep working.
"""

from sagaz.kernel._backoff import delay
from sagaz.kernel._lateness import event_due, is_late, processing_due
from sagaz.kernel._levels import (
    CycleError,
    compensation_levels,
    find_cycle,
    levels,
    reverse_dependencies,
)
from sagaz.kernel._retry import is_permanent, retry_after, wait

__all__ = [
    "CycleError",
    "compensation_levels",
    "delay",
    "event_due",
    "find_cycle",
    "is_late",
    "is_permanent",
    "levels",
    "processing_due",
    "retry_after",
    "reverse_dependencies",
    "wait",
]
