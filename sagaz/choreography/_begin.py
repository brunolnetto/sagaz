"""What ``ChoreographedSaga.begin`` records before it publishes (#449, #562)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Protocol, cast
from uuid import uuid4

import sagaz.core._checks as _checks
from sagaz.choreography._lateness import (
    EVENT_TIME,
    DeadlinePolicy,
    PolicyScope,
    SharedDeadline,
    default_policy,
    supports_event_time,
)
from sagaz.choreography.events import Event
from sagaz.core.decorators._deadline import deadline_seconds
from sagaz.core.exceptions import SagaAlreadyExistsError, SagaDefinitionError
from sagaz.core.storage._reserved import RESERVED_SAGA_PREFIX
from sagaz.core.tenant import TenantContext, current_tenant_id, tenant_scope

if TYPE_CHECKING:
    from sagaz.choreography.state import ParticipantState

#: The participant name under which ``begin`` records a correlation id it started, in
#: the participant state's delivery records (#562). Reserved: no participant uses it.
BEGIN_RECORD = f"{RESERVED_SAGA_PREFIX}begin"


def first_event(
    source: str,
    event_type: str,
    data: dict[str, Any] | None,
    correlation_id: str | None,
    tenant: TenantContext | str | None,
    deadline: timedelta | float | None,
) -> Event:
    """The event *source* begins a transaction with, in *tenant* (default: the current one).

    Its *deadline* is checked here, before anything is claimed or published (#731).
    """
    deadline_seconds(deadline)
    return Event(
        event_type,
        dict(data or {}),
        saga_id=correlation_id or str(uuid4()),
        tenant_id=(tenant.tenant_id if isinstance(tenant, TenantContext) else tenant)
        or current_tenant_id(),
        source=source,
    )


async def claim_correlation_id(state: ParticipantState, event: Event, convergent: bool) -> None:
    """Record *event*'s correlation id as started; raise if it already was (#562).

    An entry point that starts part of a join only (*convergent*, #1034) claims the pair
    (correlation id, its event type): the other entry points of the join begin the same
    transaction. Any other claims the correlation id alone.
    """
    correlation_id = event.saga_id or ""
    claim = f"{correlation_id}\x1f{event.event_type}" if convergent else correlation_id
    with tenant_scope(event.tenant_id):
        first = await state.first_delivery(BEGIN_RECORD, claim)
    if not first:
        raise SagaAlreadyExistsError(correlation_id)


class Owner(Protocol):
    """What setting a deadline reads of a ``ChoreographedSaga`` (no import: no cycle)."""

    name: str
    formerly: tuple[str, ...]
    deadline_policy: DeadlinePolicy
    _state: ParticipantState
    _watch_deadlines: Callable[[], None] | None
    _deadline_scope: PolicyScope
    _stamp: str | None


async def set_deadline(
    saga: Owner, event: Event, deadline: timedelta | float, policy: DeadlinePolicy
) -> Event:
    """Make *saga* own *event*'s transaction deadline (#449), on *policy*'s axis (#749).

    Returns *event*, carrying an event-time deadline so every participant judges
    lateness with it (#817); a processing-time deadline does not travel.
    """
    seconds = deadline.total_seconds() if isinstance(deadline, timedelta) else deadline
    due_at, event_due_at = policy.due(event, seconds)
    correlation_id = event.saga_id or ""
    with tenant_scope(event.tenant_id):  # set before the transaction can finish
        if event_due_at is None:  # as before #749, for states that predate it
            await saga._state.set_deadline(saga.name, correlation_id, due_at)
        else:
            await saga._state.set_deadline(saga.name, correlation_id, due_at, event_due_at)
    if saga._watch_deadlines is not None:
        saga._watch_deadlines()
    if event_due_at is None:
        return event
    saga._deadline_scope.event_time_begun = True  # judge envelopes without it (#818)
    return replace(event, deadline=SharedDeadline(saga.name, event_due_at, due_at))


def policy_of(
    saga: Owner, deadline: timedelta | float | None, given: DeadlinePolicy | None
) -> DeadlinePolicy:
    """The policy *saga*'s ``begin(deadline=, deadline_policy=)`` measures *deadline* on.

    *given*, the transaction's own (#818), else :func:`default_policy`: the participant's
    declared one, its engine's, processing time. Checked against *saga*'s state.
    """
    if given is not None:
        _checks.instance("deadline_policy", given, DeadlinePolicy)
        if deadline is None:
            msg = "begin(deadline_policy=...) measures a deadline: give deadline= too"
            raise SagaDefinitionError(msg)
    return check_policy(saga._state, default_policy(saga) if given is None else given)


def check_policy(state: ParticipantState, policy: object) -> DeadlinePolicy:
    """*policy*, if it is a ``DeadlinePolicy`` that *state* can keep (#749)."""
    _checks.instance("deadline_policy", policy, DeadlinePolicy)
    checked = cast("DeadlinePolicy", policy)
    if checked.axis == EVENT_TIME and not supports_event_time(state):
        msg = f"{type(state).__name__} does not keep event-time deadlines (deadline_policy)"
        raise SagaDefinitionError(msg)
    return checked
