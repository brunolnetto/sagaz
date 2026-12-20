"""The operator API: ask a stopped participant to resume, or to resolve (#908, ADR-045 §3).

``engine.resume()`` and ``engine.resolve()``, and the CLI's ``sagaz choreography resume``
and ``resolve``, publish a request. The stopped participant, wherever it runs, decides
(:mod:`sagaz.choreography._answering`); with ``wait=``, the caller waits for its answer on
the bus.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from contextlib import AbstractContextManager
from typing import TYPE_CHECKING, Any

import sagaz.core._checks as _checks
from sagaz.choreography._observe import with_trace_context
from sagaz.choreography.events import (
    RECOVERY_REFUSED,
    RESOLVE,
    RESOLVED,
    RESUME,
    RESUMED,
    AbstractEventBus,
    Event,
)
from sagaz.core.events import RESOLUTIONS
from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.saga_log._model import NotAwaitingRecoveryError
from sagaz.core.tenant import tenant_argument, tenant_scope

if TYPE_CHECKING:
    from sagaz.choreography.state import ParticipantState
    from sagaz.core.tenant import TenantContext

#: Who logs a request on the unified saga log: no participant has this name.
OPERATOR = "operator"
_ANSWERS = (RESUMED, RESOLVED, RECOVERY_REFUSED)

Publish = Callable[[Event], Awaitable[None]]


def resume_request(
    correlation_id: str,
    stop_id: str,
    *,
    participant: str | None = None,
    data_update: Mapping[str, Any] | None = None,
    skip: bool = False,
    emit: Iterable[tuple[str, Mapping[str, Any]]] = (),
    resumed_by: str,
    note: str = "",
) -> Event:
    """The ``choreography.resume`` that answers *stop_id* (``ValueError`` if it cannot be)."""
    _checks.text("correlation_id", correlation_id)
    _checks.text("stop_id", stop_id)
    events = [
        {"event_type": _checks.text("each event type of emit", kind), "data": dict(data)}
        for kind, data in emit
    ]
    if skip and data_update:
        msg = "data_update is for a handler that runs again: a skipped one reads nothing"
        raise ValueError(msg)
    if events and not skip:
        msg = "emit goes with skip=True: a handler that runs again emits its own events"
        raise ValueError(msg)
    data = {
        "stop_id": stop_id,
        "resumed_by": _checks.text("resumed_by", resumed_by),
        "note": note,
        "data_update": dict(data_update or {}),
        "skip": skip,
        "emit": events,
    }
    if participant is not None:
        data["participant"] = _checks.text("participant", participant)
    # Caused by the stop notice, whose event id is the stop's.
    return Event(
        RESUME,
        data,
        saga_id=correlation_id,
        tenant_id=write_tenant(),
        causation_id=stop_id,
        lineage=((stop_id, None),),
    )


def resolve_request(
    correlation_id: str,
    *,
    resolution: str,
    resolved_by: str,
    note: str = "",
    replayed_as: str | None = None,
) -> Event:
    """The ``choreography.resolve`` that ends *correlation_id* in *resolution*."""
    _checks.text("correlation_id", correlation_id)
    _checks.one_of("resolution", resolution, RESOLUTIONS)
    data = {
        "resolution": resolution,
        "resolved_by": _checks.text("resolved_by", resolved_by),
        "note": note,
    }
    if replayed_as is not None:
        data["replayed_as"] = _checks.text("replayed_as", replayed_as)
    return Event(RESOLVE, data, saga_id=correlation_id, tenant_id=write_tenant())


async def ask(bus: AbstractEventBus, request: Event, publish: Publish, wait: float | None) -> Event:
    """Publish *request*; with *wait* seconds, return the fact that answers it.

    Raises:
        NotAwaitingRecoveryError: the request was refused. Every participant with a stop
            answers a resolution, so a refusal of one is reported once *wait* passed
            without a fact of another.
        TimeoutError: no answer came in *wait* seconds; the request may still be carried out.
    """
    _checks.number("wait", wait, optional=True)
    if wait is None:
        await publish(request)
        return request
    answers: asyncio.Queue[Event] = asyncio.Queue()

    async def hear(event: Event) -> None:
        if event.data.get("request_id") == request.event_id:
            answers.put_nowait(event)

    for event_type in _ANSWERS:
        bus.subscribe(event_type, hear)
    refusals: list[Event] = []
    try:
        async with asyncio.timeout(wait):
            await publish(request)
            while True:
                answer = await answers.get()
                if answer.event_type != RECOVERY_REFUSED:
                    return answer
                refusals.append(answer)
                if request.event_type == RESUME:
                    break
    except TimeoutError:
        if not refusals:
            msg = (
                f"no participant answered the {request.event_type} of {request.saga_id} in "
                f"{wait:g} s: it has no such stop, it is down, or it has not answered yet"
            )
            raise TimeoutError(msg) from None
    finally:
        for event_type in _ANSWERS:
            bus.unsubscribe(event_type, hear)
    raise NotAwaitingRecoveryError(_refused(request, refusals))


def _refused(request: Event, refusals: list[Event]) -> str:
    said = "; ".join(
        f"{e.data.get('participant')} refused ({e.data.get('reason')}) on stop "
        f"{e.data.get('stop_id')}"
        for e in refusals
    )
    return f"transaction {request.saga_id}: {said}"


class Operator:
    """``resume()`` and ``resolve()``, of a ``ChoreographyEngine``."""

    _bus: AbstractEventBus
    _state: ParticipantState | None

    async def resume(
        self,
        correlation_id: str,
        stop_id: str,
        *,
        data_update: Mapping[str, Any] | None = None,
        skip: bool = False,
        emit: Iterable[tuple[str, Mapping[str, Any]]] = (),
        resumed_by: str,
        note: str = "",
        wait: float | None = None,
        tenant: TenantContext | str | None = None,
    ) -> Event:
        """Ask to run the handler stopped on *stop_id* again, or to skip it (#908).

        The participant that stopped, in this process or another, runs it on the event it
        failed, with *data_update* merged over the event's data. With *skip* it does not
        run: the *emit* events, ``(event_type, data)`` pairs, go out in its place.
        *resumed_by* and *note* are kept with the answer.

        Returns the request, published. With *wait* seconds, returns the participant's
        ``choreography.resumed`` instead: the stop is answered, and the handler runs after
        it. An answer reaches one member of a consumer group, so wait in a process whose
        bus is not shared with other replicas, or watch the tracker.

        Raises:
            NotAwaitingRecoveryError: with *wait*, the request was refused: the stop was
                answered already, is unknown, or its transaction was compensated.
            TimeoutError: with *wait*, no answer came; the request may still be carried out.
            ValueError: the request could not be carried out as given.
        """
        with _scope("resume", tenant):
            request = resume_request(
                correlation_id,
                stop_id,
                data_update=data_update,
                skip=skip,
                emit=emit,
                resumed_by=resumed_by,
                note=note,
            )
            return await self._ask(request, wait)

    async def resolve(
        self,
        correlation_id: str,
        *,
        resolution: str,
        resolved_by: str,
        note: str = "",
        replayed_as: str | None = None,
        wait: float | None = None,
        tenant: TenantContext | str | None = None,
    ) -> Event:
        """Ask to end the stopped transaction in *resolution*, without running anything (#908).

        *resolution* is ``completed`` (the work was done outside, or by *replayed_as*) or
        ``partially_committed`` (it is left undone). Every open stop of the transaction is
        answered. Returns and raises as :meth:`resume` does; with *wait*, the first
        ``choreography.resolved``: it ends the transaction.
        """
        with _scope("resolve", tenant):
            request = resolve_request(
                correlation_id,
                resolution=resolution,
                resolved_by=resolved_by,
                note=note,
                replayed_as=replayed_as,
            )
            return await self._ask(request, wait)

    async def _ask(self, request: Event, wait: float | None) -> Event:
        return await ask(self._bus, with_trace_context(request), self._send, wait)

    async def _send(self, request: Event) -> None:
        if self._state is None:
            await self._bus.publish(request)
        else:  # on the unified log, logged and published through the outbox
            await self._state.publish(OPERATOR, request, self._bus.publish)


def _scope(method: str, tenant: TenantContext | str | None) -> AbstractContextManager[object]:
    """The scope of *tenant*, or the ambient one."""
    given = tenant_argument(f"ChoreographyEngine.{method}", tenant)
    return tenant_scope(write_tenant() if given is None else given)
