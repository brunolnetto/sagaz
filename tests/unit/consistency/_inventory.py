"""What the code, the docs, the manifests and the dashboards declare (#943).

Static readers, no imports of sagaz modules and no network: the guards in this package
compare what one side declares with what the other side has.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "sagaz"
RESOURCES = PACKAGE / "deployment" / "resources"
CONFIGURATION_DOC = ROOT / "docs" / "reference" / "configuration.md"
METRICS_DOC = ROOT / "docs" / "reference" / "metrics.md"

_ENV_NAME = re.compile(r"`([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)`")


def python_files() -> Iterator[Path]:
    yield from sorted(PACKAGE.rglob("*.py"))


@cache
def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


# --- environment variables ---------------------------------------------------------


@dataclass(frozen=True)
class EnvReads:
    """The names the package can read: string constants, and ``f"PREFIX_{field.upper()}"``."""

    constants: frozenset[str]
    prefixed: frozenset[tuple[str, frozenset[str]]]  # (prefix, the module's constants)

    def reads(self, name: str) -> bool:
        if name in self.constants:
            return True
        return any(
            name.startswith(prefix) and name[len(prefix) :].lower() in fields
            for prefix, fields in self.prefixed
        )


@cache
def env_reads() -> EnvReads:
    constants: set[str] = set()
    prefixed: set[tuple[str, frozenset[str]]] = set()
    for path in python_files():
        tree = _tree(path)
        module = frozenset(
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        )
        constants |= module
        for node in ast.walk(tree):
            if isinstance(node, ast.JoinedStr) and node.values:
                head = node.values[0]
                if isinstance(head, ast.Constant) and re.fullmatch(r"[A-Z][A-Z0-9_]*_", head.value):
                    prefixed.add((head.value, module))
    return EnvReads(frozenset(constants), frozenset(prefixed))


def documented_env_vars() -> set[str]:
    """The first column of configuration.md's ``| Variable |`` tables, and its ConfigMap keys."""
    text = CONFIGURATION_DOC.read_text(encoding="utf-8")
    names: set[str] = set()
    header: str | None = None  # the first header cell of the table being read
    for line in text.splitlines():
        if not line.startswith("|"):
            header = None
            continue
        first = line.split("|")[1].strip()
        if header is None:
            header = first
        elif header == "Variable":
            names.update(_ENV_NAME.findall(first))
    for block in re.findall(r"```yaml\n(.*?)```", text, flags=re.DOTALL):
        names.update(_data_keys(block))
    return names


def _data_keys(text: str) -> set[str]:
    """The ``data:`` keys of every YAML document of ``text`` (a ConfigMap or an excerpt)."""
    keys: set[str] = set()
    for document in yaml.safe_load_all(text):
        if isinstance(document, dict) and isinstance(document.get("data"), dict):
            keys.update(k for k in document["data"] if re.fullmatch(r"[A-Z][A-Z0-9_]+", k))
    return keys


def _container_env(document: dict) -> set[str]:
    spec = document.get("spec", {}).get("template", {}).get("spec", {})
    names: set[str] = set()
    for container in spec.get("containers", []):
        if "sagaz" in str(container.get("image", "")):
            names.update(e["name"] for e in container.get("env", []))
    return names


def manifest_env_vars() -> dict[str, set[str]]:
    """Variables the shipped manifests give the sagaz worker, by file.

    The raw manifests' ConfigMaps and the env of the containers that run a sagaz image,
    and the chart's ConfigMap and Deployment templates (read as text: they are templated).
    """
    found: dict[str, set[str]] = {}
    for path in sorted((RESOURCES / "k8s" / "base").glob("*.yaml")):
        names: set[str] = set()
        for document in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if not isinstance(document, dict):
                continue
            if document.get("kind") == "ConfigMap":
                names |= _data_keys(yaml.safe_dump(document))
            names |= _container_env(document)
        found[str(path.relative_to(ROOT))] = names
    templates = RESOURCES / "charts" / "sagaz" / "templates"
    configmap = (templates / "configmap.yaml").read_text(encoding="utf-8")
    found[str((templates / "configmap.yaml").relative_to(ROOT))] = set(
        re.findall(r"^\s+([A-Z][A-Z0-9_]+):", configmap, flags=re.MULTILINE)
    )
    deployment = (templates / "deployment.yaml").read_text(encoding="utf-8")
    found[str((templates / "deployment.yaml").relative_to(ROOT))] = set(
        re.findall(r"- name: ([A-Z][A-Z0-9_]+)\s*$", deployment, flags=re.MULTILINE)
    )
    return found


# --- metrics -----------------------------------------------------------------------

