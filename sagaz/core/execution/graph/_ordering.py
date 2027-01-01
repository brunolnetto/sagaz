"""Ordering/validation mixin for ``SagaExecutionGraph`` (topological levels, cycles).

The level arithmetic is the kernel's (:mod:`sagaz.kernel._levels`, ADR-046).
"""

from sagaz.core.execution.graph._exceptions import CircularDependencyError, MissingDependencyError
from sagaz.core.execution.graph._types import CompensationNode
from sagaz.kernel import _levels


class _GraphOrderingMixin:
    """Mixin computing compensation order and validating the dependency graph."""

    # Attributes provided by the concrete graph host.
    nodes: dict[str, CompensationNode]
    executed_steps: list[str]

    def get_compensation_order(self) -> list[list[str]]:
        """
        Compute compensation execution order respecting dependencies.

        Returns a list of levels, where each level contains steps that
        can be compensated in parallel. Levels must be executed sequentially.

        The order is the REVERSE of the dependency order because:
        - If step B depends on step A (A must run before B)
        - Then B's compensation must run BEFORE A's compensation

        Steps compensate in declaration order within a level: the order the compensations
        were registered, not the order the steps finished in (#1113).

        Returns:
            List of levels, each level is a list of step IDs

        Raises:
            CircularDependencyError: If circular dependencies exist
        """
        try:
            return _levels.compensation_levels(
                list(self.nodes), self._depends_on(), self.executed_steps
            )
        except _levels.CycleError as exc:
            deps = self._build_reverse_dependencies(exc.remaining)
            raise CircularDependencyError(self._find_cycle(deps, exc.remaining)) from None

    def _depends_on(self) -> dict[str, list[str]]:
        return {step_id: node.depends_on for step_id, node in self.nodes.items()}

    def _build_reverse_dependencies(self, steps: list[str]) -> dict[str, set[str]]:
        """Build reverse dependency graph for compensation ordering."""
        return _levels.reverse_dependencies(steps, self._depends_on())

    def _topological_sort_levels(
        self, deps: dict[str, set[str]], order: list[str]
    ) -> list[list[str]]:
        """Perform topological sort returning levels for parallel execution.

        *order* is the declaration order: every level lists its steps in that order,
        never in the iteration order of a set, which depends on ``PYTHONHASHSEED`` (#1113).
        """
        try:
            return _levels.levels(order, deps)
        except _levels.CycleError as exc:
            raise CircularDependencyError(self._find_cycle(deps, exc.remaining)) from None

    def _find_cycle(self, deps: dict[str, set[str]], nodes: list[str]) -> list[str]:
        """Find a cycle in the dependency graph for error reporting."""
        return _levels.find_cycle(deps, nodes)

    def validate(self) -> None:
        """
        Validate the compensation graph.

        Checks for:
            - Circular dependencies
            - Missing dependency references

        Raises:
            CircularDependencyError: If circular dependencies exist
            MissingDependencyError: If a step references non-existent dependency
        """
        self._validate_dependencies_exist()
        self._validate_no_cycles()

    def _validate_dependencies_exist(self) -> None:
        """Check all dependencies reference existing steps."""
        for step_id, node in self.nodes.items():
            for dep in node.depends_on:
                if dep not in self.nodes:
                    raise MissingDependencyError(step_id, dep)

    def _validate_no_cycles(self) -> None:
        """Check for circular dependencies via topological sort."""
        deps: dict[str, set[str]] = {
            step_id: set(node.depends_on) for step_id, node in self.nodes.items()
        }
        # Use shared topological sort (will raise if cycle found)
        self._topological_sort_levels(deps, list(self.nodes))
