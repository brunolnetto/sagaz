"""Every setting of a configuration dataclass is read by something (#955, #962).

A field counts as read when ``.field`` is loaded, or ``getattr(x, "field")`` called,
somewhere in the package outside the ``__post_init__`` of its own class (which only validates it). A field nothing reads is a
setting that is validated and then ignored, as ``ReplayConfig.compression`` was.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.unit.consistency._inventory import PACKAGE, _tree, python_files

#: The packages whose ``*Config`` and ``*Settings`` dataclasses are checked: all of sagaz.
SCOPE = (PACKAGE,)

#: ``Class.field`` nothing reads, with the reason.
UNREAD = {
    "SagaConfig.saga_log": "read by name: setting('saga_log') in storage/event_store/recorder.py",
    "ReplayConfig.compression": "deprecated and ignored until its removal in 3.0 (#955)",
    "OutboxConfig.archive_after_days": "deprecated and ignored until its removal in 3.0 (#962)",
    # ConnectionConfig configures the abstract ConnectionManager, an extension point:
    # the subclass that opens the connection or pool reads these; sagaz ships none.
    "ConnectionConfig.min_size": "read by a pooled ConnectionManager subclass (#962)",
    "ConnectionConfig.max_size": "read by a pooled ConnectionManager subclass (#962)",
    "ConnectionConfig.options": "read by a ConnectionManager subclass's _create_connection (#962)",
}


def _is_dataclass(node: ast.ClassDef) -> bool:
    for decorator in node.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
        if name == "dataclass":
            return True
    return False


def _settings() -> dict[str, tuple[Path, ast.ClassDef, list[str]]]:
    """``Class.field`` of the public fields of the config dataclasses in SCOPE."""
    found: dict[str, tuple[Path, ast.ClassDef, list[str]]] = {}
    for path in python_files():
        if not any(path.is_relative_to(scope) for scope in SCOPE):
            continue
        for node in ast.walk(_tree(path)):
            if not (isinstance(node, ast.ClassDef) and _is_dataclass(node)):
                continue
            if not node.name.endswith(("Config", "Settings")):
                continue
            fields = [
                s.target.id
                for s in node.body
                if isinstance(s, ast.AnnAssign)
                and isinstance(s.target, ast.Name)
                and not s.target.id.startswith("_")  # internal state, not a setting
            ]
            found[node.name] = (path, node, fields)
    return found


def _reads(skip: set[int]) -> set[str]:
    names: set[str] = set()
    for path in python_files():
        for node in ast.walk(_tree(path)):
            if id(node) in skip:
                continue
            if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
                names.add(node.attr)
            elif name := _getattr_name(node):
                names.add(name)
    return names


def _getattr_name(node: ast.AST) -> str | None:
    """``name`` of ``getattr(obj, "name", ...)``, a read of it."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)):
        return None
    if node.func.id != "getattr" or len(node.args) < 2:
        return None
    name = node.args[1]
    return name.value if isinstance(name, ast.Constant) and isinstance(name.value, str) else None


def _validation_nodes(classes: dict[str, tuple[Path, ast.ClassDef, list[str]]]) -> set[int]:
    """The nodes of each checked class's ``__post_init__``."""
    skip: set[int] = set()
    for _, node, _ in classes.values():
        for method in node.body:
            if isinstance(method, ast.FunctionDef) and method.name == "__post_init__":
                skip |= {id(n) for n in ast.walk(method)}
    return skip


def test_the_scan_finds_the_config_classes() -> None:
    classes = _settings()
    assert {"SagaConfig", "ReplayConfig", "OutboxConfig", "RedisBrokerConfig"} <= set(classes)
    assert {"KafkaEventBusConfig", "TransferConfig", "WorkerProcessSettings"} <= set(classes)
    assert "compression" in classes["ReplayConfig"][2]


def test_every_config_field_is_read() -> None:
    classes = _settings()
    reads = _reads(_validation_nodes(classes))
    unread = sorted(
        f"{name}.{field}"
        for name, (_, _, fields) in classes.items()
        for field in fields
        if field not in reads and f"{name}.{field}" not in UNREAD
    )
    assert unread == [], (
        "these settings are validated but nothing reads them: use them, deprecate them, "
        "or add them to UNREAD with the reason"
    )


def test_the_allow_list_has_no_stale_entry() -> None:
    classes = _settings()
    reads = _reads(_validation_nodes(classes))
    stale = sorted(
        entry
        for entry in UNREAD
        if (cls := entry.split(".")[0]) not in classes
        or entry.split(".")[1] not in classes[cls][2]
        or entry.split(".")[1] in reads
    )
    assert stale == [], "read now, or gone: remove them from UNREAD"
