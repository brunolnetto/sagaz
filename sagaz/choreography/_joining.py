"""``ChoreographedSaga.on_all`` and the discovery of ``@on_all`` joins (#629, #742).

What a join is, how its contributions are kept and when its handler runs: :mod:`._joins`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import timedelta
from typing import TYPE_CHECKING, Any, cast

import sagaz.choreography._joins as _join
from sagaz.choreography.decorators import (
    RetryPolicy,
    call_maybe_async,
    declaration,
    get_emits,
    get_retry_policy,
)
from sagaz.core.exceptions import SagaDefinitionError

if TYPE_CHECKING:
    from sagaz.choreography._waits import Waits
    from sagaz.choreography.events import Event
    from sagaz.choreography.saga import ChoreographedSaga
    from sagaz.core.retry import RetryPolicy as StepRetryPolicy


async def _not_called(event: Event) -> None:  # pragma: no cover - joins are dispatched apart
    msg = f"{event.event_type!r} feeds a join: ChoreographedSaga._run dispatches it"
    raise AssertionError(msg)


class _JoiningMixin:
    """Joins of a ``ChoreographedSaga``: declared with ``@on_all`` or ``on_all()``."""

    name: str
    _joins: _join.Joins
    _waits: Waits
    _policies: dict[str, RetryPolicy]
    _emits: dict[str, frozenset[str]]
    _compensators: dict[str, Any]
    _declarative: bool
    _publish: Any

    if TYPE_CHECKING:

        def _add_handler(
            self, event_type: str, handler: Callable[[Event], Any], what: str
        ) -> None: ...

    def _add_join(
        self,
        join: _join.Join,
        policy: RetryPolicy,
        retry: StepRetryPolicy | None,
        emits: frozenset[str] | None,
    ) -> None:
        """Route each of *join*'s event types to it, with its retries and declared emits."""
        self._joins.add(join)
        for kind in sorted(join.types):
            self._add_handler(kind, _not_called, f"the join {join.key!r}")
            self._policies[kind] = policy
            if retry is not None:
                self._waits.retry[kind] = retry
            if emits is not None:
                self._emits[kind] = emits

    def _discover_join(self, method: _join.JoinHandler) -> None:
        """Register the join ``@on_all`` declared on *method*, if any."""
        join = _join.discover(method)
        if join is not None:
            retry = getattr(method, "_choreography_retry", None)
            self._add_join(join, get_retry_policy(method), retry, get_emits(method))

    def on_all(
        self,
        event_types: Iterable[str],
        handler: Callable[[Mapping[str, Event], ChoreographedSaga], Any],
        compensation: Callable[[Event, ChoreographedSaga], Any] | None = None,
        *,
        within: timedelta | float | None = None,
        max_retries: int | None = None,
        timeout_seconds: float | None = None,
        retry: StepRetryPolicy | None = None,
        emits: Iterable[str] | None = None,
    ) -> ChoreographedSaga:
        """Handle the join of *event_types*: *handler* runs once all of them arrived (#629).

        The imperative counterpart of ``@on_all``: *handler* is called as
        ``handler(events, participant)``, *compensation* as ``compensation(event,
        participant)`` with the event of type ``join_key(event_types)``. Returns the
        participant. Raises ``SagaDefinitionError`` as ``on()`` does, and when an event
        type already has a handler or feeds another join.
        """
        if self._declarative or self._publish is not None:
            msg = f"{self.name}: add joins before registering, in the style of on()"
            raise SagaDefinitionError(msg)
        types = _join.check(event_types, within)
        key = _join.join_key(types)
        declared = declaration(
            key,
            max_retries=max_retries,
            timeout_seconds=timeout_seconds,
            emits=emits,
            handler=handler,
            compensation=compensation,
        )
        from sagaz.choreography._waits import check_retry

        check_retry(f"join {key!r}:", retry)
        seconds = within.total_seconds() if isinstance(within, timedelta) else within
        participant: Any = self

        async def run(events: Mapping[str, Event]) -> object:
            return await call_maybe_async(handler, events, participant)

        self._add_join(
            _join.Join(types, run, seconds), (max_retries, timeout_seconds), retry, declared
        )
        if compensation is not None:

            async def undo(event: Event) -> object:
                return await call_maybe_async(compensation, event, participant)

            self._compensators[key] = undo
        return cast("ChoreographedSaga", participant)
