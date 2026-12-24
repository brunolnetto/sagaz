"""Choreographies for tests whose engines and trackers only need completion events.

``completion_events=`` on engines and trackers went in 3.0 (#758): which events end a
transaction is declared by a ``Choreography``. A tracker uses nothing else of it, so
:func:`ending` gives one whose only role, an observer, emits the completion events.
"""

from __future__ import annotations

from collections.abc import Iterable

from sagaz.choreography.protocol import Choreography, Role


def ending(*events: str | Iterable[str], name: str = "test") -> Choreography:
    """A choreography whose completion events are *events* (strings or collections)."""
    flat: set[str] = set()
    for event in events:
        flat |= {event} if isinstance(event, str) else set(event)
    return Choreography(name, roles={"observer": Role(emits=flat)}, completion_events=flat)


def blueprint(
    participants: Iterable[object],
    completion: str | Iterable[str],
    *,
    entries: dict[str, Iterable[str]] | None = None,
    name: str = "test",
) -> Choreography:
    """The choreography *participants* play, read from what each one declares.

    A handler's emitted types are its ``emits=``; a handler that declares none is a
    terminal one. *entries* gives a participant's entry points (``begin()``), and
    *completion* the completion events.
    """
    roles = {}
    for participant in participants:
        p = participant  # a ChoreographedSaga: read its declarations
        handled = {t: set(p._emits.get(t, ())) for t in p._handlers}  # type: ignore[attr-defined]
        roles[p.name] = Role(  # type: ignore[attr-defined]
            handles=handled,
            emits=set((entries or {}).get(p.name, ())),  # type: ignore[attr-defined]
            compensates=set(p._compensators),  # type: ignore[attr-defined]
            pivots=set(p._pivots),  # type: ignore[attr-defined]
            joins=[set(j.types) for j in p._joins.all()],  # type: ignore[attr-defined]
        )
    done = {completion} if isinstance(completion, str) else set(completion)
    covered = {t for role in roles.values() for t in (*role.handles, *role.emits)}
    if missing := done - covered:  # published by services the test does not run
        roles["outside"] = Role(emits=missing)
    return Choreography(name, roles=roles, completion_events=done)