_KINDS = {"Counter": "counter", "Gauge": "gauge", "Histogram": "histogram", "Summary": "summary"}
_FAMILIES = {
    "CounterMetricFamily": "counter",
    "GaugeMetricFamily": "gauge",
    "HistogramMetricFamily": "histogram",
    "SummaryMetricFamily": "summary",
}
#: ``PrometheusMetrics`` builds its names from this prefix (its default).
DEFAULT_PREFIX = "sagaz_saga"
_EMITTERS = {"inc", "dec", "set", "observe", "labels", "time", "set_function", "add_metric"}


@dataclass(frozen=True)
class Metric:
    name: str  # as exposed: a counter's name ends in _total
    kind: str
    labels: tuple[str, ...]
    binding: str | None  # the name it is assigned to; None when built where it is used
    path: Path
    collector: bool = False  # a *MetricFamily, built by a custom collector when collected


def _name_of(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _text(node: ast.expr | None) -> str | None:
    """A metric name: a string, or ``f"{prefix}_x"`` with PrometheusMetrics' default."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts = [v.value if isinstance(v, ast.Constant) else DEFAULT_PREFIX for v in node.values]
        return "".join(str(p) for p in parts)
    return None


def _labels(node: ast.expr | None, names: dict[str, ast.expr]) -> tuple[str, ...]:
    """Label names: a list or tuple of strings, a variable holding one, ``[*labels, "x"]``."""
    if isinstance(node, ast.Name) and node.id in names:
        return _labels(names[node.id], names)
    if not isinstance(node, ast.List | ast.Tuple):
        return ()
    labels: list[str] = []
    for element in node.elts:
        if isinstance(element, ast.Constant) and isinstance(element.value, str):
            labels.append(element.value)
        elif isinstance(element, ast.Starred):
            labels.extend(_labels(element.value, names))
    return tuple(labels)


def _list_variables(tree: ast.AST) -> dict[str, ast.expr]:
    """``name = [...]`` assignments of a module (label lists given as a variable)."""
    return {
        node.targets[0].id: node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.List | ast.Tuple)
    }


def _registration(
    call: ast.Call, names: dict[str, ast.expr]
) -> tuple[str, str, tuple[str, ...], bool] | None:
    """(name, kind, labels, is a collector's family) when ``call`` builds a metric."""
    func = _name_of(call.func)
    args = list(call.args)
    keywords = {k.arg: k.value for k in call.keywords}
    if func in ("renamed", "metric") and args and _name_of(args[0]) in _KINDS:
        kind = _KINDS[_name_of(args[0])]
        name = _text(args[1]) if len(args) > 1 else None
        if func == "metric" and name is not None:  # PrometheusMetrics' helper: a suffix
            name = f"{DEFAULT_PREFIX}_{name}"
        label_arg = args[4] if func == "renamed" and len(args) > 4 else None
        if func == "metric":
            label_arg = args[3] if len(args) > 3 else None
        labels = _labels(label_arg or keywords.get("labelnames"), names)
    elif func in _KINDS or func in _FAMILIES:
        kind = _KINDS.get(func) or _FAMILIES[func]
        name = _text(args[0]) if args else _text(keywords.get("name"))
        label_arg = args[2] if len(args) > 2 and func in _KINDS else None
        labels = _labels(label_arg or keywords.get("labelnames") or keywords.get("labels"), names)
    else:
        return None
    if name is None or not name.startswith("sagaz_"):
        return None
    if kind == "counter" and not name.endswith("_total"):
        name += "_total"
    return name, kind, labels, func in _FAMILIES


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _binding(call: ast.Call, parents: dict[ast.AST, ast.AST]) -> str | None:
    parent = parents.get(call)
    target: ast.expr | None = None
    if isinstance(parent, ast.Assign) and len(parent.targets) == 1:
        target = parent.targets[0]
    elif isinstance(parent, ast.AnnAssign):
        target = parent.target
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute):
        return target.attr
    return None


@cache
def registered_metrics() -> dict[str, Metric]:
    found: dict[str, Metric] = {}
    for path in python_files():
        tree = _tree(path)
        parents = _parents(tree)
        names = _list_variables(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and (reg := _registration(node, names)):
                name, kind, labels, collector = reg
                binding = _binding(node, parents)
                found[name] = Metric(name, kind, labels, binding, path, collector)
    return found


def _receivers(tree: ast.AST) -> Iterator[ast.expr]:
    """What each ``x.inc()``, ``x.labels(...)``, ``x.labels(...).set()``... is called on."""
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _EMITTERS
        ):
            receiver = node.func.value
            while isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Attribute):
                receiver = receiver.func.value  # counter.labels(...).inc(): counter
            yield receiver


def _emitting_helpers(tree: ast.AST) -> set[str]:
    """Functions that record on a metric given as their parameter (``_count(counter)``)."""
    helpers = set()
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            params = {a.arg for a in function.args.args}
            if any(isinstance(r, ast.Name) and r.id in params for r in _receivers(function)):
                helpers.add(function.name)
    return helpers


