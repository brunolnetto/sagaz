"""The names of joins and their checks: what the decorators need of :mod:`._joins` (#629).

Imports no choreography module, so ``@on_all`` does not import the runtime.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timedelta

import sagaz.core._checks as _checks
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage._reserved import RESERVED_SAGA_PREFIX

JOIN_ATTR = "_choreography_join"
#: ``reason`` of the compensation published when a join's window ends incomplete.
JOIN_INCOMPLETE = "join incomplete"


def join_key(event_types: Iterable[str]) -> str:
    """The name of the join of *event_types*: they, sorted, joined by ``" & "``."""
    return " & ".join(sorted(event_types))


def record_name(participant: str, key: str) -> str:
    """The reserved name a join's contributions are kept under, in the participant state."""
    return f"{RESERVED_SAGA_PREFIX}join:{participant}:{key}"


def check(event_types: object, within: object) -> frozenset[str]:
    """The join's event types, checked: two or more, each a non-empty string."""
    error = SagaDefinitionError
    if isinstance(event_types, str):
        msg = "on_all() takes a set of event types, not one string"
        raise error(msg)
    types = frozenset(_checks.texts("on_all event_types", event_types, error=error))
    if len(types) < 2:
        msg = f"on_all() joins two or more event types, not {sorted(types)}"
        raise error(msg)
    seconds = within.total_seconds() if isinstance(within, timedelta) else within
    _checks.number(f"on_all({join_key(types)!r}) within", seconds, optional=True, error=error)
    return types
