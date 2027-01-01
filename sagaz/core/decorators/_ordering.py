"""Execution-order mixin for the declarative Saga (topological levels of steps).

The level arithmetic is the kernel's (:mod:`sagaz.kernel._levels`, ADR-046).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sagaz.kernel import _levels

if TYPE_CHECKING:
    from sagaz.core.decorators import SagaStepDefinition


class _DecoratorOrderingMixin:
    """Mixin computing parallelisable execution levels from step dependencies."""

    # Attributes provided by the concrete Saga host.
    _steps: list[SagaStepDefinition]

    def get_execution_order(self) -> list[list[SagaStepDefinition]]:
        """
        Compute step execution order respecting dependencies.

        Returns:
            List of levels, where steps in each level can run in parallel

        Raises:
            SagaDefinitionError: A step depends on no step, or a dependency cycle
                (also a ``ValueError``).
        """
        if not self._steps:
            return []
        from sagaz.core.decorators._validation import check_dependencies, warn_parallel_pivots

        check_dependencies(self._steps)
        if getattr(self, "_pivots_checked", None) != len(self._steps):  # once per definition
            self._pivots_checked = len(self._steps)
            name = getattr(self, "saga_name", None) or type(self).__name__
            warn_parallel_pivots(name, self._steps)

        step_map = {s.step_id: s for s in self._steps}
        deps = {s.step_id: s.depends_on for s in self._steps}
        try:  # declaration order, never a set's order (#1113)
            order = _levels.levels(list(step_map), deps)
        except _levels.CycleError:
            msg = "Circular dependency detected in saga steps"
            raise ValueError(msg) from None
        return [[step_map[step_id] for step_id in level] for level in order]
