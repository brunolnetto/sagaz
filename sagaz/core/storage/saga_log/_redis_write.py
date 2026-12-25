"""The atomic write of the Redis saga log (ADR-041).

A write watches every key it reads (transactions, activities, event streams, event ids),
checks the batch, then queues all of its commands, the outbox messages included, in one
``MULTI``. If another client changed a watched key, nothing is written and the write is
tried again from the start: the outcome is the one the SQL stores give.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sagaz.core.storage.saga_log import _codec as codec
from sagaz.core.storage.saga_log import _redis_keys as rk
from sagaz.core.storage.saga_log._model import (
    TRANSACTION_MARKER,
    Activity,
    ConcurrencyError,
    LogEvent,
    LogWrite,
    OutboxMessage,
    Transaction,
)
from sagaz.core.storage.saga_log._suspension import claimed
from sagaz.core.tenant import tenant_scope

if TYPE_CHECKING:
    from sagaz.core.outbox.types import OutboxEvent
    from sagaz.core.storage.backends.redis.outbox import RedisOutboxStorage

COMPENSATED_MARKER = "compensated"
ENDED_MARKERS = frozenset({"completed", COMPENSATED_MARKER})
MAX_ATTEMPTS = 50


@dataclass
class _State:
    """What a write read under ``WATCH``."""

    transactions: dict[str, Transaction | None] = field(default_factory=dict)
    activities: dict[str, dict[str, Activity]] = field(default_factory=dict)
    lengths: dict[str, int] = field(default_factory=dict)


def touched(batch: LogWrite) -> set[str]:
    """Every transaction id *batch* reads or writes."""
    ids = {a.transaction_id for a in [*batch.activities, *batch.claims]}
    ids |= {e.transaction_id for e in batch.events}
    for record in (batch.transaction, batch.status, batch.deadline):
        if record is not None:
            ids.add(record.transaction_id)
    return ids


def watched(keys: rk.Keys, tenant: str, batch: LogWrite) -> list[str]:
    names = [keys.event_id(e.event_id) for e in batch.events]
    for tid in sorted(touched(batch)):
        names += [
            keys.transaction(tenant, tid),
            keys.activities(tenant, tid),
            keys.events(tenant, tid),
        ]
    return names


async def read_state(pipe: rk.Pipe, keys: rk.Keys, tenant: str, batch: LogWrite) -> _State:
    state = _State()
    for tid in touched(batch):
        raw = await pipe.get(keys.transaction(tenant, tid))
        state.transactions[tid] = None if raw is None else codec.to_transaction(rk.load(raw))
        rows = await pipe.hgetall(keys.activities(tenant, tid))
        state.activities[tid] = {
            rk.text(k) or "": codec.to_activity(rk.load(v)) for k, v in rows.items()
        }
        state.lengths[tid] = int(await pipe.llen(keys.events(tenant, tid)))
    return state


def _ended(state: _State, transaction_id: str, participant: str | None) -> bool:
    return any(
        a.participant == participant and a.name == TRANSACTION_MARKER and a.status in ENDED_MARKERS
        for a in state.activities.get(transaction_id, {}).values()
    )


def _check_version(state: _State, batch: LogWrite) -> None:
    if batch.status is None:
        return
    current = state.transactions.get(batch.status.transaction_id) or batch.transaction
    if current is None or current.version != batch.status.expected_version:
        found = None if current is None else current.version
        msg = (
            f"Transaction {batch.status.transaction_id} is at version {found}, "
            f"expected {batch.status.expected_version}"
        )
        raise ConcurrencyError(msg)


async def _check_event_ids(pipe: rk.Pipe, keys: rk.Keys, batch: LogWrite) -> None:
    ids = [e.event_id for e in batch.events]
    duplicated = len(set(ids)) != len(ids)
    if not duplicated and ids:
        duplicated = bool(await pipe.exists(*(keys.event_id(i) for i in ids)))
    if duplicated:
        msg = "Duplicate event_id in the saga log"
        raise ValueError(msg)


async def check(pipe: rk.Pipe, keys: rk.Keys, state: _State, batch: LogWrite) -> None:
    """Validate the whole batch before queueing anything (atomicity)."""
    _check_version(state, batch)
    for claim in batch.claims:
        if claim.activity_id in state.activities.get(claim.transaction_id, {}):
            raise claimed(claim)
    await _check_event_ids(pipe, keys, batch)
    batch.drop_guarded({t for t in batch.guarded_transactions() if _ended(state, t, batch.guard)})


def _new_status(state: _State, batch: LogWrite) -> Transaction | None:
    change = batch.status
    if change is None:
        return None
    current = state.transactions.get(change.transaction_id) or batch.transaction
    assert current is not None  # checked
    return replace(
        current,
        status=change.status,
        ended_at=None if change.opens else change.ended_at or current.ended_at,
        context=change.context if change.context is not None else current.context,
        version=current.version + 1,
        updated_at=datetime.now(UTC),
    )


def queue_transaction(
    pipe: rk.Pipe, keys: rk.Keys, tenant: str, state: _State, b: LogWrite
) -> None:
    t = b.transaction
    if t is not None and state.transactions.get(t.transaction_id) is None:
        pipe.set(keys.transaction(tenant, t.transaction_id), rk.dump_transaction(t, tenant))
        member = f"{tenant}{rk.SEP}{t.transaction_id}"
        pipe.zadd(keys.transactions, {member: t.started_at.timestamp()})
    updated = _new_status(state, b)
    if updated is not None:
        key = keys.transaction(tenant, updated.transaction_id)
        pipe.set(key, rk.dump_transaction(updated, tenant))


def queue_events(
    pipe: rk.Pipe, keys: rk.Keys, tenant: str, state: _State, batch: LogWrite
) -> list[LogEvent]:
    recorded_at = datetime.now(UTC)  # the store's clock (time-axes.md)
    stored = []
    for event in batch.events:
        state.lengths[event.transaction_id] += 1
        sequence = state.lengths[event.transaction_id]
        row = rk.dump_event(event, tenant, sequence, recorded_at)
        pipe.rpush(keys.events(tenant, event.transaction_id), row)
        pipe.rpush(keys.commits, row)
        pipe.set(keys.event_id(event.event_id), "1")
        stored.append(replace(event, tenant_id=tenant, sequence=sequence, recorded_at=recorded_at))
    return stored


def queue_activities(pipe: rk.Pipe, keys: rk.Keys, tenant: str, state: _State, b: LogWrite) -> None:
    for activity in [*b.claims, *b.activities]:
        bucket = state.activities.setdefault(activity.transaction_id, {})
        previous = bucket.get(activity.activity_id)
        if (
            previous is not None
            and activity.name == TRANSACTION_MARKER
            and previous.status == COMPENSATED_MARKER
        ):
            activity = replace(activity, status=COMPENSATED_MARKER)  # never back to completed
        bucket[activity.activity_id] = activity
        pipe.hset(
            keys.activities(tenant, activity.transaction_id),
            activity.activity_id,
            rk.dump_activity(activity, tenant),
        )


def queue_deadlines(pipe: rk.Pipe, keys: rk.Keys, tenant: str, batch: LogWrite) -> None:
    if batch.deadline is not None:
        d = replace(batch.deadline, claimed_until=None, suspended_at=None)
        key = keys.deadline(tenant, d.transaction_id, d.owner)
        pipe.set(key, rk.dump_deadline(d, tenant))
        pipe.zadd(keys.deadlines_due, {key: d.due_at.timestamp()})
    for transaction_id, owner in batch.clear_deadlines:
        key = keys.deadline(tenant, transaction_id, owner)
        pipe.delete(key)
        pipe.zrem(keys.deadlines_due, key)


def queue_tenants(pipe: rk.Pipe, keys: rk.Keys, tenant: str, batch: LogWrite) -> None:
    for tid in touched(batch):
        pipe.sadd(keys.tenants_of(tid), tenant)


def outbox_event(message: OutboxMessage, tenant: str) -> OutboxEvent:
    from sagaz.core.outbox.types import OutboxEvent

    return OutboxEvent(
        saga_id=message.transaction_id,
        aggregate_type=message.aggregate_type,
        aggregate_id=message.transaction_id,
        event_type=message.event_type,
        payload=json.loads(codec.dumps(message.payload)),
        headers={"log_event_id": message.log_event_id} if message.log_event_id else {},
        partition_key=message.partition_key,
        tenant_id=tenant,
    )


def queue_outbox(pipe: rk.Pipe, outbox: RedisOutboxStorage, tenant: str, batch: LogWrite) -> None:
    with tenant_scope(tenant):
        for message in batch.publish:
            outbox.queue_insert(pipe, outbox_event(message, tenant))
