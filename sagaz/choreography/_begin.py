"""What ``ChoreographedSaga.begin`` records before it publishes (#449, #562)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sagaz.choreography.events import Event
from sagaz.core.decorators._deadline import deadline_seconds
from sagaz.core.exceptions import SagaAlreadyExistsError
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


async def claim_correlation_id(state: ParticipantState, event: Event) -> None:
    """Record *event*'s correlation id as started; raise if it already was (#562)."""
    correlation_id = event.saga_id or ""
    with tenant_scope(event.tenant_id):
        first = await state.first_delivery(BEGIN_RECORD, correlation_id)
    if not first:
        raise SagaAlreadyExistsError(correlation_id)


async def set_deadline(
    state: ParticipantState,
    participant: str,
    event: Event,
    deadline: timedelta | float,
    watch: Callable[[], None] | None,
) -> None:
    """Make *participant* own *event*'s transaction deadline (#449)."""
    seconds = deadline.total_seconds() if isinstance(deadline, timedelta) else deadline
    due_at = datetime.now(UTC) + timedelta(seconds=seconds)
    with tenant_scope(event.tenant_id):  # set before the transaction can finish
        await state.set_deadline(participant, event.saga_id or "", due_at)
    if watch is not None:
        watch()
