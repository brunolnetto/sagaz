"""Running region-assigned steps through the multi-region coordinator (ADR-034, #59)."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from sagaz.core.decorators._on_copy import call_on_copy
from sagaz.core.events import json_safe
from sagaz.core.regions._protocol import ACTION, COMPENSATION

if TYPE_CHECKING:
    from sagaz.core.decorators import Saga, SagaStepDefinition
    from sagaz.core.regions import MultiRegionCoordinator


class _RegionRoutingMixin:
    """Runs a step locally, or in its region's workers when it declares one."""

    saga: Saga

    def _coordinator(self) -> MultiRegionCoordinator | None:
        from sagaz.core.regions import MultiRegionCoordinator

        coordinator = getattr(self.saga._config, "regions", None)
        return coordinator if isinstance(coordinator, MultiRegionCoordinator) else None

    def _check_regions(self) -> None:
        """Fail before the saga starts if a step's region cannot be served."""
        regional = [s for s in self.saga._steps if s.region is not None]
        if not regional:
            return
        coordinator = self._coordinator()
        if coordinator is None:
            names = ", ".join(f"{s.step_id} ({s.region})" for s in regional)
            msg = f"Steps declare a region but SagaConfig.regions has no coordinator: {names}"
            raise ValueError(msg)
        for step in regional:
            coordinator.registry.get(step.region or "")  # unknown region: ValueError

    async def _run_step(self, step: SagaStepDefinition, kind: str = ACTION) -> Any:
        fn = step.forward_fn if kind == ACTION else step.compensation_fn
        assert fn is not None
        coordinator = self._coordinator() if step.region is not None else None
        if coordinator is None or step.region is None:
            return await self._call_local(fn)
        target = coordinator.target(step.region)
        if target == coordinator.home:
            return await self._call_local(fn)
        return await coordinator.run(
            target,
            saga_name=self.saga.saga_name or type(self.saga).__name__,
            saga_id=self.saga._saga_id,
            step=step.step_id,
            kind=kind,
            context=self.saga._context,
            declared=step.region,
        )

    async def _run_compensation(self, step_id: str, fallback: Any) -> Any:
        step = self.saga._step_registry.get(step_id)
        if step is None or step.region is None or step.compensation_fn is None:
            return await self._call_local(fallback)
        return await self._run_step(step, COMPENSATION)

    async def _call_local(self, fn: Callable[..., object]) -> object:
        """Call a step or compensation here, on a copy of the context (#536, #1120)."""
        return await call_on_copy(fn, self.saga._context, self._merge_changes)

    def _merge_changes(self, changes: dict[str, Any]) -> None:
        """Merge what a function changed in its copy, into the context the log writes too."""
        if not changes:
            return
        self.saga._context.update(changes)
        recorder = getattr(self, "_recorder", None)
        keep = getattr(recorder.store if recorder else None, "keep_changes", None)
        if keep is not None:  # the unified log writes the context when the run ends
            keep(self.saga._saga_id, json_safe(changes))
