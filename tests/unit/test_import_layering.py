"""Import layering of ``sagaz`` (#776) and import cycles through packages (#777).

``sagaz.core`` is the base layer: none of its modules may import ``sagaz.choreography``,
``sagaz.projections``, ``sagaz.observability`` or ``sagaz.storage``, at module level,
under ``TYPE_CHECKING`` or lazily in a function, except for the optional integrations
listed in ``ALLOWED``. And no module of ``sagaz`` may take part in a module-level import
cycle, counting ``from package import submodule`` as an import of the package too.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "sagaz"
CORE = ROOT / "core"
UPPER = ("sagaz.choreography", "sagaz.projections", "sagaz.observability", "sagaz.storage")

#: Upward imports ``sagaz.core`` keeps, by (module, imported module). Each one is lazy
#: (in a function) or under ``TYPE_CHECKING``, so ``sagaz.core`` imports without them.
ALLOWED = {
    # bus_from_url turns a URL into a transport; the transports, and their optional
    # drivers (redis, aiokafka, aio-pika), live in sagaz.choreography.buses.
    ("sagaz.core.regions._protocol", "sagaz.choreography.events"): "memory:// bus",
    ("sagaz.core.regions._protocol", "sagaz.choreography.buses.redis_streams"): "redis://",
    ("sagaz.core.regions._protocol", "sagaz.choreography.buses.kafka"): "kafka://",
    ("sagaz.core.regions._protocol", "sagaz.choreography.buses.rabbitmq"): "amqp://",
    # The listeners' defaults when no backend is passed: observability's tracer and
    # metrics (OpenTelemetry is optional), and the tracer type for the annotation.
    ("sagaz.core.listeners._tracing", "sagaz.observability.monitoring.tracing"): "tracer",
    ("sagaz.core.listeners._metrics", "sagaz.observability.monitoring.metrics"): "metrics",
    # to_mermaid() renders with observability's Mermaid generator.
    ("sagaz.core.decorators._visualization", "sagaz.observability.visualization.mermaid"): "",
    ("sagaz.core.saga._visualization", "sagaz.observability.visualization.mermaid"): "",
}


@dataclass(frozen=True)
class Imp:
    module: str  # the importing module
    target: str  # the imported module (or package)
    line: int
    runtime: bool  # executed when the module is imported (not lazy, not TYPE_CHECKING)


def module_name(path: Path) -> str:
    parts = list(path.relative_to(ROOT.parent).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _is_type_checking(node: ast.If) -> bool:
    return "TYPE_CHECKING" in ast.unparse(node.test)


def _targets(node: ast.Import | ast.ImportFrom, module: str, is_pkg: bool) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    base = node.module or ""
    if node.level:
        package = (module if is_pkg else module.rpartition(".")[0]).split(".")
        prefix = package[: len(package) - node.level + 1]
        base = ".".join([*prefix, *([node.module] if node.module else [])])
    # ``from base import name``: base runs, and name may be its submodule.
    return [base, *(f"{base}.{alias.name}" for alias in node.names)]


def imports(path: Path) -> list[Imp]:
    """Every import in *path*, marked as run at import time or not."""
    module, is_pkg = module_name(path), path.name == "__init__.py"
    found: list[Imp] = []

    def visit(node: ast.AST, runtime: bool) -> None:
        if isinstance(node, ast.Import | ast.ImportFrom):
            found.extend(
                Imp(module, t, node.lineno, runtime) for t in _targets(node, module, is_pkg)
            )
            return
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            runtime = False
        if isinstance(node, ast.If) and _is_type_checking(node):
            for child in node.body:
                visit(child, runtime=False)
            for child in node.orelse:
                visit(child, runtime)
            return
        for child in ast.iter_child_nodes(node):
            visit(child, runtime)

    visit(ast.parse(path.read_text(encoding="utf-8")), runtime=True)
    return found


def _upper(target: str) -> bool:
    return any(target == p or target.startswith(f"{p}.") for p in UPPER)


MODULES = {module_name(p): p for p in ROOT.rglob("*.py")}


def upward_imports() -> list[Imp]:
    return [
        i
        for path in CORE.rglob("*.py")
        for i in imports(path)
        if _upper(i.target) and i.target in MODULES
    ]


def test_core_does_not_import_the_packages_above_it():
    unexpected = [
        f"{i.module}:{i.line} imports {i.target}"
        for i in upward_imports()
        if (i.module, i.target) not in ALLOWED
    ]
    assert unexpected == [], "sagaz.core must not import " + ", ".join(UPPER)


def test_allowed_upward_imports_are_lazy_and_still_needed():
    found = upward_imports()
    assert [f"{i.module}:{i.line}" for i in found if i.runtime] == []
    stale = set(ALLOWED) - {(i.module, i.target) for i in found}
    assert stale == set(), "remove these from ALLOWED"


def _graph() -> dict[str, set[str]]:
    return {
        name: {i.target for i in imports(path) if i.runtime and i.target in MODULES} - {name}
        for name, path in MODULES.items()
    }


def _cycle_from(start: str, graph: dict[str, set[str]]) -> list[str] | None:
    """A path back to *start*, if there is one (depth-first)."""
    stack, seen = [(start, [start])], set()
    while stack:
        node, path = stack.pop()
        for nxt in graph[node]:
            if nxt == start:
                return [*path, start]
            if nxt not in seen:
                seen.add(nxt)
                stack.append((nxt, [*path, nxt]))
    return None


def test_no_module_level_import_cycles():
    graph = _graph()
    cycles = [c for m in sorted(graph) if (c := _cycle_from(m, graph))]
    assert cycles == [], " -> ".join(cycles[0]) if cycles else ""


#: A meta-path finder that refuses the packages above core, before ``sagaz.core`` loads.
_BLOCKED_CORE_IMPORT = """
import importlib, json, pathlib, sys, types
UPPER = {upper!r}
class Refused(ImportError):
    pass
class Block:
    def find_spec(self, name, path=None, target=None):
        if any(name == p or name.startswith(p + ".") for p in UPPER):
            raise Refused(name)
        return None
sys.meta_path.insert(0, Block())
root = pathlib.Path({root!r})
stub = types.ModuleType("sagaz")  # sagaz/__init__ imports choreography: skip it
stub.__path__ = [str(root)]
sys.modules["sagaz"] = stub
refused = {{}}
for path in sorted((root / "core").rglob("*.py")):
    parts = path.relative_to(root.parent).with_suffix("").parts
    name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
    try:
        importlib.import_module(name)
    except Refused as exc:
        refused[name] = str(exc)
    except ImportError:
        pass  # an optional driver that is not installed
print(json.dumps(refused))
"""


def test_core_imports_without_the_packages_above_it():
    code = _BLOCKED_CORE_IMPORT.format(upper=UPPER, root=str(ROOT))
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=300
    ).stdout
    assert json.loads(out.strip().splitlines()[-1]) == {}


@pytest.mark.parametrize(
    "leaf",
    [
        "sagaz.core.triggers.sources.cron",
        "sagaz.choreography._deadlines",
        "sagaz.visualization.gradio._app",
    ],
)
def test_cycle_leaf_imports_first_in_a_fresh_interpreter(leaf):
    result = subprocess.run(
        [sys.executable, "-c", f"import {leaf}"], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
