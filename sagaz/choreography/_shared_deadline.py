"""The deadline a transaction's events carry (#817); defined in :mod:`sagaz.core._shared_deadline`.

It moved to ``sagaz.core`` so that the event envelope, which carries it, can live in the
base layer (#776). The names stay importable from here.
"""

from sagaz.core._shared_deadline import EVENT_TIME, PROCESSING_TIME, SharedDeadline, carried

__all__ = ["EVENT_TIME", "PROCESSING_TIME", "SharedDeadline", "carried"]
