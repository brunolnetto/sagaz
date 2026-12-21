"""The operator API of a saga stopped for forward recovery (#717, #835).

docs/reference/saga-lifecycle.md, "Forward recovery: resume and resolve":

- :meth:`resume_forward` runs the pending steps again, in the same run (``SagaResumed``);
- :meth:`pending_steps` lists them, without running anything;
- :meth:`continue_resumed` goes on with a resumed run a process stop interrupted (#718);
- :meth:`resolve` settles the saga as ``completed`` or ``partially_committed``
  (``SagaResolved``), without running anything;
- :meth:`compensate_stopped` undoes a saga stopped before any pivot completed
  (``CompensationStarted`` with ``ordered_by``, #974).

They wrap the engine of #716 (:mod:`._resume`) and :mod:`._resolve`. Each runs in the
ambient tenant scope, or as ``tenant=``. One operator wins: the unified saga log's guard
refuses the loser; on the classic saga storage the decision is claimed first
(:mod:`._recovery_claim`). Either way the loser gets ``NotAwaitingRecoveryError`` and
nothing of theirs is recorded or run.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import sagaz.core.decorators._compensate_stopped as _ordered
import sagaz.core.decorators._recovery_claim as _claim
import sagaz.core.decorators._resolve as _resolve
from sagaz.core.tenant import TenantContext, resolve_tenant, tenant_execution, tenant_scope
from sagaz.core.types import SagaStatus

if TYPE_CHECKING:
    from sagaz.core.events import SagaResolved
    from sagaz.core.storage.event_store import SagaEventStore
    from sagaz.core.storage.interfaces import SagaStorage


class _DecoratorRecoveryApiMixin:
    """``resume_forward``, ``pending_steps`` and ``resolve`` of the declarative Saga."""

    if TYPE_CHECKING:
        _config: Any

        async def _resume_forward(
            self,
            saga_id: str,
            *,
            skip: Iterable[str] = (),
            context_update: dict[str, Any] | None = None,
            resumed_by: str = "",
            note: str = "",
            fence: Callable[[], Awaitable[None]] | None = None,
        ) -> dict[str, Any]: ...

        async def _pending_steps(self, saga_id: str) -> list[str]: ...

        async def _continue_resumed(self, saga_id: str) -> dict[str, Any]: ...

        async def _compensate_stopped(
            self,
            saga_id: str,
            *,
            ordered_by: str,
            note: str = "",
            fence: Callable[[], Awaitable[None]] | None = None,
        ) -> SagaStatus: ...

    async def resume_forward(
        self,
        saga_id: str,
        *,
        skip: Iterable[str] = (),
        context: dict[str, Any] | None = None,
        resumed_by: str = "",
        note: str = "",
        tenant: TenantContext | str | None = None,
    ) -> dict[str, Any]:
        """Resume *saga_id*, stopped in ``forward_recovery``: its pending steps run.

        The step it stopped at runs again, through its ``@forward_recovery`` handler with
        a full budget if it fails again, then the steps after it, in the same run and
        saga id. ``SagaResumed`` is recorded first.

        Args:
            saga_id: The stopped saga.
            skip: Pending steps that do not run, have no result and are not compensated:
                only steps downstream of a completed pivot, the stopped one among them.
            context: Merged over the stored context first (a shallow merge): the
                alternative the steps read. It cannot change ``saga_id`` or ``tenant_id``.
            resumed_by: Who decided, for the record.
            note: Why, for the record.
            tenant: Act as this tenant (a ``TenantContext`` or a tenant id); default,
                the ambient tenant scope.

        Returns:
            The final context, as ``run`` does.

        Raises:
            NotAwaitingRecoveryError: the saga is not in ``forward_recovery`` (a
                ``partially_committed`` saga is ended), or another operator resumed or
                resolved it first.
            ConcurrencyError: on the unified log, another operator wrote between this
                request's read and its write (the parent of ``NotAwaitingRecoveryError``).
            ValueError: a ``skip`` that is not allowed, a ``context`` that changes the
                run's keys, or no stored state for the saga. Nothing is recorded.
            SagaFailedError: the resumed run failed or stopped again.
        """
        steps = [skip] if isinstance(skip, str) else list(skip)
        async with self._recovery_scope(tenant, admit=True):
            storage = self._claimed_storage()
            if storage is None:  # the unified saga log's guard decides
                return await self._resume_forward(
                    saga_id, skip=steps, context_update=context, resumed_by=resumed_by, note=note
                )
            claim = await _claim.RecoveryClaim.acquire(
                storage, saga_id, decision="resume", by=resumed_by, lease=self._claim_lease()
            )
            try:
                return await self._resume_forward(
                    saga_id,
                    skip=steps,
                    context_update=context,
                    resumed_by=resumed_by,
                    note=note,
                    fence=claim.fence,
                )
            finally:  # given back if the stop is still open, else the stale claims go
                await claim.finish()

    async def continue_resumed(
        self, saga_id: str, *, tenant: TenantContext | str | None = None
    ) -> dict[str, Any]:
        """Go on with a resumed run that a process stop interrupted (#718).

        For a saga left ``executing`` after ``SagaResumed``: the process that resumed it
        stopped before the run ended. The steps that completed since the resume do not
        run again, and the decision is not recorded again. A step that was running when
        the process stopped runs again, unless its idempotency key fails it with
        ``StepInDoubtError`` (which its ``@forward_recovery`` handler decides on).

        Call it from one place, as a restarted process does: two calls at once both run
        the pending steps.

        Returns:
            The final context, as ``run`` does.

        Raises:
            NotAwaitingRecoveryError: the saga is not a resumed run under way (it is
                stopped, ended, or never resumed).
            ValueError: no stored state for the saga.
            SagaFailedError: the run failed or stopped again.
        """
        async with self._recovery_scope(tenant, admit=True):
            return await self._continue_resumed(saga_id)

    async def pending_steps(
        self, saga_id: str, *, tenant: TenantContext | str | None = None
    ) -> list[str]:
        """The steps ``resume_forward(saga_id)`` would run, in execution order.

        The steps that did not complete and were not skipped, by a person or by their
        handler; nothing runs and nothing is recorded.
        """
        async with self._recovery_scope(tenant, admit=False):
            return await self._pending_steps(saga_id)

    async def resolve(
        self,
        saga_id: str,
        *,
        resolution: str,
        resolved_by: str,
        note: str = "",
        replayed_as: str | None = None,
        tenant: TenantContext | str | None = None,
    ) -> SagaResolved:
        """Settle *saga_id*, stopped in ``forward_recovery``, without running a step.

        Records ``SagaResolved`` and ends the saga in *resolution*: ``completed`` (the
        remaining work was done outside sagaz, or by the replay ``replayed_as``) or
        ``partially_committed`` (it is left undone; nothing is compensated).

        Raises:
            NotAwaitingRecoveryError: the saga is not in ``forward_recovery``, or another
                operator resumed or resolved it first (``ConcurrencyError``, its parent,
                when that happened between this request's read and its write).
            ValueError: an unknown *resolution*, or no stored state for the saga.
        """
        _resolve.check_resolution(resolution, replayed_as)
        async with self._recovery_scope(tenant, admit=False):
            store, required = self._event_store()
            return await _resolve.resolve_stored(
                saga_id,
                resolution=resolution,
                resolved_by=resolved_by,
                note=note,
                replayed_as=replayed_as,
                storage=self._config.storage if self._config else None,
                event_store=store,
                required=required,
                claim_lease=self._claim_lease(),
            )

    async def compensate_stopped(
        self,
        saga_id: str,
        *,
        ordered_by: str,
        note: str = "",
        tenant: TenantContext | str | None = None,
    ) -> SagaStatus:
        """Compensate *saga_id*, stopped in ``forward_recovery`` before any pivot (#974).

        For a saga that a handler declared with ``before_pivot=True`` stopped: its
        completed steps are compensated, as when a run fails. ``CompensationStarted`` is
        recorded first, with ``ordered_by`` and ``note``.

        Returns:
            The final status: ``ROLLED_BACK``, or ``FAILED`` if a compensation failed.

        Raises:
            NotAwaitingRecoveryError: the saga is not in ``forward_recovery``, or another
                operator resumed, resolved or compensated it first.
            ValueError: a pivot completed (resume or resolve the saga instead), an empty
                ``ordered_by``, or no stored state for the saga. Nothing is recorded.
        """
        _ordered.check_ordered_by(ordered_by)
        async with self._recovery_scope(tenant, admit=True):
            storage = self._claimed_storage()
            if storage is None:  # the unified saga log's guard decides
                return await self._compensate_stopped(saga_id, ordered_by=ordered_by, note=note)
            claim = await _claim.RecoveryClaim.acquire(
                storage, saga_id, decision="compensate", by=ordered_by, lease=self._claim_lease()
            )
            try:
                return await self._compensate_stopped(
                    saga_id, ordered_by=ordered_by, note=note, fence=claim.fence
                )
            finally:
                await claim.finish()

    # -- the stores and the scope ---------------------------------------------------------

    def _event_store(self) -> tuple[SagaEventStore | None, bool]:
        """The saga's event store (the unified log, or ADR-033), and whether it must record."""
        from sagaz.core.storage.event_store.recorder import (
            event_sourcing_settings,
            recording_required,
        )

        settings = event_sourcing_settings(self)
        if settings is None:
            return None, False
        return settings[0], recording_required(settings[0], self._config)

    def _claimed_storage(self) -> SagaStorage | None:
        """The classic storage a decision is claimed on: None when the unified log decides."""
        store, _ = self._event_store()
        if getattr(store, "authoritative", False) is True:
            return None
        storage: SagaStorage | None = self._config.storage if self._config else None
        return storage

    def _claim_lease(self) -> float | None:
        """``SagaConfig.recovery_claim_lease``: how long a classic claim holds (#915)."""
        lease = getattr(self._config, "recovery_claim_lease", None)
        return None if lease is None else float(lease)

    @asynccontextmanager
    async def _recovery_scope(
        self, tenant: TenantContext | str | None, *, admit: bool
    ) -> AsyncIterator[None]:
        """Act in the ambient tenant scope, or as *tenant* (admitted when work runs)."""
        if tenant is None:
            yield
            return
        resolved = resolve_tenant(tenant, getattr(self._config, "tenant_registry", None))
        if admit:  # a resume runs steps: the tenant's quotas apply, as for run()
            async with tenant_execution(resolved):
                yield
            return
        with tenant_scope(resolved.tenant_id):
            yield
