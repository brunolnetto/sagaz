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

This module is the **contract only** (#755). A method has the signature
``(self, event: Event)``; a handler returns the payload of the event its handled event
declares. Running a script as a participant, and checking what it emits, is #757.

A script carries no routing between participants, no local policy (retries, timeouts,
state, listeners) and no business logic.
"""

from __future__ import annotations

import inspect
from abc import ABC
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import ClassVar, TypeVar

import sagaz.core._checks as _checks
from sagaz.choreography.protocol import Choreography, check_event_type
from sagaz.core.exceptions import SagaDefinitionError

F = TypeVar("F", bound=Callable[..., object])

_HANDLES_ATTR = "_sagaz_script_handles"
_COMPENSATES_ATTR = "_sagaz_script_compensates"
_ABSTRACT = "__isabstractmethod__"  # what abc.abstractmethod sets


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


class RoleScript(ABC):  # its abstract methods are the ones marked @handles and @compensates
    """The skeleton of a role: the part every service playing it has in common.

    Bind a subclass to its role with ``class X(RoleScript, role="inventory")``; a subclass
    of a bound script keeps its role. Mark methods with :func:`handles` and
    :func:`compensates`; the handled and compensated event types must be exactly the
    role's, which :class:`Choreographer` checks. A script declares no emitted types: they
    come from the role.
    """

    #: The name of the role this script plays, or ``None`` for an unbound base.
    role: ClassVar[str | None] = None
    #: Each handled event type mapped to the name of its method.
    handled: ClassVar[Mapping[str, str]] = MappingProxyType({})
    #: Each compensated event type mapped to the name of its method.
    compensated: ClassVar[Mapping[str, str]] = MappingProxyType({})

    def __init_subclass__(cls, *, role: str | None = None, **kwargs: object) -> None:
        super().__init_subclass__(**kwargs)
        if role is not None:
            _checks.text(f"{cls.__name__}: role", role, error=SagaDefinitionError)
            if cls.role is not None and cls.role != role:
                msg = f"{cls.__name__} plays {cls.role!r} already: it cannot bind role={role!r}"
                raise SagaDefinitionError(msg)
            cls.role = role
        cls.handled = _marked(cls, _HANDLES_ATTR, "handles")
        cls.compensated = _marked(cls, _COMPENSATES_ATTR, "compensates")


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
            bound[role] = script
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


def _matches(choreography: Choreography, role: str, script: type[RoleScript]) -> None:
    """Refuse *script* when its handled or compensated event types differ from *role*'s."""
    declared = choreography.roles[role]
    problems = [
        *_difference("@handles", set(script.handled), set(declared.handles)),
        *_difference("@compensates", set(script.compensated), set(declared.compensates)),
    ]
    if problems:
        msg = f"{script.__name__} does not match role {role!r}: " + "; ".join(problems)
        raise SagaDefinitionError(msg)


def _difference(decorator: str, scripted: set[str], declared: set[str]) -> list[str]:
    problems = []
    if missing := sorted(declared - scripted):
        problems.append(f"{decorator} missing for {missing}")
    if extra := sorted(scripted - declared):
        problems.append(f"{decorator} for {extra}, which the role does not declare")
    return problems
