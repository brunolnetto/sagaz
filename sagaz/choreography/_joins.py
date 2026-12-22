"""A participant that waits for several events of one transaction: a join (#629, #742).

docs/library/choreography.md, "Joins". ``@on_all({"order.created", "payment.received"},
within=...)`` (or ``participant.on_all(...)``) runs its handler once, when every event of
the set arrived for a transaction, in any order, with all of them:

- **Contributions** are kept in the participant state, under a reserved record per
  participant and join (:func:`record_name`), as actions are: durable on every backend,
  and an event recorded twice counts once. Each contribution is recorded before the
  record is read, so of two that arrive at once on two replicas, at least the later
  sees both.
- **Once:** the handler runs after a claim on the join with a lease, the claim a
  delivery takes (#561): a duplicate or a second replica sees it held; if the process
  dies, the redelivery of the completing event claims it again once the lease ends.
- **The window:** with ``within``, the first contribution sets a deadline on the join's
  record, on the participant's deadline policy (#628, #749). If the join is not complete
  by then, the engine publishes ``choreography.compensate``, as for a transaction
  deadline (#449), with ``reason`` ``join incomplete``.
- **Tenants:** contributions are kept in their event's tenant, so events of two tenants
  never join, whatever their correlation id.
- **After the end:** a contribution to a transaction the participant already completed
  or compensated is not recorded, as an action would not be (#446).
- **Compensation:** the handler's action is remembered as an event of type
  :func:`join_key` (``"order.created & payment.received"``), whose ``data`` maps each
  event type to its event's data; ``@compensate(join_key(...))`` undoes it.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING

import sagaz.core._checks as _checks
from sagaz.core.exceptions import SagaDefinitionError
from sagaz.core.storage._reserved import RESERVED_SAGA_PREFIX
from sagaz.core.tenant import tenant_scope

if TYPE_CHECKING:
    from sagaz.choreography.events import Event
    from sagaz.choreography.saga import ChoreographedSaga
    from sagaz.choreography.state import ParticipantState

JOIN_ATTR = "_choreography_join"
#: ``reason`` of the compensation published when a join's window ends incomplete.
JOIN_INCOMPLETE = "join incomplete"
#: The lease on firing a join whose handler has no timeout.
_UNBOUNDED = timedelta(hours=1)

JoinHandler = Callable[[Mapping[str, "Event"]], Awaitable[object]]


def join_key(event_types: Iterable[str]) -> str:
    """The name of the join of *event_types*: they, sorted, joined by ``" & "``."""
    return " & ".join(sorted(event_types))


def record_name(participant: str, key: str) -> str:
    """The reserved name a join's contributions are kept under, in the participant state."""
    return f"{RESERVED_SAGA_PREFIX}join:{participant}:{key}"


def check(event_types: object, within: object) -> frozenset[str]:
    """The join's event types, checked: two or more, each a non-empty string."""
    error = SagaDefinitionError
    if isinstance(event_types, str):
        msg = "on_all() takes a set of event types, not one string"
        raise error(msg)
    types = frozenset(_checks.texts("on_all event_types", event_types, error=error))
    if len(types) < 2:
        msg = f"on_all() joins two or more event types, not {sorted(types)}"
        raise error(msg)
    seconds = within.total_seconds() if isinstance(within, timedelta) else within
    _checks.number(f"on_all({join_key(types)!r}) within", seconds, optional=True, error=error)
    return types


@dataclass(frozen=True)
class Join:
    """One join: its event types, its handler and its window (seconds)."""

    types: frozenset[str]
    handler: JoinHandler
    within: float | None = None

    @property
    def key(self) -> str:
        return join_key(self.types)


