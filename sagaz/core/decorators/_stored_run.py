"""What a stopped or resumed run left in storage, read back for ``resume_forward`` (#716).

A forward resume (docs/reference/saga-lifecycle.md, "Forward recovery: resume and
resolve") continues a run from its stored state. Each storage layout stores it its own
way, and :class:`StoredRun` is the one shape the engine rebuilds the run from:

- **The unified saga log** (``storage_layout = "unified"``, the authority when set): the
  ``saga_transaction`` row gives the status and the context, the activities give each
  step's outcome, and the lifecycle events give the stopped step, the steps a person
  skipped (every ``SagaResumed`` since the run started) and whether the last saga-level
  event is ``SagaResumed``.
- **The classic saga storage** (``SagaConfig.storage``): the record gives the status,
  the context and the step records (``completed``, ``failed``, ``skipped``); its
  ``metadata`` gives the stopped step, the steps a handler skipped and, while a resumed
  run goes on, the resume it continues.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sagaz.core.events import json_safe
from sagaz.core.storage.saga_log._model import TRANSACTION_MARKER

if TYPE_CHECKING:
    from sagaz.core.storage.interfaces import SagaStorage
    from sagaz.core.storage.saga_log import SagaLogStore
    from sagaz.core.storage.saga_log._model import Activity, LogEvent

#: The ``metadata`` keys of a classic record the engine writes (#716).
RESUMED, STOPPED, HANDLER_SKIPPED = "resumed", "forward_recovery", "handler_skipped"
#: The error type of a step its ``@forward_recovery`` handler skipped (``StepSkippedError``).
_HANDLER_SKIP = "StepSkippedError"


@dataclass
class StoredRun:
    """A run's stored state: what a forward resume continues from."""

    status: str
    context: dict[str, Any]
    records: list[dict[str, Any]] = field(default_factory=list)
    """The step records, as ``StepLedger.snapshot()`` gives them."""
    completed: set[str] = field(default_factory=set)
    skipped: set[str] = field(default_factory=set)
    """Steps a person skipped (``SagaResumed.skipped_steps``): they never run."""
    handler_skipped: set[str] = field(default_factory=set)
    """Steps their handler skipped (``RecoveryAction.SKIP``): failed, and passed over."""
    failed_step: str = ""
    resumed: dict[str, Any] | None = None
    """The resume a run interrupted after ``SagaResumed`` continues; None otherwise."""
    started_at: datetime | None = None


def _status(value: object) -> str:
    return str(getattr(value, "value", value))


