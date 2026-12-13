"""What each invalid input sagaz still accepts is, and which issue refuses it (#660, #728).

``known_accepted.json`` measures what sagaz accepts. This file says, for every entry,
whether it is:

- ``invalid``: wrong input sagaz must refuse; ``issue`` is the sub-issue that does it;
- ``deferred``: wrong input that cannot be refused without a feature another issue
  delivers; ``issue`` is that issue;
- ``by-design``: input that looks wrong but is accepted on purpose. Such an entry does
  not belong in ``known_accepted.json``: it moves to :data:`BY_DESIGN`, and
  ``test_classification`` checks that sagaz keeps accepting it.

``python -m tests.unit.permissiveness.classification`` prints what is left per issue.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from pathlib import Path
from typing import Literal, NamedTuple

KNOWN = Path(__file__).with_name("known_accepted.json")


class Verdict(NamedTuple):
    kind: Literal["invalid", "deferred", "by-design"]
    issue: int
    reason: str


DEFINITIONS = 729  # saga definitions, decorators, steps and run() inputs
CONFIGURATION = 730  # configuration, environment, YAML, storage and other constructors
CHOREOGRAPHY = 731  # choreography: participants, engine, tracker, events, state
CLI = 732  # numeric command-line options

_NUMBER = "a negative or zero number where only positive ones mean anything"


def _invalid(issue: int, reason: str = _NUMBER) -> Verdict:
    return Verdict("invalid", issue, reason)


#: Every case of ``cases.py`` that sagaz accepts today.
CASES: dict[str, Verdict] = {
    # Saga definitions, decorators, steps and run() inputs (#729)
    '@action("") with an empty step name': _invalid(DEFINITIONS, "a step with no name"),
    "@action(timeout_seconds=-1, max_retries=-2)": _invalid(DEFINITIONS),
    '@forward_recovery("chrage") for a step that does not exist': _invalid(
        DEFINITIONS, "the handler is never used"
    ),
    "a step returns a list, not a dict": _invalid(
        DEFINITIONS, "the result is dropped: later steps do not get it"
    ),
    'a step returns {"saga_id": ..., "tenant_id": ...}': _invalid(
        DEFINITIONS, "overwrites the run's own saga id and tenant"
    ),
    'add_step("a", "not callable")': _invalid(DEFINITIONS, "fails only when the step runs"),
    'add_step(depends_on="reserve")': _invalid(
        DEFINITIONS, "a string iterated as a list: dependencies match by substring"
    ),
    'class attribute deadline = "soon"': _invalid(DEFINITIONS, "fails only at run()"),
    'class attribute retry_backoff_base = "fast"': _invalid(
        DEFINITIONS, "fails only inside the first retry"
    ),
    'depends_on=["reserv"] is accepted when the saga is created': _invalid(
        DEFINITIONS, "an unknown step fails only at run()"
    ),
    'run({}, saga_id="")': _invalid(
        DEFINITIONS, "a new id is generated: the caller thinks the run is idempotent"
    ),
    "run({}, saga_id=12345)": _invalid(DEFINITIONS, "storage keys of mixed types"),
    # Configuration, environment, YAML, storages and other constructors (#730)
    "ChaosMonkey(failure_rate=5)": _invalid(CONFIGURATION, "a probability outside 0-1"),
    "ChaosMonkey(timeout_probability=-1)": _invalid(CONFIGURATION, "a probability outside 0-1"),
    "FailFastWithGraceStrategy(grace_period=-1)": _invalid(CONFIGURATION),
    "Listeners(timeout=-1)": _invalid(CONFIGURATION),
    "OutboxConfig(batch_size=0)": _invalid(CONFIGURATION, "the worker claims nothing, forever"),
    "OutboxConfig(max_retries=-1)": _invalid(
        CONFIGURATION, "events go straight to the dead letter"
    ),
    "OutboxConfig(poll_interval_seconds=0)": _invalid(CONFIGURATION, "a busy loop"),
    "PostgreSQLSagaStorage(url, pool_max_size=-1)": _invalid(CONFIGURATION),
    "PostgreSQLSagaStorage(url, pool_min_size=10, pool_max_size=1)": _invalid(
        CONFIGURATION, "fails only when the pool opens"
    ),
    "RedisSagaStorage(url, default_ttl=-1)": _invalid(
        CONFIGURATION, "records expire as they are written"
    ),
    "ReplayConfig(retention_days=-30)": _invalid(CONFIGURATION),
    'ReplayConfig(snapshot_strategy="before_each_setp")': _invalid(
        CONFIGURATION, "a misspelled choice turns snapshots off"
    ),
    "SAGAZ_DEFAULT_TIMEOUT=abc and SAGAZ_METRICS_ENABLED=maybe": _invalid(
        CONFIGURATION, "invalid environment values fall back to the default"
    ),
    'SQLiteSagaStorage("") with an empty path': _invalid(CONFIGURATION, "no database file"),
    "SagaConfig(failure_strategy=42)": _invalid(CONFIGURATION, "falls back to the default"),
    'SagaConfig(replay_config={"enable_snapshots": True}) with a dict': _invalid(
        CONFIGURATION, "the setting is ignored"
    ),
    'SagaConfig(storage="postgresql://...") with a URL, not a storage': _invalid(
        CONFIGURATION, "fails only at the first save"
    ),
    'SagaConfig(storage_layout="unifed")': _invalid(
        CONFIGURATION, "a misspelled choice: the unified log is off"
    ),
    'SagaConfig(storage_strategy="event-sourced")': _invalid(
        CONFIGURATION, "a misspelled choice: sagas are not event sourced"
    ),
    "SagaConfig(tenant_registry={})": _invalid(CONFIGURATION, "fails when a tenant is read"),
    'TenantContext("acme", quotas={...}) with a dict': _invalid(
        CONFIGURATION, "fails when a quota is read"
    ),
    "TenantQuotas(max_retries=True)": _invalid(CONFIGURATION, "a boolean read as 1"),
    "sagaz.yaml with misspelled keys": _invalid(CONFIGURATION, "the setting is not applied"),
    "snapshots enabled without a snapshot storage": _invalid(
        CONFIGURATION, "a warning per step, and no snapshots"
    ),
    "storage.list_sagas(limit=-1)": _invalid(CONFIGURATION, "backend-dependent: all or nothing"),
    # Choreography (#731)
    'ChoreographedSaga(name="")': _invalid(CHOREOGRAPHY, "silently becomes the class name"),
    'ChoreographyEngine(completion_events="order.completed")': _invalid(
        CHOREOGRAPHY, "a string iterated as a list: no transaction ever completes"
    ),
    "ChoreographyEngine(deadline_lease=-1)": _invalid(CHOREOGRAPHY),
    "ChoreographyEngine(deadline_poll_interval=-1)": _invalid(CHOREOGRAPHY, "a busy loop"),
    "ChoreographyEngine(default_max_retries=-1)": _invalid(CHOREOGRAPHY),
    "ChoreographyEngine(default_timeout=-1)": _invalid(CHOREOGRAPHY),
    "ChoreographyEngine(default_timeout=0)": _invalid(
        CHOREOGRAPHY, "every attempt times out at once"
    ),
    "ChoreographyEngine(delivery_lease=-1)": _invalid(
        CHOREOGRAPHY, "a delivery is never reserved: duplicates are handled"
    ),
    "ChoreographyEngine(listener_timeout=-1)": _invalid(CHOREOGRAPHY),
    "ChoreographyEngine(relay_interval=-1)": _invalid(CHOREOGRAPHY, "a busy loop"),
    "ChoreographyEngine(retry_backoff_base=-1)": _invalid(CHOREOGRAPHY),
    'ChoreographyTracker(completion_events="order.completed")': _invalid(
        CHOREOGRAPHY, "a string iterated as a list: never reports completed"
    ),
    "ChoreographyTracker(listener_timeout=-1)": _invalid(CHOREOGRAPHY),
    "ChoreographyTracker(stall_after=-10)": _invalid(
        CHOREOGRAPHY, "every transaction is reported stalled"
    ),
    'Event("") with an empty type': _invalid(CHOREOGRAPHY, "an event with no type"),
    'Event("x", data="not a dict")': _invalid(CHOREOGRAPHY, "fails in a handler or serializer"),
    'Event("x", tenant_id="Not Valid!")': _invalid(
        CHOREOGRAPHY, "a tenant id the rest of sagaz refuses"
    ),
    "InMemoryParticipantState(max_deliveries=-1)": _invalid(
        CHOREOGRAPHY, "nothing is remembered: no deduplication"
    ),
    "InMemoryParticipantState(max_transactions=-1)": _invalid(CHOREOGRAPHY),
    'begin("order.created", deadline=-5)': _invalid(
        CHOREOGRAPHY, "the transaction is compensated at once"
    ),
    'participant.on("", handler) with an empty event type': _invalid(
        CHOREOGRAPHY, "a handler for no event"
    ),
    'participant.on("x", "not callable")': _invalid(
        CHOREOGRAPHY, "fails only when the event arrives"
    ),
    'participant.on("x", handler, emits="stock.reserved")': _invalid(
        CHOREOGRAPHY, "a string iterated as a list"
    ),
    'begin("order.craeted") for an event type nobody handles': Verdict(
        "deferred",
        626,
        "handlers may live in other services: the engine can tell an unknown event type "
        "only once a choreography's protocol is declared",
    ),
}

#: Configuration fields, by ``Class.field``: every invalid value of the field.
FIELDS: dict[str, Verdict] = {
    **{
        f"{cls}.{field}": _invalid(CONFIGURATION)
        for cls, fields in {
            "BrokerConfig": (
                "connection_timeout_seconds",
                "publish_timeout_seconds",
                "retry_backoff_seconds",
                "retry_count",
            ),
            "ComplianceConfig": ("retention_days",),
            "KafkaBrokerConfig": (
                "connection_timeout_seconds",
                "linger_ms",
                "max_batch_size",
                "publish_timeout_seconds",
                "request_timeout_ms",
                "retry_backoff_seconds",
                "retry_count",
            ),
            "OutboxConfig": (
                "archive_after_days",
                "batch_size",
                "cdc_sweep_interval_seconds",
                "cdc_sweep_min_age_seconds",
                "claim_timeout_seconds",
                "max_retries",
                "optimistic_timeout_ms",
                "poll_interval_seconds",
            ),
            "RabbitMQBrokerConfig": (
                "connection_timeout",
                "connection_timeout_seconds",
                "prefetch_count",
                "publish_timeout_seconds",
                "retry_backoff_seconds",
                "retry_count",
            ),
            "RedisBrokerConfig": (
                "block_timeout_ms",
                "connection_timeout_seconds",
                "max_stream_length",
                "publish_timeout_seconds",
                "retry_backoff_seconds",
                "retry_count",
            ),
            "ReplayConfig": ("compression", "max_snapshots_per_saga", "retention_days"),
            "SagaConfig": (
                "default_max_retries",
                "default_timeout",
                "failure_grace_period",
                "failure_strategy",
                "listener_timeout",
                "snapshot_threshold",
                "storage_layout",
                "storage_strategy",
            ),
            "TenantQuotas": ("max_concurrent_sagas", "max_retries", "max_step_duration_seconds"),
            "TransferConfig": ("batch_size", "max_retries", "retry_delay_seconds"),
        }.items()
        for field in fields
    },
    # The choreography's own settings
    **{
        f"{cls}.{field}": _invalid(CHOREOGRAPHY)
        for cls, fields in {
            "RetryDefaults": (
                "delivery_lease",
                "max_retries",
                "retry_backoff_base",
                "timeout_seconds",
            ),
            "RedisStreamsBusConfig": ("block_timeout_ms", "max_stream_length", "read_count"),
        }.items()
        for field in fields
    },
}

#: Inputs accepted on purpose, each with its reason. None yet: every entry of the
#: inventory was found to be wrong input (or deferred).
BY_DESIGN: dict[str, str] = {}


def verdict(kind: str, entry: str) -> Verdict | None:
    """The verdict for one entry of ``known_accepted.json``."""
    if kind == "cases":
        return CASES.get(entry)
    if kind == "configuration_fields":
        return FIELDS.get(entry.split("=", 1)[0])
    if kind == "cli_options":
        return _invalid(CLI, "a numeric option with no range")
    return None


def remaining() -> Counter[int]:
    """How many known entries each issue still has to refuse."""
    known = json.loads(KNOWN.read_text())
    left: Counter[int] = Counter()
    for kind, entries in known.items():
        for entry in entries:
            found = verdict(kind, entry)
            if found is not None:
                left[found.issue] += 1
    return left


if __name__ == "__main__":
    for issue, count in sorted(remaining().items()):
        sys.stdout.write(f"#{issue}: {count}\n")
