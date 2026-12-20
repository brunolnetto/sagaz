"""Role scripts and the Choreographer: what a choreography's shared package exports (ADR-044).

A :class:`Choreographer` holds one :class:`~sagaz.choreography.protocol.Choreography` and
the :class:`RoleScript` of some of its roles. A role script is the skeleton every service
playing the role has in common: methods marked :func:`handles` and :func:`compensates`,
with no body. The service subclasses it and implements them::

    class InventoryScript(RoleScript, role="inventory"):
        @handles("order.created")
        async def reserve(self, event: Event) -> dict: ...

        @compensates("order.created")
        async def release(self, event: Event) -> None: ...

    checkout_choreographer = Choreographer(checkout, scripts=[InventoryScript])

    # in the inventory service
    class Inventory(checkout_choreographer.script("inventory")):
        async def reserve(self, event): ...
        async def release(self, event): ...

A method has the signature ``(self, event: Event)``; a handler returns the payload of the
event its handled event declares (#755). A script **is** a participant (#757): an instance
binds each method through the public ``ChoreographedSaga.on()``, resolved by name so the
service's override wins, with what its role emits and where it pivots. An engine registers
it as any participant and applies the same checks.

A script carries no routing between participants, no local policy (retries, timeouts,
state, listeners) and no business logic.
"""

from __future__ import annotations

import inspect
from abc import ABC
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import ClassVar, TypeVar

import sagaz.choreography._roles as _roles
import sagaz.core._checks as _checks
from sagaz.choreography.decorators import (
    call_maybe_async,
    get_compensated_event_type,
    get_event_type,
)
from sagaz.choreography.events import Event
from sagaz.choreography.protocol import Choreography, check_event_type
from sagaz.choreography.saga import ChoreographedSaga
from sagaz.core.exceptions import SagaDefinitionError

F = TypeVar("F", bound=Callable[..., object])

_HANDLES_ATTR = "_sagaz_script_handles"
_COMPENSATES_ATTR = "_sagaz_script_compensates"
_ABSTRACT = "__isabstractmethod__"  # what abc.abstractmethod sets
#: Local policy a shared script may not set; the service's subclass may (#757).
_LOCAL_POLICY = ("deadline_policy", "max_tracked_transactions", "retry_policy")


def _mark(decorator: str, attr: str, event_type: str) -> Callable[[F], F]:
    where = f"@{decorator}({event_type!r})"
    check_event_type(f"@{decorator}: event_type", event_type)

    def mark(fn: F) -> F:
        try:
            inspect.signature(fn).bind(None, None)
        except (TypeError, ValueError) as exc:
            msg = f"{where} marks {fn!r}, which is not a method (self, event: Event)"
            raise SagaDefinitionError(msg) from exc
        setattr(fn, attr, event_type)
        setattr(fn, _ABSTRACT, True)  # the service implements it
        return fn

    return mark


def handles(event_type: str) -> Callable[[F], F]:
    """Mark a :class:`RoleScript` method as the handler of *event_type*.

    The method is abstract: a service implements it by overriding it **without** the
    decorator. It receives the ``Event`` and returns the payload of the event that the
    role's ``handles[event_type]`` declares (#757).
    """
    return _mark("handles", _HANDLES_ATTR, event_type)


def compensates(event_type: str) -> Callable[[F], F]:
    """Mark a :class:`RoleScript` method as the compensation of *event_type*'s action.

    Abstract, like :func:`handles`; it receives the original event.
    """
    return _mark("compensates", _COMPENSATES_ATTR, event_type)


def _marked(cls: type, attr: str, decorator: str) -> Mapping[str, str]:
    """Each event type *attr* marks in *cls* and its bases, to the method's name."""
    found: dict[str, str] = {}
    for klass in reversed(cls.__mro__):
        for method, value in vars(klass).items():
            event_type = getattr(value, attr, None)
            if event_type is None:
                continue
            if found.get(event_type, method) != method:
                msg = (
                    f"{cls.__name__} has two @{decorator}({event_type!r}) methods: "
                    f"{found[event_type]} and {method}"
                )
                raise SagaDefinitionError(msg)
            found[event_type] = method
    return MappingProxyType(dict(sorted(found.items())))


