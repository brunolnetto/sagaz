"""Steps, compensations and hooks run on a copy of the context (ADR-046 section 10, 7; #1120).

A function gets a copy of the run's context. What it changes in the copy, in place, comes
back as a diff that the engine merges into the context when the function returns or
raises: the 3.x engine at once, the kernel shell through ``HookReturned``. So both engines
record the same changes, and parallel steps no longer see each other's changes while they
run. A change is a key added or given another value; a deleted key is not carried.

The copy copies plain containers (``dict``, ``list``, ``set``, ``tuple``) all the way
down and shares every other object. A change inside a shared object (an attribute of a
dataclass in the context) goes to the object itself, as before, and is not in the diff.

A hook returns its changes as a dict (``return {"key": value}``), merged after what it
changed in place. Changing the context in place in a hook still works, with a
``DeprecationWarning``: it stops working in 4.0.
"""

from __future__ import annotations

import inspect
import warnings
from collections.abc import Callable, Mapping
from typing import Any

from sagaz.core.logger import get_logger

logger = get_logger("sagaz.core.decorators")

#: Where each deprecation warning was shown, so it shows once per hook.
_REGISTRY: dict[Any, Any] = {}


def _copied(value: object) -> object:
    if isinstance(value, dict) and type(value) is dict:
        return {key: _copied(item) for key, item in value.items()}
    if isinstance(value, list | tuple | set) and type(value) in (list, tuple, set):
        return type(value)(_copied(item) for item in value)
    return value


def _changed(old: object, new: object) -> bool:
    if old is new:
        return False
    try:
        return bool(old != new)
    except Exception:  # an object whose comparison does not give a truth value
        return True


class ContextCopy:
    """A copy of *context* to run one function on, and what the function changed in it."""

    def __init__(self, context: Mapping[str, Any]) -> None:
        self._baseline = dict(context)
        self.value: dict[str, Any] = {key: _copied(v) for key, v in self._baseline.items()}

    def changes(self) -> dict[str, Any]:
        """The keys the function added, or gave another value."""
        old = self._baseline
        return {
            key: value
            for key, value in self.value.items()
            if key not in old or _changed(old[key], value)
        }

    async def call(self, fn: Callable[..., object], *args: object) -> object:
        """Call *fn* on the copy; a plain (sync) function works too (#536)."""
        result = fn(self.value, *args)
        if inspect.isawaitable(result):
            result = await result
        return result


Merge = Callable[[dict[str, Any]], None]


async def call_on_copy(
    fn: Callable[..., object], context: Mapping[str, Any], merge: Merge
) -> object:
    """Call a step or a compensation on a copy; *merge* its changes when it returns or raises.

    A cancelled call merges nothing: it did not finish.
    """
    work = ContextCopy(context)
    try:
        result = await work.call(fn)
    except Exception:
        merge(work.changes())
        raise
    merge(work.changes())
    return result


async def run_hook(
    hook: Callable[..., object], context: Mapping[str, Any], step: str, *args: object
) -> dict[str, Any]:
    """Call *hook* for *step* on a copy; the context update it made or returned.

    A hook's error is logged and does not fail the saga; what it changed still counts.
    """
    work = ContextCopy(context)
    returned = None
    try:
        returned = await work.call(hook, step, *args)
    except Exception as error:
        logger.warning(f"Hook error (non-fatal): {error}")
    update = work.changes()
    if update:
        _deprecated(hook, step, update)
    if isinstance(returned, Mapping):
        update.update(returned)
    return update


def _deprecated(hook: Callable[..., object], step: str, update: Mapping[str, Any]) -> None:
    name = getattr(hook, "__qualname__", None) or repr(hook)
    message = (
        f"hook {name} of step {step!r} changed the context in place ({', '.join(sorted(update))}): "
        'return the changes instead (return {"key": value}); in-place changes stop working '
        "in 4.0"
    )
    code = getattr(hook, "__code__", None)
    if code is None:
        warnings.warn(message, DeprecationWarning, stacklevel=3)
        return
    module = getattr(hook, "__module__", None) or "sagaz"
    warnings.warn_explicit(
        message, DeprecationWarning, code.co_filename, code.co_firstlineno, module, _REGISTRY
    )
