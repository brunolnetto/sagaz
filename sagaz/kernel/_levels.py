"""Forward and compensation levels of a step graph, in declaration order (ADR-046, #1116).

A level is a list of steps that may run at the same time; levels run one after another.
Every level lists its steps in the order they were declared, never in the iteration order
of a set, which depends on ``PYTHONHASHSEED`` (#1113). The functions take step ids and
their dependencies as data, so the orchestrator's graph and the declarative ``Saga`` share
them.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence


class CycleError(ValueError):
    """The steps left when no remaining step is free of dependencies: a cycle among them."""

    def __init__(self, remaining: Sequence[str]) -> None:
        self.remaining = list(remaining)
        super().__init__(f"dependency cycle among {self.remaining}")


def levels(order: Sequence[str], deps: Mapping[str, Collection[str]]) -> list[list[str]]:
    """The levels of the steps in *order*, where ``deps[step]`` are the steps it waits on.

    A step waits for each of its dependencies to be placed in an earlier level; a step
    missing from *deps* waits on nothing. Raises :class:`CycleError` with the steps left
    when the remaining ones all wait on each other.
    """
    in_degree = {step: len(deps.get(step, ())) for step in order}
    remaining = list(order)
    result: list[list[str]] = []
    while remaining:
        level = [step for step in remaining if in_degree[step] == 0]
        if not level:
            raise CycleError(remaining)
        result.append(level)
        for step in level:
            remaining.remove(step)
            for other in remaining:
                if step in deps.get(other, ()):
                    in_degree[other] -= 1
    return result


def reverse_dependencies(
    steps: Sequence[str], depends_on: Mapping[str, Collection[str]]
) -> dict[str, set[str]]:
    """For each of *steps*, the steps among them that depend on it (compensate first)."""
    return {step: {other for other in steps if step in depends_on.get(other, ())} for step in steps}


def compensation_levels(
    order: Sequence[str],
    depends_on: Mapping[str, Collection[str]],
    executed: Collection[str],
) -> list[list[str]]:
    """The compensation levels of the *executed* steps among *order* (declaration order).

    The reverse of the forward order: if B depends on A, B's compensation runs before
    A's. Steps of *order* that did not execute are left out. Raises :class:`CycleError`.
    """
    done = set(executed)
    steps = [step for step in order if step in done]
    if not steps:
        return []
    return levels(steps, reverse_dependencies(steps, depends_on))


def find_cycle(deps: Mapping[str, Collection[str]], nodes: Sequence[str]) -> list[str]:
    """A cycle among *nodes* as a closed path ``[a, ..., a]``, for an error message.

    Dependencies outside *nodes* are skipped. Falls back to the first three nodes when
    no cycle is found.
    """
    visited: set[str] = set()
    path: list[str] = []

    def dfs(node: str) -> list[str] | None:
        if node in path:
            return [*path[path.index(node) :], node]
        if node in visited:
            return None
        visited.add(node)
        path.append(node)
        node_deps = deps.get(node, ())
        for dep in (n for n in nodes if n in node_deps):  # declaration order
            found = dfs(dep)
            if found:
                return found
        path.pop()
        return None

    for node in nodes:
        found = dfs(node)
        if found:
            return found
    return list(nodes[:3])
