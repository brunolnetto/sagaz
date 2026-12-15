"""Delivering events to participants: idempotency, tenancy, failures and compensation.

Used by :class:`~sagaz.choreography.engine.ChoreographyEngine` for every event a
registered participant receives (ADR-029, #56).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import sagaz.choreography._arrival as _arrival
import sagaz.choreography._recovering as _recovering
import sagaz.choreography._stamp as _stamp
import sagaz.core._checks as _checks
from sagaz.choreography._attempts import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RETRY_BACKOFF_BASE,
    DEFAULT_TIMEOUT,
)
from sagaz.choreography._compensation import compensate_all, count
from sagaz.choreography._holds import Holds
from sagaz.choreography._lateness import Arrival, arrival, judge
from sagaz.choreography._observe import listener_context, notify, span, with_trace_context
from sagaz.choreography._pivot import commit, lost_lineage
from sagaz.choreography._tenancy import REFUSED, Tenancy
from sagaz.choreography._tombstone import after_compensation, after_completion, ended_state
from sagaz.choreography.events import COMPENSATE, COMPENSATED, PIVOTED, Event
from sagaz.choreography.saga import ChoreographedSaga, current_cause
from sagaz.core.tenant import tenant_scope

if TYPE_CHECKING:
    import prometheus_client

logger = logging.getLogger(__name__)

CHOREOGRAPHY_EVENTS: prometheus_client.Counter | None
CHOREOGRAPHY_HANDLER_SECONDS: prometheus_client.Histogram | None
CHOREOGRAPHY_DEADLINES: prometheus_client.Counter | None
CHOREOGRAPHY_LOST_LINEAGE: prometheus_client.Counter | None

try:
    from prometheus_client import Counter, Histogram

    CHOREOGRAPHY_EVENTS = Counter(
        "sagaz_choreography_events_total",
        "Events delivered to choreography participants, by outcome",
        ["participant", "event_type", "outcome"],
    )
    CHOREOGRAPHY_HANDLER_SECONDS = Histogram(
        "sagaz_choreography_handler_seconds",
        "Time spent in choreography event handlers",
        ["participant", "event_type"],
    )
    CHOREOGRAPHY_DEADLINES = Counter(
        "sagaz_choreography_deadlines_expired_total",
        "Choreographed transactions compensated because their deadline expired",
        ["participant"],
    )
    CHOREOGRAPHY_LOST_LINEAGE = Counter(
        "sagaz_choreography_events_without_lineage_total",
        "Events delivered with a cause and no lineage leading to it (an older producer)",
        ["participant", "source"],
    )
except ImportError:  # pragma: no cover - prometheus_client is optional
    CHOREOGRAPHY_EVENTS = CHOREOGRAPHY_HANDLER_SECONDS = None
    CHOREOGRAPHY_DEADLINES = CHOREOGRAPHY_LOST_LINEAGE = None


def _check_lineage(participant: str, event: Event) -> None:
    """Count (and log, once per source) an event whose lineage was lost on the way (#571)."""
    if lost_lineage(participant, event) and CHOREOGRAPHY_LOST_LINEAGE is not None:
        CHOREOGRAPHY_LOST_LINEAGE.labels(participant, event.source or "").inc()


def _count(participant: str, event_type: str, outcome: str) -> None:
    if CHOREOGRAPHY_EVENTS is not None:
        CHOREOGRAPHY_EVENTS.labels(participant, event_type, outcome).inc()


#: ``outcome`` of an event late by its transaction's deadline (#749, #817).
LATE = "late"

#: Never refused nor queued for a tenant: they undo, or record what is not undone.
_CONTROL = (COMPENSATE, COMPENSATED, PIVOTED)

#: Added to the time all attempts of a handler may take, for its delivery's lease.
LEASE_MARGIN = 60.0
#: The lease of a delivery whose handler has no timeout.
UNBOUNDED_LEASE = 3600.0


@dataclass(frozen=True)
class RetryDefaults:
    """The engine's retry settings for handlers that do not set their own (#561).

    *delivery_lease*, when set, is the reservation of every delivery (seconds);
    otherwise :meth:`lease` derives it from the handler's retries and timeout.
    """

    max_retries: int = DEFAULT_MAX_RETRIES
    timeout_seconds: float | None = DEFAULT_TIMEOUT
    retry_backoff_base: float = DEFAULT_RETRY_BACKOFF_BASE
    delivery_lease: float | None = None

    def __post_init__(self) -> None:
        _checks.number("default_max_retries", self.max_retries, inclusive=True, integer=True)
        _checks.number("default_timeout", self.timeout_seconds, optional=True)
        _checks.number("retry_backoff_base", self.retry_backoff_base, inclusive=True)
        _checks.number("delivery_lease", self.delivery_lease, optional=True)

    @property
    def undo(self) -> tuple[int, float | None, float]:
        """``(max_retries, timeout_seconds, retry_backoff_base)`` of a compensation."""
        return self.max_retries, self.timeout_seconds, self.retry_backoff_base

    def lease(self, max_retries: int, timeout_seconds: float | None) -> timedelta:
        """How long a delivery stays reserved: long enough for all its attempts."""
        if self.delivery_lease is not None:
            return timedelta(seconds=self.delivery_lease)
        if timeout_seconds is None:
            return timedelta(seconds=UNBOUNDED_LEASE)
        backoffs = sum(self.retry_backoff_base * 2**n for n in range(max_retries))
        return timedelta(seconds=(max_retries + 1) * timeout_seconds + backoffs + LEASE_MARGIN)


class Dispatcher:
    """Delivers one event to one participant, once per ``event_id``.

    A delivery is reserved while it is handled (a lease, #561): a duplicate
    arriving meanwhile is dropped, and a redelivery after a crash is handled
    once the reservation expired. When handled (or its failure reported), it
    is done for good. Deduplication comes first: a duplicate is never counted
    as late (see :meth:`_business` for the checks after it). Deduplication,
    completed actions and tombstones live in the participant's state (#448), in
    the event's tenant scope.
    """

    def __init__(
        self,
        publish: Callable[[Event], Awaitable[None]],
        completion_events: frozenset[str],
        defaults: RetryDefaults | None = None,
        tenancy: Tenancy | None = None,
        *,
        act_after_completion: bool = False,
        shared_deadlines: bool = True,
    ) -> None:
        self._publish = publish
        self._completion_events = completion_events
        self._defaults = defaults or RetryDefaults()
        self._tenancy = tenancy or Tenancy()
        #: How long a claim on a deadline holds (the engine's ``deadline_lease``, #749).
        self.deadline_lease = timedelta(seconds=60)
        #: Run handlers of business events after their transaction completed (#816).
        self.act_after_completion = _checks.flag("act_after_completion", act_after_completion)
        #: Judge lateness by the deadline events carry, every participant (#817).
        self.shared_deadlines = _checks.flag("shared_deadlines", shared_deadlines)
        #: The late completions participants hold (the engine's, #817).
        self.holds = Holds()

    @property
    def undo_defaults(self) -> tuple[int, float | None, float]:
        """The retry settings of the participants' compensations, run late too (#676)."""
        return self._defaults.undo

    async def dispatch(self, saga: ChoreographedSaga, event: Event) -> None:
        """Deliver *event* to *saga* as its tenant (#564).

        Undoing is never refused nor queued: compensation runs whatever the tenant's
        state. For the rest, a tenant the registry refuses is not run (the participant
        asks for compensation instead), and a transaction waits for a quota slot.
        """
        _check_lineage(saga.name, event)
        _stamp.mismatch(saga.name, saga._stamp, event)  # another major: reported (#758)
        if event.event_type in _CONTROL or not saga.handles(event.event_type):
            with tenant_scope(self._tenancy.context(event.tenant_id)):
                await self._dispatch(saga, event)
            return
        try:
            tenant = self._tenancy.resolve(event.tenant_id)
        except REFUSED as error:
            with tenant_scope(event.tenant_id):
                await self._refuse(saga, event, error)
            return
        async with self._tenancy.transaction(tenant, event.saga_id, wait=True):
            with tenant_scope(tenant):
                await self._dispatch(saga, event)

    async def _refuse(self, saga: ChoreographedSaga, event: Event, error: Exception) -> None:
        """Do not run *saga*'s handler for a refused tenant: ask for compensation."""
        lease = self._defaults.lease(*self._policy(saga, event))
        if not await saga._state.claim_delivery(saga.name, event.event_id, lease):
            _count(saga.name, event.event_type, "duplicate")
            return
        _count(saga.name, event.event_type, "tenant_refused")
        _arrival.observe(saga.name, event, "tenant_refused", arrival(event))
        logger.warning("%s refuses %r: %s", saga.name, event.event_type, error)
        await self._publish_failure(saga, event, error)
        await saga._state.finish_delivery(saga.name, event.event_id)

    def _policy(self, saga: ChoreographedSaga, event: Event) -> tuple[int, float | None]:
        """The handler's ``(max_retries, timeout_seconds)``, the engine's where unset."""
        max_retries, timeout_seconds = saga.retry_policy(event.event_type)
        return (
            self._defaults.max_retries if max_retries is None else max_retries,
            self._defaults.timeout_seconds if timeout_seconds is None else timeout_seconds,
        )

    def _lease(self, saga: ChoreographedSaga, event: Event) -> timedelta:
        if event.event_type in (COMPENSATE, PIVOTED):
            return self._defaults.lease(self._defaults.max_retries, self._defaults.timeout_seconds)
        lease = self._defaults.lease(*self._policy(saga, event))
        if self._defaults.delivery_lease is not None:  # set by hand: every delivery's
            return lease
        return _recovering.lease(saga, event, lease)  # its recovery retries too (#665)

    async def _dispatch(self, saga: ChoreographedSaga, event: Event) -> None:
        if not await saga._state.claim_delivery(
            saga.name, event.event_id, self._lease(saga, event)
        ):
            _count(saga.name, event.event_type, "duplicate")  # not observed again (#750)
            return
        # Every path below finishes the delivery; only a crash (or cancellation)
        # leaves the reservation to expire, so that a redelivery is handled.
        seen = arrival(event)  # recorded now, on this participant's clock (time-axes.md)
        outcome = None
        if event.event_type in (COMPENSATE, PIVOTED):
            await self._control(saga, event)
        elif outcome := await self._business(saga, event, seen):
            _arrival.observe(saga.name, event, outcome, seen)
        await saga._state.finish_delivery(saga.name, event.event_id)
        if event.event_type in self._completion_events and event.saga_id:
            if outcome == LATE:  # its actions wait for the owner's compensation (#817)
                self.holds.keep(saga, event.tenant_id, event.saga_id, seen.recorded_at)
            else:
                await saga.forget(event.saga_id)

    async def _control(self, saga: ChoreographedSaga, event: Event) -> None:
        if event.event_type == COMPENSATE:
            with span(saga.name, event, "compensate transaction"):
                await self._compensate(saga, event)
        else:
            await commit(saga, event)  # what this participant did so far stays done (#571)

    async def _business(self, saga: ChoreographedSaga, event: Event, seen: Arrival) -> str | None:
        """Handle *event*, or refuse it; return the outcome (``None``: neither).

        A participant judges the events it acts on: its handlers' and the completion
        events. After the delivery's claim (a duplicate is not refused again), in order:

        1. compensated (#446): the transaction is undone here, whatever the event's time;
           an event that is also late does not ask for compensation again;
        2. late (#749, #817): concluded after the transaction's deadline, or arrived after
           its allowed lateness. Not acted on; the deadline's owner compensates. A late
           completion does not complete the transaction, so it leaves no completion
           tombstone to check after;
        3. completed (#816): a business event of a transaction that completed on time.

        Acting on a refused event now would leave an effect nothing will undo, so it is
        not handled. Each refusal is logged with both its times (time-axes.md); the
        delivery record keeps it.
        """
        handles = saga.handles(event.event_type)
        if not handles and event.event_type not in self._completion_events:
            return None
        state = await ended_state(saga, event) if handles else None  # one lookup
        refused = after_compensation(saga, event, state, seen)
        if refused is None and await self._late(saga, event, seen):
            refused = LATE
        if refused is None and handles:
            refused = after_completion(
                saga,
                event,
                state,
                self._completion_events,
                seen,
                act_after_completion=self.act_after_completion,
            )
        if refused is not None:
            _count(saga.name, event.event_type, refused)
            return refused
        return await self._handle(saga, event) if handles else None  # raises if unreported

    async def _late(self, saga: ChoreographedSaga, event: Event, seen: Arrival) -> bool:
        """True if *event* is late for its transaction's event-time deadline (#749, #817).

        With ``shared_deadlines`` every participant judges, by the deadline the event
        carries (no store lookup). The owner of one also judges events that do not carry
        it, from its state, as before #817.
        """
        if event.event_type == COMPENSATED:
            return False
        late = await judge(
            saga, event, self._publish, self.deadline_lease, seen, shared=self.shared_deadlines
        )
        if late is None:
            return False
        if late.compensating and CHOREOGRAPHY_DEADLINES is not None:
            CHOREOGRAPHY_DEADLINES.labels(saga.name).inc()  # as if the deadline expired
        return True

    async def _handle(self, saga: ChoreographedSaga, event: Event) -> str:
        """Run *saga*'s handler for *event*; return how it ended (its ``outcome``).

        ``handled`` or ``failed`` (compensation asked), or, after a pivot with a recovery
        handler (#665), ``recovered``, ``skipped`` or ``stopped`` (nothing compensated).
        """
        result = "failed"
        token = current_cause.set(event)
        started = time.perf_counter()
        ctx = listener_context(event)
        await notify(saga._listeners, "on_step_enter", saga.name, event.event_type, ctx)
        try:
            # The handler, its follow-on events and its failure report are in one
            # span, continuing the trace of the span that published *event* (#563).
            with span(saga.name, event, "handle") as outcome:
                try:
                    result, recovered_from = await self._run(saga, event)
                except Exception as error:
                    outcome.failed(error)
                    await self._failed(saga, event, ctx, error)
                else:
                    _count(saga.name, event.event_type, result)
                    hook = "on_step_success" if recovered_from is None else "on_step_failure"
                    await notify(  # skipped or stopped (#665): failed, nothing compensated
                        saga._listeners, hook, saga.name, event.event_type, ctx, recovered_from
                    )
        finally:
            current_cause.reset(token)
            if CHOREOGRAPHY_HANDLER_SECONDS is not None:
                CHOREOGRAPHY_HANDLER_SECONDS.labels(saga.name, event.event_type).observe(
                    time.perf_counter() - started
                )
        return result

    async def _run(self, saga: ChoreographedSaga, event: Event) -> _recovering.Delivered:
        max_retries, timeout_seconds = self._policy(saga, event)

        async def run(this: Event) -> None:  # *event*, or an alternate copy of it (#665)
            # In the tenant scope dispatch() set, with its TenantContext: its quotas cap these.
            await saga._run(
                this,
                max_retries=max_retries,
                timeout_seconds=timeout_seconds,
                retry_backoff_base=self._defaults.retry_backoff_base,
            )

        return await _recovering.deliver(saga, event, run, max_retries + 1)

    async def _failed(
        self, saga: ChoreographedSaga, event: Event, ctx: dict[str, Any], error: Exception
    ) -> None:
        _count(saga.name, event.event_type, "failed")
        logger.exception("%s failed on %r (saga_id=%s)", saga.name, event.event_type, event.saga_id)
        await notify(saga._listeners, "on_step_failure", saga.name, event.event_type, ctx, error)
        await self._publish_failure(saga, event, error)

    async def _publish_failure(
        self, saga: ChoreographedSaga, event: Event, error: Exception
    ) -> None:
        if not event.saga_id:
            return  # no transaction to compensate
        data: dict[str, Any] = {
            "participant": saga.name,
            "failed_event_type": event.event_type,
            "failed_event_id": event.event_id,
            "reason": f"{type(error).__name__}: {error}",
        }
        report = _stamp.stamped(saga._stamp, Event(COMPENSATE, data, source=saga.name))
        report = with_trace_context(report.caused_by(event))
        await saga._state.publish(saga.name, report, self._publish)

    async def _compensate(self, saga: ChoreographedSaga, event: Event) -> None:
        if not event.saga_id:
            return
        undone, failed, kept = await compensate_all(  # in dispatch()'s tenant scope
            saga,
            event.saga_id,
            max_retries=self._defaults.max_retries,
            timeout_seconds=self._defaults.timeout_seconds,
            retry_backoff_base=self._defaults.retry_backoff_base,
        )
        for outcome, actions in (("undone", undone), ("failed", failed), ("kept", kept)):
            count(saga.name, outcome, len(actions))
        data = {"participant": saga.name, "undone": undone, "failed": failed, "kept": kept}
        report = _stamp.stamped(saga._stamp, Event(COMPENSATED, data, source=saga.name))
        report = with_trace_context(report.caused_by(event))
        await saga._state.publish(saga.name, report, self._publish)