@cache
def emitted_bindings() -> frozenset[str]:
    """Names a metric is recorded through: ``X.inc()``, ``self._x.labels(...)``, or a
    helper of the same module that records on its argument, ``_count(X, ...)``."""
    names: set[str] = set()
    for path in python_files():
        tree = _tree(path)
        names.update(_name_of(receiver) for receiver in _receivers(tree))
        helpers = _emitting_helpers(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _name_of(node.func) in helpers:
                names.update(_name_of(arg) for arg in node.args)
    return frozenset(names)


def is_emitted(metric: Metric) -> bool:
    """Whether some code records a value on the metric.

    A custom collector builds its families when Prometheus collects, with their values:
    building one is emitting it.
    """
    if metric.collector:
        return True
    return metric.binding is not None and metric.binding in emitted_bindings()


_DOC_ROW = re.compile(r"^\| `(sagaz_\w+)` \| (\w+) \| ([^|]*) \|")


def documented_metrics() -> dict[str, tuple[str, ...]]:
    """Metrics in metrics.md's ``| Metric | Type | Labels |`` tables, with their labels.

    The analytics exporter's metrics, listed in prose with their labels on another
    page, come with no labels to compare.
    """
    found: dict[str, tuple[str, ...]] = {}
    text = METRICS_DOC.read_text(encoding="utf-8")
    in_table = False
    for line in text.splitlines():
        if line.startswith("| Metric | Type | Labels | Meaning |"):
            in_table = True
        elif not line.startswith("|"):
            in_table = False
        elif in_table and (row := _DOC_ROW.match(line)):
            found[row[1]] = tuple(re.findall(r"`(\w+)`", row[3]))
    analytics = text.split("## Analytics exporter", 1)[1].split("\n## ", 1)[0]
    for name in re.findall(r"`(sagaz_\w+)`", analytics):
        found.setdefault(name, ())
    return found


# --- dashboards ---------------------------------------------------------------------

_KEYWORDS = {
    "by",
    "without",
    "on",
    "ignoring",
    "group_left",
    "group_right",
    "bool",
    "and",
    "or",
    "unless",
    "offset",
    "inf",
    "nan",
}


@dataclass(frozen=True)
class Query:
    path: Path
    panel: str
    expr: str
    legend: str


def dashboards() -> list[Path]:
    """The shipped Grafana dashboards (JSON with panels)."""
    found = []
    for path in sorted(RESOURCES.rglob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and ("panels" in data or "dashboard" in data):
            found.append(path)
    return found


def _panels(node: object, title: str = "") -> Iterator[tuple[str, dict]]:
    if isinstance(node, dict):
        title = str(node.get("title", title))
        if "expr" in node:
            yield title, node
        for value in node.values():
            yield from _panels(value, title)
    elif isinstance(node, list):
        for value in node:
            yield from _panels(value, title)


def prometheus_queries(path: Path) -> list[Query]:
    """The PromQL queries of a dashboard (Loki targets are left out)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    queries = []
    for title, target in _panels(data):
        datasource = target.get("datasource")
        if isinstance(datasource, dict) and datasource.get("type") == "loki":
            continue
        queries.append(Query(path, title, str(target["expr"]), str(target.get("legendFormat", ""))))
    return queries


@dataclass(frozen=True)
class Selectors:
    metrics: set[str]
    matchers: set[tuple[str, str]]  # (metric, label) of a {label=...} on that metric
    grouping: set[str]  # labels of by (...) / without (...) / on (...)


def parse_promql(expr: str) -> Selectors:
    """The metrics and labels a PromQL expression references (enough for dashboards)."""
    text = re.sub(r'"(?:[^"\\]|\\.)*"', '""', expr)  # strings say nothing about names
    text = re.sub(r"\[[^\]]*\]", "", text)  # ranges: [5m], [$__interval]
    matchers: set[tuple[str, str]] = set()
    for metric, body in re.findall(r"([A-Za-z_:][\w:]*)\s*\{([^}]*)\}", text):
        for label in re.findall(r"([A-Za-z_]\w*)\s*(?:=~|!~|!=|=)", body):
            matchers.add((metric, label))
    text = re.sub(r"\{[^}]*\}", "", text)
    grouping: set[str] = set()
    for _, body in re.findall(r"\b(by|without|on|ignoring)\s*\(([^)]*)\)", text):
        grouping.update(x.strip() for x in body.split(",") if x.strip())
    text = re.sub(r"\b(by|without|on|ignoring)\s*\([^)]*\)", "", text)
    metrics = {
        token
        for token, call in re.findall(r"([A-Za-z_:][\w:]*)\s*(\(?)", text)
        if not call and token.lower() not in _KEYWORDS and not token.startswith("$")
    }
    metrics -= {t for t in metrics if re.fullmatch(r"\d.*", t)}
    return Selectors(metrics, matchers, grouping)
