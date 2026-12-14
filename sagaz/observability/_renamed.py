"""Metrics renamed to ``sagaz_*`` (#572); defined in :mod:`sagaz.core._renamed`.

It moved to ``sagaz.core`` so that the outbox, which records renamed metrics, does not
import ``sagaz.observability`` (#776). The names stay importable from here until 3.0
removes the old metric names.
"""

from sagaz.core._renamed import OLD_NAMES_ENV, Both, M, emit_old_names, renamed

__all__ = ["OLD_NAMES_ENV", "Both", "M", "emit_old_names", "renamed"]
