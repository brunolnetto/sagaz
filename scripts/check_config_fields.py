"""Fail on a configuration setting that nothing reads (#955, #962, #964).

Every public field of a ``*Config`` or ``*Settings`` dataclass in the package must be
read somewhere: a field that is validated and then ignored is a setting that does
nothing, as ``ReplayConfig.compression`` was.

A read is ``obj.field`` or ``getattr(obj, "field")``, outside the class's own
``__post_init__`` (which only validates it) and outside an assignment target. mypy's
inferred types say what ``obj`` is, and the read counts for a class when ``obj`` is that
class (or a subclass, or a union holding it), or when its type is unknown (``Any``,
``object`` or a protocol the class may satisfy). A
read through an object of another known type does not count: ``event.retry_count`` on
an ``OutboxEvent`` is not a read of ``BrokerConfig.retry_count`` (#964).

It type-checks the whole package, so it runs once in the Lint job, not with the tests.

    python scripts/check_config_fields.py
"""

from __future__ import annotations

import ast
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from mypy import build
from mypy.find_sources import create_source_list
from mypy.nodes import Expression, MemberExpr, NameExpr
from mypy.options import Options
from mypy.types import AnyType, Instance, NoneType, Type, TypeType, UnionType, get_proper_type

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "sagaz"

#: ``Class.field`` nothing reads, with the reason.
UNREAD = {
    "SagaConfig.saga_log": "read by name: setting('saga_log') in storage/event_store/recorder.py",
    "SagaConfig.event_store": "read by name: setting('event_store') in event_store/recorder.py",
    "SagaConfig.participant": "read by name: setting('participant') in event_store/recorder.py",
    "ComplianceConfig.retention_days": "deprecated and ignored until its removal in 3.0 (#964)",
    "ReplayConfig.compression": "deprecated and ignored until its removal in 3.0 (#955)",
    "OutboxConfig.archive_after_days": "deprecated and ignored until its removal in 3.0 (#962)",
    # ConnectionConfig configures the abstract ConnectionManager, an extension point:
    # the subclass that opens the connection or pool reads these; sagaz ships none.
    "ConnectionConfig.min_size": "read by a pooled ConnectionManager subclass (#962)",
    "ConnectionConfig.max_size": "read by a pooled ConnectionManager subclass (#962)",
    "ConnectionConfig.options": "read by a ConnectionManager subclass's _create_connection (#962)",
}

UNKNOWN = "?"  # what a read through an object whose type mypy does not know counts for

#: Where an expression is, and its text: line, column, end line, end column, ``a.b.c``.
Span = tuple[int, int, int | None, int | None, str]


@dataclass
class Scan:
    """The config classes' fields, and which classes each field name is read through."""

    fields: dict[str, list[str]] = field(default_factory=dict)  # class name -> its fields
    reads: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))

    def read(self, cls: str, name: str) -> bool:
        return bool(self.reads[name] & {cls, UNKNOWN})

    def unread(self) -> list[str]:
        return sorted(
            f"{cls}.{name}"
            for cls, names in self.fields.items()
            for name in names
            if not self.read(cls, name)
        )


# --- what the source says: the config classes, and which attributes are read -------


def _is_config(node: ast.ClassDef) -> bool:
    if not node.name.endswith(("Config", "Settings")):
        return False
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
        if name == "dataclass":
            return True
    return False


def _own_fields(node: ast.ClassDef) -> list[str]:
    """The public fields declared in the class body (not internal state)."""
    return [
        s.target.id
        for s in node.body
        if isinstance(s, ast.AnnAssign)
        and isinstance(s.target, ast.Name)
        and not s.target.id.startswith("_")
    ]


def _span(node: ast.expr) -> Span | None:
    text = _ast_text(node)
    if text is None:
        return None  # a call, a subscript...: its type is not looked up
    return (node.lineno, node.col_offset, node.end_lineno, node.end_col_offset, text)