def _time(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _first_time(records: list[dict[str, Any]]) -> datetime | None:
    times = [_time(r.get(k)) for r in records for k in ("started_at", "executed_at")]
    known = [t for t in times if t is not None]
    return min(known) if known else None


# -- the classic saga storage ------------------------------------------------------------


_TIMES = ("started_at", "executed_at", "compensated_at")


def _with_times(record: dict[str, Any]) -> dict[str, Any]:
    """*record* with its times as datetimes: some backends load them as ISO strings."""
    return {**record, **{k: _time(record[k]) for k in _TIMES if record.get(k) is not None}}


def _names(records: list[dict[str, Any]], status: str) -> set[str]:
    return {r["name"] for r in records if _status(r.get("status")) == status}


def _stopped_step(records: list[dict[str, Any]], metadata: dict[str, Any]) -> str:
    """The step the run stopped at: the metadata's, else the first failed step (older rows)."""
    stopped = (metadata.get(STOPPED) or {}).get("failed_step")
    if stopped:
        return str(stopped)
    skipped = set(metadata.get(HANDLER_SKIPPED) or [])
    failed = [r["name"] for r in records if _status(r.get("status")) == "failed"]
    return next((name for name in failed if name not in skipped), "")


def from_record(state: dict[str, Any]) -> StoredRun:
    """The run a classic record (``SagaStorage.load_saga_state``) stores."""
    records = [_with_times(r) for r in state.get("steps") or [] if r.get("name")]
    metadata = state.get("metadata") or {}
    status = _status(state.get("status"))
    resumed = metadata.get(RESUMED) if status == "executing" else None
    return StoredRun(
        status=status,
        context=dict(state.get("context") or {}),
        records=records,
        completed=_names(records, "completed"),
        skipped=_names(records, "skipped"),
        handler_skipped=set(metadata.get(HANDLER_SKIPPED) or []),
        failed_step=_stopped_step(records, metadata),
        resumed=dict(resumed) if isinstance(resumed, dict) else None,
        started_at=_first_time(records),
    )


async def load_record(storage: SagaStorage, saga_id: str) -> StoredRun | None:
    state = await storage.load_saga_state(saga_id)
    return None if state is None else from_record(dict(state))


# -- the unified saga log ----------------------------------------------------------------


def _saga_level(entry: LogEvent) -> bool:
    return not entry.event_type.startswith("Step")


def _this_run(events: list[LogEvent]) -> list[LogEvent]:
    """The lifecycle events since the run's last ``SagaStarted`` (a rerun starts anew)."""
    starts = [i for i, e in enumerate(events) if e.event_type == "SagaStarted"]
    return events[starts[-1] :] if starts else events


def _record_of(activity: Activity) -> dict[str, Any]:
    return {
        "name": activity.name,
        "status": activity.status,
        "error": activity.error,
        "started_at": activity.started_at,
        "executed_at": activity.ended_at,
        "compensated_at": None,
        "duration_ms": activity.duration_ms,
        "retry_count": max(activity.attempt - 1, 0),
    }


def _results_since_resume(events: list[LogEvent]) -> dict[str, Any]:
    """The step results recorded after the last ``SagaResumed``: not in the stored context."""
    resumes = [i for i, e in enumerate(events) if e.event_type == "SagaResumed"]
    merged: dict[str, Any] = {}
    for entry in events[resumes[-1] + 1 :] if resumes else []:
        result = entry.payload.get("step_result")
        if entry.event_type == "StepExecuted" and isinstance(result, dict):
            merged.update(result)
    return merged


def _failed_step(events: list[LogEvent]) -> str:
    for entry in reversed(events):
        if entry.event_type in ("SagaStoppedForRecovery", "SagaResumed"):
            return str(entry.payload.get("failed_step") or "")
    return ""


def _person_skipped(events: list[LogEvent]) -> set[str]:
    """The steps every ``SagaResumed`` of the run skipped."""
    resumes = [e for e in events if e.event_type == "SagaResumed"]
    return {str(step) for e in resumes for step in e.payload.get("skipped_steps") or []}


def _resume_under_way(status: str, events: list[LogEvent]) -> dict[str, Any] | None:
    """The last ``SagaResumed``, if the run is ``executing`` and it is its last saga event."""
    saga_events = [e for e in events if _saga_level(e)]
    if status != "executing" or not saga_events:
        return None
    last = saga_events[-1]
    return json_safe(dict(last.payload)) if last.event_type == "SagaResumed" else None


def _lifecycle(entries: list[LogEvent]) -> list[LogEvent]:
    return [e for e in entries if e.kind == "lifecycle"]


def _steps(activities: list[Activity]) -> list[Activity]:
    return [a for a in activities if a.name != TRANSACTION_MARKER]


def _activity_names(steps: list[Activity], status: str) -> set[str]:
    return {a.name for a in steps if a.status == status}


def _handler_skipped(steps: list[Activity]) -> set[str]:
    failed = [a for a in steps if a.status == "failed"]
    return {a.name for a in failed if (a.error or "").startswith(_HANDLER_SKIP)}


async def load_log(log: SagaLogStore, saga_id: str) -> StoredRun | None:
    """The run the unified saga log stores for *saga_id*, or None if it has none."""
    transaction = await log.get_transaction(saga_id)
    if transaction is None:
        return None
    events = _this_run(_lifecycle(await log.events(saga_id)))
    steps = _steps(await log.activities(saga_id))
    skipped = _person_skipped(events)
    resumed = _resume_under_way(transaction.status, events)
    context = dict(transaction.context or {})
    if resumed is not None:  # the results since the resume are not in the row yet
        context.update(_results_since_resume(events))
    records = [_record_of(a) for a in steps]
    records += [{"name": name, "status": "skipped"} for name in sorted(skipped)]
    return StoredRun(
        status=transaction.status,
        context=context,
        records=records,
        completed=_activity_names(steps, "completed"),
        skipped=skipped,
        handler_skipped=_handler_skipped(steps),
        failed_step=_failed_step(events),
        resumed=resumed,
        started_at=transaction.started_at,
    )


# -- a step chart to resume a compensation from (#971, 3.0) ------------------------------

#: The step chart sub-state of each step activity status the log stores.
_CHART_STATES = frozenset(
    {"executing", "completed", "failed", "compensated", "compensation_failed"}
)


def _run_context(initial: dict[str, Any], events: list[LogEvent]) -> dict[str, Any]:
    """The run's initial context with every step result it recorded."""
    context = dict(initial)
    for entry in events:
        if entry.event_type == "SagaStarted":
            context = {**dict(entry.payload.get("initial_context") or {}), **context}
        result = entry.payload.get("step_result")
        if entry.event_type == "StepExecuted" and isinstance(result, dict):
            context.update(result)
    return context


def _chart(status: str, steps: dict[str, Activity], step_names: list[str]) -> list[str]:
    """The running step chart configuration: *status* and each step's activity state."""
    from sagaz.core.execution.step_statechart import step_state_value

    configuration = ["active", "lifecycle", "steps", status]
    for name in step_names:
        found = steps.get(name)
        sub = found.status if found and found.status in _CHART_STATES else "pending"
        configuration += [step_state_value(name), step_state_value(name, sub)]
    return configuration


async def load_resumable_log(
    log: SagaLogStore, saga_id: str, step_names: list[str]
) -> dict[str, Any] | None:
    """What ``resume_compensation`` restores, rebuilt from the unified log.

    The keys of a classic record: ``context`` (the initial context and every step
    result of the run), ``steps`` (the step records) and ``configuration`` (the step
    chart: the transaction's status as its lifecycle, and each step's state from its
    activity, ``pending`` without one). A run that is not executing or compensating
    has nothing to resume: ``ValueError``.
    """
    transaction = await log.get_transaction(saga_id)
    if transaction is None:
        return None
    if transaction.status not in ("executing", "compensating"):
        ended = transaction.status in ("completed", "rolled_back", "failed", "partially_committed")
        why = f"already ended ({transaction.status})" if ended else f"is {transaction.status}"
        msg = f"nothing to resume: saga {saga_id} {why}"
        raise ValueError(msg)
    events = _this_run(_lifecycle(await log.events(saga_id)))
    steps = {a.name: a for a in _steps(await log.activities(saga_id))}
    return {
        "context": _run_context(transaction.context or {}, events),
        "steps": [_record_of(a) for a in steps.values()],
        "configuration": _chart(transaction.status, steps, step_names),
    }


def step_records(activities: list[Activity]) -> list[dict[str, Any]]:
    """The step records of a run's *activities*, as a classic record lists them."""
    return [_record_of(a) for a in _steps(activities)]
