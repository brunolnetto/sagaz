"""Hooks on a copy of the context (ADR-046 section 10, answer 7; #1120).

The kernel emits ``CallHook(hook, step)`` where the 3.x engine calls a step's hook: a
plan step lists the hooks it has. The shell calls the hook on a copy of the context, and
returns what it changed as ``HookReturned``, which this module folds into the context.
The shell runs the effect commands in their emission order and answers a ``CallHook``
before it runs the next command, so a step started after ``on_enter`` sees its changes.

A hook may return after the transition that ended the saga (``on_success`` of the last
step): its changes then write the end's status again, with the context, as the 3.x engine
writes the context after its last hook.
"""

from __future__ import annotations

from sagaz.kernel._canonical import JSON
from sagaz.kernel._commands import CallHook, Notify
from sagaz.kernel._events import HookReturned
from sagaz.kernel._tx import ENDED, Tx

#: Statuses that wrote the context: a later change writes it again.
_WROTE_CONTEXT = ENDED | {"forward_recovery"}


def call_hook(tx: Tx, hook: str, step: str) -> None:
    """``CallHook(hook, step)`` when *step* has *hook*."""
    if hook in tx.spec(step).hooks:
        tx.emit(CallHook(hook, step))


def notify_success(tx: Tx, step: str, result: JSON) -> None:
    """``on_success``, the listeners' ``on_step_success``, then ``on_exit``, as 3.x calls them."""
    call_hook(tx, "on_success", step)
    tx.emit(Notify("on_step_success", step, result))
    call_hook(tx, "on_exit", step)


def notify_failure(tx: Tx, step: str) -> None:
    """``on_failure``, the listeners' ``on_step_failure``, then ``on_exit``."""
    call_hook(tx, "on_failure", step)
    tx.emit(Notify("on_step_failure", step))
    call_hook(tx, "on_exit", step)


def on_hook_returned(tx: Tx, event: HookReturned) -> None:
    """Fold the changes of a hook, an action or a compensation into the context."""
    status = tx.state.status
    if status == "pending" or not event.context_update:
        return
    tx.set(context={**tx.state.context, **event.context_update})
    if status in _WROTE_CONTEXT:
        tx.change_status(status, context=True)