def _ast_text(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        inner = _ast_text(node.value)
        return None if inner is None else f"{inner}.{node.attr}"
    return None


@dataclass
class _Source:
    """One module's config classes, and the reads it makes: name and what it is read on."""

    configs: list[ast.ClassDef] = field(default_factory=list)
    reads: list[tuple[str, Span | None]] = field(default_factory=list)


def _source(tree: ast.Module) -> _Source:
    found = _Source()
    skipped: set[int] = set()  # the nodes of config classes' __post_init__: they validate
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and _is_config(node):
            found.configs.append(node)
            for method in node.body:
                if isinstance(method, ast.FunctionDef) and method.name == "__post_init__":
                    skipped |= {id(n) for n in ast.walk(method)}
    for node in ast.walk(tree):
        if id(node) in skipped:
            continue
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            found.reads.append((node.attr, _span(node.value)))
        elif name := _getattr_name(node):
            assert isinstance(node, ast.Call)
            found.reads.append((name, _span(node.args[0])))
    return found


def _getattr_name(node: ast.AST) -> str | None:
    """``name`` of ``getattr(obj, "name", ...)``, a read of it."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
        return None
    if node.func.id != "getattr" or len(node.args) < 2:
        return None
    name = node.args[1]
    return name.value if isinstance(name, ast.Constant) and isinstance(name.value, str) else None


# --- what mypy says: the type of what each attribute is read on ---------------------


def _classes(typ: Type | None) -> set[str]:
    """The class names *typ* can be, with their bases; ``{UNKNOWN}`` if unknown."""
    proper = get_proper_type(typ)
    if proper is None or isinstance(proper, AnyType):
        return {UNKNOWN}
    if isinstance(proper, TypeType):
        return _classes(proper.item)
    if isinstance(proper, Instance):
        if proper.type.fullname == "builtins.object" or proper.type.is_protocol:
            return {UNKNOWN}  # anything, or anything with these attributes
        return {info.name for info in proper.type.mro}
    if isinstance(proper, UnionType):
        found: set[str] = set()
        for item in proper.items:
            if not isinstance(get_proper_type(item), NoneType):
                found |= _classes(item)
        return found
    return set()  # a callable, a tuple, a literal...: a known type that is no config class


def _mypy_text(node: Expression) -> str | None:
    if isinstance(node, NameExpr):
        return node.name
    if isinstance(node, MemberExpr):
        inner = _mypy_text(node.expr)
        return None if inner is None else f"{inner}.{node.name}"
    return None


def _typed(types: dict[Expression, Type]) -> dict[Span, set[str]]:
    """Each name or attribute expression's span and text, and the classes it can be.

    mypy's map holds every module's expressions, and its nodes do not say their file.
    Two at the same place with the same text in two files share an entry: the union of
    their classes. That can only count a read for one class more, never for one less.
    """
    typed: dict[Span, set[str]] = defaultdict(set)
    for node, typ in types.items():
        text = _mypy_text(node)
        if text is not None:
            typed[(node.line, node.column, node.end_line, node.end_column, text)] |= _classes(typ)
    return typed


def scan(root: Path = ROOT, package: str = PACKAGE) -> Scan:
    """Type-check *package* under *root*, then collect its config fields and their reads.

    A read is located by the span of what it is read on: mypy parses with the ``ast``
    module, so both give the same lines and columns. What mypy has no type for counts
    as unknown.
    """
    options = Options()
    options.export_types = True  # keep each module's type map
    options.incremental = False
    options.ignore_missing_imports = True
    options.follow_imports = "silent"
    options.preserve_asts = True
    result = build.build(create_source_list([str(root / package)], options), options)
    found = Scan()
    typed = _typed(result.types)
    for name, tree in sorted(result.files.items()):
        if not (name == package or name.startswith(f"{package}.")):
            continue
        if not tree.path.endswith(".py"):
            continue  # a namespace package: a directory with no code
        source = _source(ast.parse(Path(tree.path).read_text(encoding="utf-8")))
        for config in source.configs:
            found.fields[config.name] = _own_fields(config)
        for attribute, span in source.reads:
            known = typed.get(span) if span is not None else None
            found.reads[attribute] |= known or {UNKNOWN}
    return found


def problems(found: Scan, unread_allowed: dict[str, str]) -> list[str]:
    messages = [
        f"{entry}: validated, but nothing reads it: use it, deprecate it, or add it to "
        "UNREAD in scripts/check_config_fields.py with the reason"
        for entry in found.unread()
        if entry not in unread_allowed
    ]
    for entry in sorted(unread_allowed):
        cls, _, name = entry.partition(".")
        if name not in found.fields.get(cls, []):
            messages.append(f"{entry}: in UNREAD, but there is no such field: remove it")
        elif found.read(cls, name):
            messages.append(f"{entry}: in UNREAD, but it is read now: remove it")
    return messages


def main() -> int:
    found = scan()
    messages = problems(found, UNREAD)
    for message in messages:
        print(message)
    if messages:
        return 1
    total = sum(len(names) for names in found.fields.values())
    print(f"✓ the {total} fields of {len(found.fields)} config classes are each read")
    return 0


if __name__ == "__main__":
    sys.exit(main())
