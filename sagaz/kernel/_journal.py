"""The kernel's journal: each transition's input on the saga log (ADR-046 section 10, #1119).

Answers 3 and 4 of section 10: the kernel's state is a fold of the log, and timers are
log events. Once the transaction exists, every transition leads its ``WriteLog``'s events
with one ``KernelStep`` lifecycle event, whose ``occurred_at`` is the transition's
``now`` and whose payload holds what no other row carries:

- ``input``: the event the transition consumed, as :func:`encode` writes it. A
  ``TimerFired`` the kernel consumed is recorded here, and so is an input it ignored,
  such as a stale completion (answer 1: recorded, not carried on). A ``Start``'s
  ``context`` and a ``StepSucceeded``'s ``result`` are left out when the same write's
  ``SagaStarted`` or ``StepExecuted`` carries the same value;
- ``next_id``: the id counter of section 5 after the transition;
- ``timers``: the ``ScheduleTimer`` and ``CancelTimer`` commands of the transition, in
  emission order, as ``[key, due_at]`` and ``[key, null]``. The grace window of
  ``fail_fast_grace`` is its ``grace:<level>`` timer, the deadline its ``deadline``
  timer.

The saga log stores it as any lifecycle event: a reader that does not know the type skips
it (``SagaEvent.from_dict`` gives an ``UnrecognizedEvent``). :func:`read_log` reads the
rows back; ``sagaz.kernel._rebuild`` folds them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast

from sagaz.kernel._canonical import dumps, loads, thaw, utc
from sagaz.kernel._codec import decode, encode
from sagaz.kernel._commands import CancelTimer, Command, ScheduleTimer
from sagaz.kernel._events import KernelEvent, TimerFired

#: The event type of the journal row.
RECORD = "KernelStep"

#: The input fields another row of the same write carries: the input type, its field,
#: the row's event type, the row's payload key, and the pair ``(payload key, input field)``
#: that must match, if any.
_ELIDED: tuple[tuple[str, str, str, str, tuple[str, str] | None], ...] = (
    ("Start", "context", "SagaStarted", "initial_context", None),
    ("StepSucceeded", "result", "StepExecuted", "step_result", ("step_name", "step")),
)


class LogMismatchError(ValueError):
    """The log does not rebuild into a state: rows are missing, or the plan changed."""


@dataclass(frozen=True)
class Logged:
    """One recorded transition: its ``now``, its input, the id counter and timer changes."""

    now: datetime
    event: KernelEvent
    next_id: int
    timers: tuple[tuple[str, datetime | None], ...]


def timer_changes(commands: Iterable[Command]) -> list[list[Any]]:
    """The timer commands of a transition as the journal writes them, in emission order."""
    changes: list[list[Any]] = []
    for command in commands:
        if isinstance(command, ScheduleTimer):
            changes.append([command.key, utc(command.due_at).isoformat()])
        elif isinstance(command, CancelTimer):
            changes.append([command.key, None])
    return changes


class _Counted(Protocol):
    @property
    def transaction_id(self) -> str: ...

    @property
    def next_id(self) -> int: ...


class Journaled(Protocol):
    """What the journal reads of a transition being built: a ``Tx``, or a participant's."""

    @property
    def state(self) -> _Counted: ...

    @property
    def events(self) -> tuple[dict[str, Any], ...]: ...

    @property
    def commands(self) -> tuple[Command, ...]: ...

    def lead(self, event_type: str, payload: dict[str, Any]) -> None: ...


def record_input(tx: Journaled, event: KernelEvent) -> None:
    """Lead *tx*'s write with the journal row of *event*; nothing before ``Start``."""
    if not tx.state.transaction_id:
        return
    data = cast("dict[str, Any]", loads(dumps(encode(event))))  # datetimes as ISO strings
    for kind, name, row_type, key, match in _ELIDED:
        found = _carrier(tx.events, data, row_type, match) if data["type"] == kind else None
        if found is not None and dumps(thaw(found.get(key))) == dumps(data[name]):
            del data[name]
    payload: dict[str, Any] = {"input": data, "next_id": tx.state.next_id + 1}
    changes = timer_changes(tx.commands)
    if changes:
        payload["timers"] = changes
    tx.lead(RECORD, payload)


def _carrier(
    rows: Iterable[Mapping[str, Any]],
    data: Mapping[str, Any],
    row_type: str,
    match: tuple[str, str] | None,
) -> Mapping[str, Any] | None:
    """The payload of the first *row_type* row of *rows* that carries *data*'s field."""
    for row in rows:
        payload = row.get("payload") or {}
        if row.get("event_type") != row_type:
            continue
        if match is None or payload.get(match[0]) == data.get(match[1]):
            return payload
    return None


def _instant(value: object) -> datetime:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        msg = f"a journal row's time is a datetime or an ISO string, got {value!r}"
        raise LogMismatchError(msg)
    return utc(value)


_Group = tuple[Mapping[str, Any], list[Mapping[str, Any]]]


def _groups(events: Iterable[Mapping[str, Any]]) -> list[_Group]:
    """Each journal row with the rows written after it, up to the next one."""
    groups: list[_Group] = []
    for row in events:
        if row.get("event_type") == RECORD:
            groups.append((row, []))
        elif groups:
            groups[-1][1].append(row)
    return groups


def _logged(record: Mapping[str, Any], rest: list[Mapping[str, Any]]) -> Logged:
    payload = record.get("payload") or {}
    data = dict(payload.get("input") or {})
    for kind, name, row_type, key, match in _ELIDED:
        if data.get("type") == kind and name not in data:
            found = _carrier(rest, data, row_type, match)
            if found is None:
                msg = f"the {kind} of the journal row {record.get('event_id')} has no {row_type}"
                raise LogMismatchError(msg)
            data[name] = found.get(key)
    timers = tuple(
        (str(key), None if due is None else _instant(due)) for key, due in payload.get("timers", ())
    )
    return Logged(
        _instant(record.get("occurred_at")),
        decode(KernelEvent, data),
        int(payload.get("next_id", -1)),
        timers,
    )


def read_log(events: Iterable[Mapping[str, Any]]) -> tuple[Logged, ...]:
    """The transitions journaled in *events*, the transaction's lifecycle rows in order.

    Each row is a mapping with ``event_type``, ``occurred_at`` (a datetime or an ISO
    string), ``payload`` and optionally ``event_id``. Rows before the first journal row,
    or in a log without one (written by the 3.x engine, or by a kernel before #1119), are
    not the kernel's: the result is then empty.
    """
    return tuple(_logged(record, rest) for record, rest in _groups(events))


def pending_timers(events: Iterable[Mapping[str, Any]]) -> dict[str, datetime]:
    """The timers pending after *events*, from the journal alone (no plan, no replay)."""
    timers: dict[str, datetime] = {}
    for logged in read_log(events):
        if isinstance(logged.event, TimerFired):
            timers.pop(logged.event.key, None)
        for key, due in logged.timers:
            if due is None:
                timers.pop(key, None)
            else:
                timers[key] = due
    return timers