@dataclass
class Joins:
    """A participant's joins, by the event types that feed them."""

    by_type: dict[str, Join] = field(default_factory=dict)

    def add(self, join: Join) -> None:
        """Add *join*; an event type feeds one join at most."""
        for kind in sorted(join.types):
            if kind in self.by_type:
                msg = f"{kind!r} already feeds the join {self.by_type[kind].key!r}"
                raise SagaDefinitionError(msg)
        for kind in join.types:
            self.by_type[kind] = join

    def all(self) -> list[Join]:
        return list({join.key: join for join in self.by_type.values()}.values())

    def records(self, participant: str) -> dict[str, Join]:
        """Each join's record name, for *participant*."""
        return {record_name(participant, join.key): join for join in self.all()}


def joined(join: Join, completing: Event, events: Mapping[str, Event]) -> Event:
    """The action a join's handler took: what its compensation receives."""
    from sagaz.choreography.events import Event

    digest = hashlib.sha256(f"{completing.saga_id}\0{join.key}".encode()).hexdigest()
    return Event(
        join.key,
        {kind: dict(events[kind].data) for kind in sorted(events)},
        event_id=str(uuid.UUID(digest[:32])),
        saga_id=completing.saga_id,
        tenant_id=completing.tenant_id,
        causation_id=completing.event_id,
        source=completing.source,
    )


async def contribute(
    saga: ChoreographedSaga, event: Event, retries: tuple[int, float | None, float]
) -> bool:
    """Record *event* for its join; run the join's handler if it is complete now.

    *retries* are the handler's ``(max_retries, timeout_seconds, retry_backoff_base)``;
    the claim on firing lasts as long as all its attempts may. Returns True if the
    handler ran here.
    """
    from sagaz.choreography._waits import run

    max_retries, timeout_seconds, _base = retries
    lease = None
    if timeout_seconds is not None:
        lease = timedelta(seconds=(max_retries + 1) * timeout_seconds + 60)
    join, correlation_id = saga._joins.by_type[event.event_type], event.saga_id
    if not correlation_id:
        return False
    state, name = saga._state, record_name(saga.name, join.key)
    with tenant_scope(event.tenant_id):
        if await state.ended(name, correlation_id) is not None:
            return False  # the join already fired, or the transaction compensated
        await state.record_action(name, event)
        got = {e.event_type: e for e in await state.actions(name, correlation_id)}
        if len(got) == 1 and join.within is not None:
            await _open_window(saga, name, event, join.within)
        if not join.types <= got.keys():
            return False
        if not await state.claim_delivery(name, correlation_id, lease or _UNBOUNDED):
            return False  # another delivery fires it

    async def fire(_completing: Event) -> object:
        return await join.handler({kind: got[kind] for kind in join.types})

    await run(saga, fire, event, *retries)
    with tenant_scope(event.tenant_id):
        await state.finish(name, correlation_id, compensated=False)  # and its window
        await state.finish_delivery(name, correlation_id)
    await saga._remember(joined(join, event, got))
    return True


async def _open_window(saga: ChoreographedSaga, name: str, event: Event, within: float) -> None:
    """Expect the join complete *within* seconds of its first contribution."""
    from sagaz.choreography._lateness import default_policy

    due_at, event_due_at = default_policy(saga).due(event, within)
    if event_due_at is None:
        await saga._state.set_deadline(name, event.saga_id or "", due_at)
    else:
        await saga._state.set_deadline(name, event.saga_id or "", due_at, event_due_at)
    if saga._watch_deadlines is not None:
        saga._watch_deadlines()


def require(state: ParticipantState, saga: ChoreographedSaga) -> None:
    """Refuse *saga*'s joins on a state that keeps no actions to read back (#743)."""
    from sagaz.choreography.state._base import ParticipantState as Base

    if saga._joins.by_type and type(state).actions is Base.actions:
        msg = (
            f"{saga.name} has joins, but {type(state).__name__} does not read actions "
            "back (actions): give the engine a state that does"
        )
        raise SagaDefinitionError(msg)


def discover(method: JoinHandler) -> Join | None:
    """The join ``@on_all`` declared on *method*, if any."""
    declared = getattr(method, JOIN_ATTR, None)
    if declared is None:
        return None
    types, within = declared
    return Join(types, method, within)
