"""Bodies of the webhook endpoints, shared by the FastAPI, Flask and Django integrations."""

from __future__ import annotations

from typing import Any


def missing_idempotency_key(source: str, payload: object) -> dict[str, Any] | None:
    """Body of the 400 answer when *payload* lacks a trigger's idempotency key, else None.

    Checked before the event is accepted, so the client learns at once that the field
    is missing instead of finding a failed event later.
    """
    from sagaz.core.triggers.registry import TriggerRegistry

    if not isinstance(payload, dict):
        return None
    for trigger in TriggerRegistry.get_triggers(source):
        key_name = trigger.metadata.idempotency_key
        if isinstance(key_name, str) and key_name and key_name not in payload:
            return {
                "status": "rejected",
                "source": source,
                "error": "missing_idempotency_key",
                "message": f"Required field '{key_name}' is missing from payload",
                "details": {
                    "saga": trigger.saga_class.__name__,
                    "required_field": key_name,
                    "payload_keys": list(payload),
                },
                "help": f"Include '{key_name}' in your request payload to ensure idempotent processing",
            }
    return None


def not_found_response(correlation_id: str, source: str) -> dict[str, Any]:
    """Body of the 404 answer for an unknown correlation id."""
    return {
        "correlation_id": correlation_id,
        "source": source,
        "status": "not_found",
        "message": "No webhook event found with this correlation ID",
    }


def _overall_status(record: dict[str, Any]) -> str:
    saga_statuses = record.get("saga_statuses") or {}
    saga_ids = record.get("saga_ids") or []
    status = str(record["status"])
    finished = [s for s in saga_statuses.values() if s in ("completed", "failed")]
    if status != "triggered" or not saga_ids or len(finished) < len(saga_ids):
        return status
    failed = finished.count("failed")
    if failed == len(saga_ids):
        return "failed"
    return "completed_with_failures" if failed else "completed"


def _status_message(status: str, saga_ids: list[str], saga_statuses: dict[str, str]) -> str:
    count = len(saga_ids)
    failed = sum(1 for s in saga_statuses.values() if s == "failed")
    messages = {
        "queued": "Event is queued for processing",
        "processing": "Event is currently being processed",
        "triggered": f"Event triggered {count} saga(s), waiting for completion",
        "completed": f"All {count} saga(s) completed successfully",
        "completed_with_failures": f"{failed} of {count} saga(s) failed",
        "failed": "Saga execution failed" if count == 1 else f"All {count} saga(s) failed",
    }
    return messages.get(status, "")


def build_status_response(
    record: dict[str, Any], correlation_id: str, source: str
) -> dict[str, Any]:
    """Body of the 200 answer of the status endpoint, from a webhook record."""
    overall = _overall_status(record)
    saga_ids = record.get("saga_ids") or []
    saga_statuses = record.get("saga_statuses") or {}
    body: dict[str, Any] = {
        "correlation_id": correlation_id,
        "source": source,
        "status": overall,
        "saga_ids": saga_ids,
    }
    if saga_statuses:
        body["saga_statuses"] = saga_statuses
    if "saga_errors" in record:
        body["saga_errors"] = record["saga_errors"]
    if "error" in record:
        body["error"] = record["error"]
    message = _status_message(overall, saga_ids, saga_statuses)
    if message:
        body["message"] = message
    return body
