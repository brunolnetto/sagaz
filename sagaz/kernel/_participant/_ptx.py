"""One transition of a participant being built: its state, its write and its commands.

A handler of the participant's ``step()`` works on a :class:`PTx`, as the orchestration
kernel's work on a ``Tx``. :meth:`PTx.result` returns the state and the commands, led by
exactly one ``WriteLog``. Its ``log_write`` is plain JSON; each key is present only when
the transition writes it, and each stands for an operation of 3.x's ``ParticipantState``
(``docs/architecture/kernel.md``):

- ``events``: the transition's ``KernelStep`` journal row (#1119), once a transaction is
  known;
- ``begin``: the first event published starts the transaction (``publish(begin=True)``);
- ``actions``: the envelopes whose actions are recorded (``record_action``), in order;
- ``publish``: the envelopes published, in order (``publish``: the log and its outbox);
- ``deliveries``: the event ids done for good (``finish_delivery``);
- ``deadline``, ``claim_deadline``, ``suspend_deadline``, ``resume_deadline``: the owner's
  deadline (``set_deadline`` and the rest);
- ``finish``: ``completed`` or ``compensated``, the tombstone (``finish``);
- ``stops`` and ``answers``: the stops recorded and answered (``record_stop``,
  ``answer_stop``).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any, cast

from sagaz.kernel._canonical import JSON, dumps, loads
from sagaz.kernel._codec import encode
from sagaz.kernel._commands import CancelTimer, Command, ScheduleTimer, WriteLog
from sagaz.kernel._ids import derive_id
from sagaz.kernel._participant._values import (
    Delivery,
    Envelope,
    HandlerPlan,
    Hop,
    ParticipantPlan,
    Participation,
)

#: The wildcard handler's event type.
ANY = "*"


class PTx:
    """A participant's transition under construction."""

    def __init__(self, plan: ParticipantPlan, state: Participation, now: datetime) -> None:
        self.plan, self.state, self.now = plan, replace(state, last_now=now), now
        self._handlers = {spec.event_type: spec for spec in plan.handlers}
        self._log: dict[str, Any] = {}
        self._commands: list[Command] = []

    # -- plan and state ------------------------------------------------------------------

    def handler(self, event_type: str) -> HandlerPlan | None:
        """The handler of *event_type*: its own, else the wildcard's."""
        return self._handlers.get(event_type) or self._handlers.get(ANY)

    def names(self) -> tuple[str, ...]:
        return (self.plan.participant, *self.plan.formerly)

    def set(self, **changes: Any) -> None:
        self.state = replace(self.state, **changes)

    def delivery(self, event_id: str) -> Delivery | None:
        return self.state.deliveries.get(event_id)

    def put(self, event_id: str, delivery: Delivery) -> Delivery:
        self.set(deliveries={**self.state.deliveries, event_id: delivery})
        return delivery

    def drop(self, event_id: str) -> None:
        self.set(deliveries={k: v for k, v in self.state.deliveries.items() if k != event_id})

    # -- commands ------------------------------------------------------------------------

    def emit(self, command: Command) -> None:
        self._commands.append(command)

    def schedule(self, key: str, due_at: datetime) -> None:
        self.set(timers={**self.state.timers, key: due_at})
        self.emit(ScheduleTimer(key, due_at))

    def cancel_timer(self, key: str) -> None:
        if key in self.state.timers:
            self.fired(key)
            self.emit(CancelTimer(key))

    def fired(self, key: str) -> None:
        self.set(timers={k: v for k, v in self.state.timers.items() if k != key})

    @property
    def commands(self) -> tuple[Command, ...]:
        return tuple(self._commands)

    # -- ids and envelopes ---------------------------------------------------------------

    def mint(self) -> str:
        """The next derived id: ``<participant>@<tenant>`` outside the default tenant."""
        state, name = self.state, self.plan.participant
        who = name if state.tenant_id == "default" else f"{name}@{state.tenant_id}"
        minted = derive_id(state.transaction_id, who, state.next_id)
        self.set(next_id=state.next_id + 1)
        return minted

    def envelope(
        self,
        event_type: str,
        data: Mapping[str, object],
        cause: Envelope | None,
        event_id: str | None = None,
    ) -> Envelope:
        """A new event of this participant, created now, continuing *cause* (``caused_by``)."""
        new = Envelope(
            event_id or self.mint(),
            event_type,
            self.state.transaction_id,
            self.now,
            cast("Mapping[str, JSON]", data),
            self.state.tenant_id,
            source=self.plan.participant,
        )
        if cause is None:
            return new
        hop = Hop(cause.event_id, self.plan.participant)
        return replace(
            new,
            tenant_id=cause.tenant_id,
            causation_id=cause.event_id,
            lineage=(*cause.lineage, hop),
            deadline=cause.deadline,
        )

    # -- the write -----------------------------------------------------------------------

    def _add(self, key: str, value: object) -> None:
        self._log.setdefault(key, []).append(value)

    def put_log(self, key: str, value: object) -> None:
        self._log[key] = value

    def publish(self, envelope: Envelope, *, begin: bool = False) -> None:
        if begin:
            self._log["begin"] = True
        self._add("publish", _json(envelope))

    def record_action(self, envelope: Envelope) -> bool:
        """Record *envelope*'s action; True if it came after the compensation (#676).

        An action of an ended transaction is not recorded, as 3.x's state drops it.
        """
        state = self.state
        if state.ended is not None:
            return state.ended == "compensated"
        if any(a.event_id == envelope.event_id for a in state.actions):
            return False
        self.set(actions=(*state.actions, envelope))
        self._add("actions", _json(envelope))
        return False

    def finish_delivery(self, event_id: str) -> None:
        if event_id not in self.state.handled:
            self.set(handled=self.state.handled | {event_id})
            self._add("deliveries", event_id)

    def finish(self, *, compensated: bool) -> tuple[Envelope, ...]:
        """End this participant's part (the tombstone); the actions, the first time only.

        A compensated part stays compensated. The deadline goes with it.
        """
        state = self.state
        ended = "compensated" if compensated or state.ended == "compensated" else "completed"
        done = state.actions
        self.set(ended=ended, actions=(), deadline=None, held=False)
        self.cancel_timer("deadline")
        self.cancel_timer("hold")
        self._log["finish"] = ended
        return done

    def add(self, key: str, value: object) -> None:
        self._add(key, value)

    # -- the journal ---------------------------------------------------------------------

    def event(self, event_type: str, payload: dict[str, Any]) -> None:
        body = {**payload, "saga_name": self.plan.participant, "metadata": {}}
        row = {
            "event_id": self.mint(),
            "event_type": event_type,
            "occurred_at": self.now.isoformat(),
            "payload": body,
        }
        self._add("events", row)

    def lead(self, event_type: str, payload: dict[str, Any]) -> None:
        """Put the row *event_type* first in the write: the journal row (#1119)."""
        self.event(event_type, payload)
        events = self._log["events"]
        events.insert(0, events.pop())

    @property
    def events(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._log.get("events", ()))

    def result(self) -> tuple[Participation, tuple[Command, ...]]:
        return self.state, (WriteLog(self._log), *self._commands)


def _json(envelope: Envelope) -> dict[str, object]:
    """*envelope* as the write carries it: its fields, datetimes in ISO 8601."""
    return cast("dict[str, object]", loads(dumps(encode(envelope))))
