"""In-memory participant state: the default, lost on restart."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import sagaz.core._checks as _checks
from sagaz.choreography.events import Event
from sagaz.choreography.state._base import (
    COMPENSATED,
    COMPLETED,
    Deadline,
    ParticipantState,
    resumed,
)
from sagaz.choreography.state._stop import Stop, check_answer
from sagaz.core.storage._tenancy import write_tenant


def _bounded_set(ids: OrderedDict, key: object, value: object, limit: int) -> None:
    ids[key] = value
    ids.move_to_end(key)
    while len(ids) > limit:
        ids.popitem(last=False)


def _held(found: Deadline, now: datetime) -> bool:
    """Not claimable at *now*: claimed, or suspended for forward recovery (#665)."""
    claimed = found.claimed_until is not None and found.claimed_until > now
    return claimed or found.suspended_at is not None


class InMemoryParticipantState(ParticipantState):
    """Keeps the last ``max_transactions`` transactions and ``max_deliveries`` deliveries.

    And the last ``max_transactions`` stops (#665): in memory, a stop does not survive a
    restart, which the engine warns about.
    """

    def __init__(self, max_transactions: int = 10_000, max_deliveries: int = 100_000) -> None:
        # Below 1 nothing is remembered: no compensation, no deduplication (#731).
        _checks.number("max_transactions", max_transactions, integer=True)
        _checks.number("max_deliveries", max_deliveries, integer=True)
        self.max_transactions = max_transactions
        self.max_deliveries = max_deliveries
        self._actions: OrderedDict[tuple[str, str, str], list[Event]] = OrderedDict()
        self._ended: OrderedDict[tuple[str, str, str], str] = OrderedDict()
        self._seen: OrderedDict[tuple[str, str, str], None] = OrderedDict()  # done for good
        # key -> reserved until (a delivery being handled, #561)
        self._leases: OrderedDict[tuple[str, str, str], datetime] = OrderedDict()
        self._deadlines: dict[tuple[str, str, str], Deadline] = {}
        # Actions returned by finish() or claimed for a late undo: never undone again (#676).
        self._settled: OrderedDict[tuple[str, str, str], None] = OrderedDict()
        self._stops: OrderedDict[tuple[str, str, str], Stop] = OrderedDict()  # by stop_id

    @staticmethod
    def _key(participant: str, value: str) -> tuple[str, str, str]:
        return write_tenant(), participant, value

    async def record_action(self, participant: str, event: Event) -> bool:
        key = self._key(participant, event.saga_id or "")
        if not event.saga_id:
            return False
        if key in self._ended:  # no await since the check: one atomic step (#676)
            return self._ended[key] == COMPENSATED and self._settle(participant, event)
        done = self._actions.get(key, [])
        if any(e.event_id == event.event_id for e in done):
            return False
        _bounded_set(self._actions, key, [*done, event], self.max_transactions)
        return False

    def _settle(self, participant: str, event: Event) -> bool:
        """Settle *event*'s action: True if it was not settled yet."""
        key = self._key(participant, event.event_id)
        if key in self._settled:
            return False
        _bounded_set(self._settled, key, None, self.max_deliveries)
        return True

    async def finish(
        self, participant: str, correlation_id: str, *, compensated: bool
    ) -> list[Event]:
        key = self._key(participant, correlation_id)
        done = self._actions.pop(key, [])
        self._deadlines.pop(key, None)
        for event in done:
            self._settle(participant, event)
        state = COMPENSATED if compensated or self._ended.get(key) == COMPENSATED else COMPLETED
        _bounded_set(self._ended, key, state, self.max_transactions)
        return done

    async def actions(self, participant: str, correlation_id: str) -> list[Event]:
        return list(self._actions.get(self._key(participant, correlation_id), []))

    async def was_compensated(self, participant: str, correlation_id: str) -> bool:
        return self._ended.get(self._key(participant, correlation_id)) == COMPENSATED

    async def ended(self, participant: str, correlation_id: str) -> str | None:
        return self._ended.get(self._key(participant, correlation_id))

    async def first_delivery(self, participant: str, event_id: str) -> bool:
        key = self._key(participant, event_id)
        if key in self._seen or key in self._leases:
            return False
        _bounded_set(self._seen, key, None, self.max_deliveries)
        return True

    async def claim_delivery(self, participant: str, event_id: str, lease: timedelta) -> bool:
        key = self._key(participant, event_id)
        now = datetime.now(UTC)
        if key in self._seen or self._leases.get(key, now) > now:
            return False
        _bounded_set(self._leases, key, now + lease, self.max_deliveries)
        return True

    async def finish_delivery(self, participant: str, event_id: str) -> None:
        key = self._key(participant, event_id)
        self._leases.pop(key, None)
        _bounded_set(self._seen, key, None, self.max_deliveries)

    async def set_deadline(
        self,
        participant: str,
        correlation_id: str,
        due_at: datetime,
        event_due_at: datetime | None = None,
    ) -> None:
        key = self._key(participant, correlation_id)
        if key not in self._ended:
            self._deadlines[key] = Deadline(*key, due_at, event_due_at)

    async def deadline(self, participant: str, correlation_id: str) -> Deadline | None:
        return self._deadlines.get(self._key(participant, correlation_id))

    async def claim_deadline(
        self, participant: str, correlation_id: str, now: datetime, lease: timedelta
    ) -> bool:
        key = self._key(participant, correlation_id)
        found = self._deadlines.get(key)
        if found is None or _held(found, now):
            return False
        self._deadlines[key] = replace(found, claimed_until=now + lease)
        return True

    async def claim_due_deadlines(
        self, participants: Collection[str], now: datetime, lease: timedelta, limit: int = 100
    ) -> list[Deadline]:
        claimed: list[Deadline] = []
        for key, found in sorted(self._deadlines.items(), key=lambda item: item[1].due_at):
            if len(claimed) == limit:
                break
            if found.participant not in participants or found.due_at > now:
                continue
            if _held(found, now):
                continue
            self._deadlines[key] = replace(found, claimed_until=now + lease)
            claimed.append(found)
        return claimed

    async def suspend_deadline(self, participant: str, correlation_id: str, at: datetime) -> bool:
        key = self._key(participant, correlation_id)
        found = self._deadlines.get(key)
        if found is None or found.suspended_at is not None:
            return False
        self._deadlines[key] = replace(found, suspended_at=at)
        return True

    async def resume_deadline(
        self, participant: str, correlation_id: str, at: datetime
    ) -> Deadline | None:
        key = self._key(participant, correlation_id)
        found = self._deadlines.get(key)
        if found is None or found.suspended_at is None:
            return None
        self._deadlines[key] = later = resumed(found, at)
        return later

    async def record_stop(self, stop: Stop) -> Stop:
        tenant = write_tenant()
        key = self._key(stop.participant, stop.stop_id)
        if key in self._stops:  # no await until it is stored: one atomic step
            return self._stops[key]
        for kept in self._stops.values():
            same = (kept.tenant_id, kept.participant) == (tenant, stop.participant)
            if same and kept.open and kept.failed_event_id == stop.failed_event_id:
                return kept
        stored = replace(stop, tenant_id=tenant, answered_by=None, answer=None, answered_at=None)
        _bounded_set(self._stops, key, stored, self.max_transactions)
        return stored

    async def stops(self, participant: str, correlation_id: str) -> list[Stop]:
        tenant = write_tenant()
        found = [
            s
            for s in self._stops.values()
            if (s.tenant_id, s.participant, s.correlation_id)
            == (tenant, participant, correlation_id)
        ]
        return sorted(found, key=lambda s: s.stopped_at)

    async def answer_stop(
        self, participant: str, correlation_id: str, stop_id: str, request_id: str, kind: str
    ) -> bool:
        check_answer(kind)
        key = self._key(participant, stop_id)
        found = self._stops.get(key)
        if found is None or found.correlation_id != correlation_id:
            return False
        if found.open:  # no await since the read: the compare-and-set is atomic
            answered = datetime.now(UTC)
            self._stops[key] = replace(
                found, answered_by=request_id, answer=kind, answered_at=answered
            )
            return True
        return found.answered_by == request_id
