"""Joins in a choreography's protocol (#1034): their checks and what the graph reads of them.

A role declares each join it runs with ``Role(joins=[{"order.created", "payment.received"}])``:
the participant handles each of those event types as a contribution, and runs its handler
once all of them arrived (``@on_all``, #629). Imports no choreography module but the
leaves, so the protocol and the graph checks can both use it.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from sagaz.choreography._join_names import join_key
from sagaz.choreography._protocol_checks import event_types, fail

__all__ = ["check_joins", "compensations", "join_key", "keys", "serialized"]


def check_joins(value: object, handled: Mapping[str, frozenset[str]]) -> frozenset[frozenset[str]]:
    """The joins of a role, checked against what it handles.

    Each join has two or more event types, each handled by the role, and feeds no other
    join; its event types share their emissions, since the join's handler emits them.
    """
    if isinstance(value, str) or not isinstance(value, Iterable):
        msg = f"joins must be a list of sets of event types, not {value!r}"
        raise fail(msg)
    joins: list[frozenset[str]] = []
    for item in value:
        if isinstance(item, str):
            msg = f"each join is a set of event types, not one string {item!r}"
            raise fail(msg)
        types = event_types("each join", item)
        _check_one(types, handled, joins)
        joins.append(types)
    return frozenset(joins)


def _check_one(
    types: frozenset[str], handled: Mapping[str, frozenset[str]], joins: list[frozenset[str]]
) -> None:
    name = join_key(types)
    if len(types) < 2:
        msg = f"join {name!r} joins two or more event types"
        raise fail(msg)
    if missing := sorted(types - handled.keys()):
        msg = f"join {name!r} names {missing}, which the role does not handle (handles=)"
        raise fail(msg)
    for other in joins:
        if shared := sorted(types & other):
            msg = f"{shared} feed both join {join_key(other)!r} and join {name!r}"
            raise fail(msg)
    emissions = {handled[kind] for kind in types}
    if len(emissions) > 1:
        detail = "; ".join(f"{kind!r} emits {sorted(handled[kind])}" for kind in sorted(types))
        msg = f"the event types of join {name!r} must emit the same types, as its handler: {detail}"
        raise fail(msg)


def keys(joins: Iterable[frozenset[str]]) -> frozenset[str]:
    """The names of *joins* (``join_key``): what ``compensates=`` uses for a join."""
    return frozenset(join_key(types) for types in joins)


def serialized(joins: Iterable[frozenset[str]]) -> list[list[str]]:
    """*joins* as plain data: each a sorted list, the lists sorted."""
    return sorted(sorted(types) for types in joins)


def compensations(values: object, joins: frozenset[frozenset[str]]) -> frozenset[str]:
    """``compensates=``, checked: event types, and the names of the role's *joins*."""
    names = keys(joins)
    if isinstance(values, str) or not isinstance(values, Iterable):
        msg = f"compensates must be a list of event types, not {values!r}"
        raise fail(msg)
    items = list(values)
    of_joins = [item for item in items if item in names]
    if len(set(of_joins)) != len(of_joins):
        msg = f"compensates names a join twice: {sorted(of_joins)}"
        raise fail(msg)
    events = event_types("compensates", [i for i in items if i not in names])
    if fed := sorted(events & frozenset().union(*joins)):
        msg = f"compensates names {fed}, which feed a join: name the join (join_key) instead"
        raise fail(msg)
    return events | set(of_joins)
