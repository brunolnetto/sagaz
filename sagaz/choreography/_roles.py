"""Enforcing a choreography's roles on its participants (#757, ADR-044).

An engine built with ``choreography=`` binds each participant it registers to its
:class:`~sagaz.choreography.protocol.Role`, found by the participant's name (or a former
name), and refuses one whose handlers, compensations, pivots or declared ``emits=``
differ from it. Once bound, a participant may only emit what its role declares:

- in a handler, the event types ``Role.handles`` maps the handled event to;
- outside a handler (``begin()``, or ``emit()`` with no event in hand), the role's
  entry points, ``Role.emits``.

Anything else raises :class:`ContractViolationError`, counted in
``sagaz_choreography_contract_violations_total``. A handler whose event declares
emitted types and that emits none of them fails the same way: a handler failure,
retried and then compensated, never a transaction that silently stops.

Without ``choreography=`` nothing here applies, except to a ``RoleScript``, whose
expectations come from its own role: an ``emit()`` of a type a handler did not declare
only logs a warning, as before.
"""

from __future__ import annotations

import logging
import warnings
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from typing import TYPE_CHECKING, Protocol

import sagaz.core._checks as _checks
from sagaz.choreography._protocol_joins import keys as join_keys
from sagaz.choreography.protocol import Choreography, Role
from sagaz.core.exceptions import SagaDefinitionError, SagaError

if TYPE_CHECKING:
    import prometheus_client

    from sagaz.choreography.events import Event

logger = logging.getLogger(__name__)

#: ``violation`` label: an ``emit()`` or ``begin()`` of a type the role does not declare.
UNDECLARED_EMIT = "undeclared_emit"
#: ``violation`` label: a handler that declares emitted types and emitted none of them.
MISSING_EMIT = "missing_emit"
#: ``violation`` label: a script method returned something that cannot be emitted.
BAD_PAYLOAD = "bad_payload"

