"""One transition being built: the new state, its saga-log rows and its commands (#1118).

A handler of ``step()`` works on a :class:`Tx`: it replaces parts of the state, adds the
rows the 3.x engine writes for what happened (lifecycle events, activities, the
transaction's insert or status change) and the effect commands. :meth:`Tx.result` then
returns the state and the commands, led by exactly one ``WriteLog`` (ADR-046 section 8).

``WriteLog.log_write`` is plain JSON with up to five keys (``docs/architecture/kernel.md``):

- ``transaction``: the transaction to insert (``flow``, ``status``, ``started_at``,
  ``context``);
- ``status``: the status change (``status``, ``expected_version``, ``ended_at``,
  ``context``), at most one per transition: the last status it moves to;
- ``events``: the lifecycle events (``event_id``, ``event_type``, ``occurred_at``,
  ``payload``), in order;
- ``activities``: the step activities (``name``, ``status``, ``attempt``, ``result``,
  ``error``, ``ended_at``, ``duration_ms``); ``ended_at`` is null for ``executing``;
- ``configuration``: the step chart's configuration, under ``SagaPlan.step_chart``, when
  the transition changes it (#1121).

A transition that writes no row returns ``WriteLog({})``. Instants are ISO 8601 strings in
UTC; the shell adds what it owns: the tenant, the event kind and the store's numbering.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from sagaz.kernel._canonical import JSON, thaw, to_micros
from sagaz.kernel._chart_config import chart_configuration
from sagaz.kernel._commands import CancelTimer, Command, ScheduleTimer, WriteLog
from sagaz.kernel._ids import derive_id
from sagaz.kernel._values import KernelState, PlanStep, SagaPlan, StepState

#: Statuses a saga does not leave: their status change carries ``ended_at``.
ENDED = frozenset({"completed", "rolled_back", "partially_committed", "failed"})


def millis(span: timedelta) -> float:
    """*span* in milliseconds, as the log's ``duration_ms`` (exact microseconds / 1000)."""
    return to_micros(span) / 1000


class Tx:
    """A transition under construction, for one ``step(plan, state, event, now)`` call."""

    def __init__(self, plan: SagaPlan, state: KernelState, now: datetime) -> None:
        self.plan, self.state, self.now = plan, replace(state, last_now=now), now
        self._before = state
        self._steps = {spec.id: spec for spec in plan.steps}
        self._log: dict[str, Any] = {}
        self._commands: list[Command] = []

    # -- state ---------------------------------------------------------------------------

    def spec(self, step: str) -> PlanStep:
        return self._steps[step]

    def known(self, step: str) -> bool:
        return step in self._steps

    def get(self, step: str) -> StepState | None:
        return self.state.steps.get(step)

    def set(self, **changes: Any) -> None:
        self.state = replace(self.state, **changes)

    def put(self, step: str, current: StepState) -> None:
        self.set(steps={**self.state.steps, step: current})

    def update(self, step: str, **changes: Any) -> StepState:
        current = replace(self.state.steps[step], **changes)
        self.put(step, current)
        return current

    def log_attempt(self, step: str) -> int:
        """The attempt the log records for *step*: 1 for the first of its current cycle."""
        current = self.get(step)
        return 1 if current is None else current.attempt - current.base + 1

    # -- commands ------------------------------------------------------------------------

    def emit(self, command: Command) -> None:
        self._commands.append(command)

    def schedule(self, key: str, due_at: datetime) -> None:
        self.set(timers={**self.state.timers, key: due_at})
        self.emit(ScheduleTimer(key, due_at))

    def cancel_timer(self, key: str) -> None:
        if key in self.state.timers:
            self.set(timers={k: v for k, v in self.state.timers.items() if k != key})
            self.emit(CancelTimer(key))

    def fired(self, key: str) -> None:
        """Forget the timer *key*: it fired, so there is nothing to cancel."""
        self.set(timers={k: v for k, v in self.state.timers.items() if k != key})

    # -- rows ----------------------------------------------------------------------------

    def _mint(self) -> str:
        state = self.state
        minted = derive_id(state.transaction_id, self.plan.participant, state.next_id)
        self.set(next_id=state.next_id + 1)
        return minted

    def event(self, event_type: str, payload: dict[str, Any], step: str | None = None) -> None:
        """Append the lifecycle event *event_type*; a step's event carries its attempt."""
        metadata = {} if step is None else {"attempt": self.log_attempt(step)}
        body = {**payload, "saga_name": self.plan.name, "metadata": metadata}
        row = {
            "event_id": self._mint(),
            "event_type": event_type,
            "occurred_at": self.now.isoformat(),
            "payload": body,
        }
        self._log.setdefault("events", []).append(row)

    def activity(self, step: str, status: str, **fields: Any) -> None:
        """Upsert *step*'s activity row as *status*, ended now."""
        row = {
            "name": step,
            "status": status,
            "attempt": self.log_attempt(step),
            "result": fields.get("result"),
            "error": fields.get("error"),
            "ended_at": None if status == "executing" else self.now.isoformat(),
            "duration_ms": fields.get("duration_ms"),
        }
        self._log.setdefault("activities", []).append(row)

    def lead(self, event_type: str, payload: dict[str, Any]) -> None:
        """Put the lifecycle event *event_type* first in the write: the journal row (#1119)."""
        self.event(event_type, payload)
        events = self._log["events"]
        events.insert(0, events.pop())

    @property
    def events(self) -> tuple[dict[str, Any], ...]:
        """The lifecycle events written so far, in order."""
        return tuple(self._log.get("events", ()))

    @property
    def commands(self) -> tuple[Command, ...]:
        """The effect commands emitted so far, in order."""
        return tuple(self._commands)

    def insert(self, context: JSON) -> None:
        self._log["transaction"] = {
            "flow": self.plan.name,
            "status": "executing",
            "started_at": self.now.isoformat(),
            "context": thaw(context),
        }
        self.set(version=1, status="executing")

    def change_status(self, status: str, *, context: bool = False) -> None:
        """Move the transaction to *status*; an end sets ``ended_at``, *context* writes it."""
        previous = self._log.get("status")
        expected = self.state.version if previous is None else previous["expected_version"]
        self._log["status"] = {
            "status": status,
            "expected_version": expected,
            "ended_at": self.now.isoformat() if status in ENDED else None,
            "context": thaw(self.state.context) if context else None,
        }
        self.set(status=status, version=expected + 1)

    def result(self) -> tuple[KernelState, tuple[Command, ...]]:
        if self.plan.step_chart:
            configuration = chart_configuration(self.plan, self.state)
            if configuration != chart_configuration(self.plan, self._before):
                self._log["configuration"] = list(configuration)
        return self.state, (WriteLog(self._log), *self._commands)
