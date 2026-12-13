"""What a run's context accepts from a step and what a run returns of it."""

from __future__ import annotations

from typing import Any

#: Context keys a run owns: a step may return them only unchanged.
_RUN_KEYS = ("saga_id", "tenant_id")


def result_problem(result: object, context: dict[str, object]) -> str | None:
    """Why a step's return value cannot be merged into the context, or None (#729)."""
    if result is None:
        return None
    if not isinstance(result, dict):
        kind = type(result).__name__
        return f"returned a {kind}: a step returns a dict (merged into the context) or None"
    changed = [k for k in _RUN_KEYS if k in result and result[k] != context.get(k, result[k])]
    if changed:
        return f"returned {changed}: they belong to the run and cannot be replaced"
    return None


_INTERNAL_SUFFIXES = ("_completed", "_compensated", "_compensation_error")


def public_context(context: dict[str, Any]) -> dict[str, Any]:
    """The context a run returns: without the engine's ``__<step>_completed`` markers (#538)."""
    return {
        key: value
        for key, value in context.items()
        if not (key.startswith("__") and key.endswith(_INTERNAL_SUFFIXES))
    }