class RoleScript(ChoreographedSaga, ABC):  # abstract: the @handles, @compensates methods
    """The skeleton of a role: the part every service playing it has in common.

    Bind a subclass to its role with ``class X(RoleScript, role="inventory")``; a subclass
    of a bound script keeps its role. Mark methods with :func:`handles` and
    :func:`compensates`; the handled and compensated event types must be exactly the
    role's, which :class:`Choreographer` checks. A script declares no emitted types: they
    come from the role.

    An instance is a ``ChoreographedSaga`` named after its role (#757). Its handlers are
    bound with ``on()``: a handler whose event declares one emitted type returns that
    event's payload, which is emitted; one that declares several calls ``self.emit()``;
    one that declares none (terminal) returns ``None``. A handler that must emit and does
    not fails, as any handler failure. Retries and timeouts are the engine's defaults.

    Raises:
        SagaDefinitionError: on the class, a method marked ``@on_event`` or
            ``@compensate`` (a script's handlers are ``@handles`` / ``@compensates``), or
            a class binding a role that sets local policy (``deadline_policy``,
            ``max_tracked_transactions``, ``retry_policy``); on an instance, a script that
            no ``Choreographer`` holds, so its role is unknown.
    """

    #: The name of the role this script plays, or ``None`` for an unbound base.
    role: ClassVar[str | None] = None
    #: Each handled event type mapped to the name of its method.
    handled: ClassVar[Mapping[str, str]] = MappingProxyType({})
    #: Each compensated event type mapped to the name of its method.
    compensated: ClassVar[Mapping[str, str]] = MappingProxyType({})
    #: The blueprint of the ``Choreographer`` holding the script, or ``None``.
    choreography: ClassVar[Choreography | None] = None

    def __init_subclass__(cls, *, role: str | None = None, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        _no_local_policy(cls, binds=role is not None)
        if role is not None:
            _checks.text(f"{cls.__name__}: role", role, error=SagaDefinitionError)
            if cls.role is not None and cls.role != role:
                msg = f"{cls.__name__} plays {cls.role!r} already: it cannot bind role={role!r}"
                raise SagaDefinitionError(msg)
            cls.role = role
        cls.handled = _marked(cls, _HANDLES_ATTR, "handles")
        cls.compensated = _marked(cls, _COMPENSATES_ATTR, "compensates")

    def __init__(
        self, saga_id: str | None = None, name: str | None = None, formerly: Iterable[str] = ()
    ) -> None:
        cls = type(self)
        if cls.choreography is None or cls.role is None:
            msg = f"{cls.__name__} is in no Choreographer: what its role emits is unknown"
            raise SagaDefinitionError(msg)
        super().__init__(saga_id, cls.role if name is None else name, formerly)
        role = cls.choreography.roles[cls.role]
        for event_type, method in cls.handled.items():
            emits = role.handles[event_type]
            undo = cls.compensated.get(event_type)
            self.on(
                event_type,
                _emitting(getattr(self, method), event_type, emits),
                None if undo is None else _alone(getattr(self, undo)),
                emits=emits,
                pivot=event_type in role.pivots,
            )
            if emits:  # it must emit one of them, whoever registers it
                self._expected[event_type] = emits


def _no_local_policy(cls: type, *, binds: bool) -> None:
    """Refuse handlers marked with retries and timeouts, and a shared script's local policy."""
    for attr, value in vars(cls).items():
        if get_event_type(value) is not None or get_compensated_event_type(value) is not None:
            msg = (
                f"{cls.__name__}.{attr} is marked @on_event or @compensate: a script's methods "
                "are @handles / @compensates, and retries and timeouts are the engine's"
            )
            raise SagaDefinitionError(msg)
    if binds and (policy := sorted(set(_LOCAL_POLICY) & set(vars(cls)))):
        msg = f"{cls.__name__} sets local policy {policy}: a service's subclass sets it"
        raise SagaDefinitionError(msg)


def _alone(method: Callable[[Event], object]) -> Callable[[Event, ChoreographedSaga], object]:
    """*method*, called as ``on()`` calls a compensation: ``fn(event, participant)``."""

    def call(event: Event, participant: ChoreographedSaga) -> object:
        return method(event)

    return call


def _emitting(
    method: Callable[[Event], object], event_type: str, emits: frozenset[str]
) -> Callable[[Event, ChoreographedSaga], Awaitable[None]]:
    """A script handler: emits what *method* returns when *event_type* declares one type."""

    async def run(event: Event, participant: ChoreographedSaga) -> None:
        payload = await call_maybe_async(method, event)
        if payload is None or not emits:  # emitted nothing (checked after), or terminal
            return
        what = f"{participant.name}'s handler of {event_type!r} returned a payload"
        if len(emits) > 1:
            msg = f"{what}, but it may emit {sorted(emits)}: it calls self.emit() instead"
        elif not isinstance(payload, Mapping):
            msg = f"{what} of type {type(payload).__name__}, not a mapping"
        else:
            await participant.emit(min(emits), dict(payload))
            return
        raise _roles.violation(participant.name, event_type, _roles.BAD_PAYLOAD, msg)

    return run


@dataclass(frozen=True, init=False)
class Choreographer:
    """One choreography and its role scripts, as a shared package exports them.

    It runs nowhere: it is the contract every service imports (ADR-044). A role may have
    no script; its services then write a ``ChoreographedSaga`` by hand.

    Raises:
        SagaDefinitionError: a script is not a bound ``RoleScript``, plays a role the
            choreography does not declare, plays a role another script plays, or handles
            or compensates event types other than its role's.
    """

    choreography: Choreography
    scripts: Mapping[str, type[RoleScript]]

    def __init__(
        self, choreography: Choreography, scripts: Iterable[type[RoleScript]] = ()
    ) -> None:
        _checks.instance("choreography", choreography, Choreography, error=SagaDefinitionError)
        bound: dict[str, type[RoleScript]] = {}
        for script in scripts:
            role = _role_of(choreography, script)
            if role in bound:
                msg = f"role {role!r} has two scripts: {bound[role].__name__} and {script.__name__}"
                raise SagaDefinitionError(msg)
            _matches(choreography, role, script)
            _free(choreography, script)
            bound[role] = script
        for script in bound.values():  # what its instances emit, and where they pivot (#757)
            script.choreography = choreography
        object.__setattr__(self, "choreography", choreography)
        object.__setattr__(self, "scripts", MappingProxyType(dict(sorted(bound.items()))))

    def script(self, role: str) -> type[RoleScript]:
        """The script of *role* (by its current or a former name), to subclass."""
        name = self.choreography.role_name(role)
        if name is None or name not in self.scripts:
            msg = f"{self.choreography.name!r} has no script for role {role!r}"
            raise KeyError(msg)
        return self.scripts[name]


def _role_of(choreography: Choreography, script: object) -> str:
    if not (isinstance(script, type) and issubclass(script, RoleScript)):
        msg = f"scripts must be RoleScript subclasses, not {script!r}"
        raise SagaDefinitionError(msg)
    if script.role is None:
        msg = (
            f"{script.__name__} binds no role: write class {script.__name__}(RoleScript, role=...)"
        )
        raise SagaDefinitionError(msg)
    if script.role not in choreography.roles:
        current = choreography.role_name(script.role)
        hint = f" (it was renamed {current!r})" if current else ""
        msg = (
            f"{script.__name__} plays role {script.role!r}, which {choreography.name!r} "
            f"does not declare{hint}"
        )
        raise SagaDefinitionError(msg)
    return script.role


def _free(choreography: Choreography, script: type[RoleScript]) -> None:
    """Refuse *script* when another blueprint holds it already."""
    held = script.choreography
    if held is not None and held != choreography:
        msg = (
            f"{script.__name__} is held by choreography {held.name!r} {held.version}"
            f" ({held.digest}) already: one script, one blueprint"
        )
        raise SagaDefinitionError(msg)


def _matches(choreography: Choreography, role: str, script: type[RoleScript]) -> None:
    """Refuse *script* when its handled or compensated event types differ from *role*'s."""
    declared = choreography.roles[role]
    problems = [
        *_roles.difference("@handles", script.handled, declared.handles),
        *_roles.difference("@compensates", script.compensated, declared.compensates),
    ]
    if problems:
        msg = f"{script.__name__} does not match role {role!r}: " + "; ".join(problems)
        raise SagaDefinitionError(msg)