CONTRACT_VIOLATIONS: prometheus_client.Counter | None
try:
    from prometheus_client import Counter

    CONTRACT_VIOLATIONS = Counter(
        "sagaz_choreography_contract_violations_total",
        "Emissions refused because they differ from the participant's role (#757)",
        ["participant", "event_type", "violation"],
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    CONTRACT_VIOLATIONS = None


class ContractViolationError(SagaError):
    """A participant did what its role in the choreography does not declare (#757).

    Raised in a handler, it is a handler failure: retried, then compensated.

    Attributes:
        participant: The participant's name.
        event_type: The event type involved: the one emitted, or the one handled.
        violation: ``"undeclared_emit"``, ``"missing_emit"`` or ``"bad_payload"``.
    """

    def __init__(self, participant: str, event_type: str, violation: str, message: str) -> None:
        super().__init__(message)
        self.participant = participant
        self.event_type = event_type
        self.violation = violation


def violation(participant: str, event_type: str, kind: str, message: str) -> ContractViolationError:
    """Count a violation and return its exception, for the caller to raise."""
    if CONTRACT_VIOLATIONS is not None:
        CONTRACT_VIOLATIONS.labels(participant, event_type, kind).inc()
    logger.warning(message)
    return ContractViolationError(participant, event_type, kind, message)


class _Join(Protocol):
    @property
    def key(self) -> str: ...


class _Joins(Protocol):
    def all(self) -> Sequence[_Join]: ...


class Participant(Protocol):
    """What enforcement reads and sets on a ``ChoreographedSaga``."""

    name: str
    _handlers: dict[str, object]
    _compensators: dict[str, object]
    _pivots: set[str]
    _emits: dict[str, frozenset[str]]
    _role: Role | None
    _expected: dict[str, frozenset[str]]
    _stamp: str | None
    _convergent: frozenset[str]

    @property
    def _joins(self) -> _Joins: ...


# ----------------------------------------------------------------------
# The engine's settings
# ----------------------------------------------------------------------


def completion_events(
    choreography: Choreography | None, given: Iterable[str], owner: str = "ChoreographyEngine"
) -> tuple[Choreography | None, frozenset[str]]:
    """The blueprint of an engine or a tracker (*owner*), checked, and its completion events.

    With a blueprint, ``completion_events=`` defaults to the blueprint's, and a different
    set is refused: which events end a transaction is protocol (#626). Giving
    ``completion_events=`` at all is deprecated (#758): it stays until 3.0, with a
    ``DeprecationWarning``, in favour of the blueprint's.
    """
    _checks.instance(
        "choreography", choreography, Choreography, optional=True, error=SagaDefinitionError
    )
    events = frozenset(_checks.texts("completion_events", given))
    if events:
        warnings.warn(
            f"{owner}(completion_events=...) is deprecated and will be removed in 3.0: "
            "declare them in a Choreography and pass choreography=",
            DeprecationWarning,
            stacklevel=3,
        )
    if choreography is None:
        return None, events
    if events and events != choreography.completion_events:
        msg = (
            f"completion_events={sorted(events)} differ from those of choreography "
            f"{choreography.name!r}: {sorted(choreography.completion_events)}; leave them out"
        )
        raise SagaDefinitionError(msg)
    return choreography, choreography.completion_events


# ----------------------------------------------------------------------
# Registration
# ----------------------------------------------------------------------


def difference(what: str, actual: Iterable[str], declared: Iterable[str]) -> list[str]:
    """Each way *actual* differs from *declared*, as phrases naming *what*."""
    have, want = set(actual), set(declared)
    problems = []
    if missing := sorted(want - have):
        problems.append(f"{what} missing for {missing}")
    if extra := sorted(have - want):
        problems.append(f"{what} for {extra}, which the role does not declare")
    return problems


def _emits_differ(declared: Mapping[str, frozenset[str]], role: Role) -> list[str]:
    """``emits=`` a handler declared that contradicts the role (an undeclared one is fine)."""
    return [
        f"emits={sorted(declared[t])} on {t!r}, where the role declares {sorted(role.handles[t])}"
        for t in sorted(set(declared) & set(role.handles))
        if declared[t] != role.handles[t]
    ]


def bind(choreography: Choreography | None, participant: Participant) -> Role | None:
    """Bind *participant* to its role in *choreography*; ``None`` without a blueprint.

    It also gives the participant the blueprint's stamp, put on what it publishes (#758).

    Raises:
        SagaDefinitionError: the participant's name is no role's, or its handlers,
            compensations, pivots or declared ``emits=`` differ from its role (each
            difference listed).
    """
    if choreography is None:
        participant._stamp, participant._convergent = None, frozenset()
        return None
    name = choreography.role_name(participant.name)
    if name is None:
        msg = (
            f"participant {participant.name!r} plays no role in choreography "
            f"{choreography.name!r} (its roles: {sorted(choreography.roles)})"
        )
        raise SagaDefinitionError(msg)
    role = choreography.roles[name]
    problems = [
        *difference("handler", participant._handlers, role.handles),
        *difference("compensation", participant._compensators, role.compensates),
        *difference("pivot", participant._pivots, role.pivots),
        *difference("join", [j.key for j in participant._joins.all()], join_keys(role.joins)),
        *_emits_differ(participant._emits, role),
    ]
    if problems:
        plays = name if name == participant.name else f"{name} (formerly {participant.name!r})"
        msg = f"participant {participant.name!r} does not match role {plays!r}: " + "; ".join(
            problems
        )
        raise SagaDefinitionError(msg)
    participant._role, participant._stamp = role, choreography.stamp
    participant._convergent = choreography.convergent_entries & role.emits
    participant._expected = {t: emits for t, emits in role.handles.items() if emits}
    return role


# ----------------------------------------------------------------------
# Emission
# ----------------------------------------------------------------------

#: The event types emitted by the handler attempt running in this context.
_emitted: ContextVar[set[str] | None] = ContextVar("sagaz_choreography_emitted", default=None)


def check_emit(participant: Participant, event_type: str, cause: Event | None) -> None:
    """Refuse (bound to a role) or warn about (otherwise) an undeclared emission.

    Raises:
        ContractViolationError: *participant* is bound to a role that does not declare
            *event_type* for the handler of *cause*, or as an entry point when there is
            no cause.
    """
    role = participant._role
    if role is not None:
        allowed = role.emits if cause is None else role.handles.get(cause.event_type, frozenset())
        if event_type not in allowed:
            where = "as an entry point" if cause is None else f"on {cause.event_type!r}"
            msg = (
                f"{participant.name} may not emit {event_type!r} {where}: its role declares "
                f"{sorted(allowed)}"
            )
            raise violation(participant.name, event_type, UNDECLARED_EMIT, msg)
    elif cause is not None:
        declared = participant._emits.get(cause.event_type)
        if declared is not None and event_type not in declared:  # the diagram is wrong
            logger.warning(
                "%s emits undeclared %r on %r", participant.name, event_type, cause.event_type
            )
    if (emitted := _emitted.get()) is not None:
        emitted.add(event_type)


async def attempt(
    participant: Participant, handler: Callable[[Event], Awaitable[object]], event: Event
) -> object:
    """Run one attempt of *handler*; fail it if it emitted none of what it must.

    Raises:
        ContractViolationError: the handled event declares emitted types (a role, or a
            script's) and the handler emitted none of them.
    """
    expected = participant._expected.get(event.event_type)
    if not expected:
        return await handler(event)
    emitted: set[str] = set()
    token = _emitted.set(emitted)
    try:
        result = await handler(event)
    finally:
        _emitted.reset(token)
    if not emitted & expected:
        msg = (
            f"{participant.name}'s handler of {event.event_type!r} emitted none of "
            f"{sorted(expected)}; a handler that publishes nothing on purpose is declared "
            "with an empty set"
        )
        raise violation(participant.name, event.event_type, MISSING_EMIT, msg)
    return result
