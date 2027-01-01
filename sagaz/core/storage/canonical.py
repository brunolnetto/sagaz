"""Deterministic, JSON-safe canonical form for storage records.

``canonical_value`` lives in ``sagaz.kernel`` (ADR-046, #1117), whose canonical JSON is
built on it; this module re-exports it, so its import path keeps working.
"""

from sagaz.kernel._canonical_value import canonical_value

__all__ = ["canonical_value"]
