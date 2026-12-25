"""Key names and record encoding of the Redis saga log (ADR-041, decision of 2026-12-23).

Every key carries the hash tag ``{<prefix>}``, so all of them hash to one slot: a write
is one ``MULTI`` on a standalone server and on a cluster alike. Records are stored as
JSON objects with the columns of the SQL stores, and read back with ``_codec``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any, TypeAlias

from sagaz.core.storage.saga_log import _codec as codec
from sagaz.core.storage.saga_log._model import (
    Activity,
    Deadline,
    LogEvent,
    Participant,
    Snapshot,
    Transaction,
)

#: A ``redis.asyncio`` client and its pipeline. redis-py types its commands as returning
#: either a value or an awaitable of one, which mypy cannot narrow, so these stay loose.
Client: TypeAlias = Any
Pipe: TypeAlias = Any

SEP = "\x1f"  # between the parts of a hash field or a set member


def iso(value: object) -> object:
    return value.astimezone(UTC).isoformat() if isinstance(value, datetime) else value


def text(value: bytes | str | None) -> str | None:
    return value.decode() if isinstance(value, bytes) else value


def _dump(columns: tuple[str, ...], values: list[Any]) -> str:
    return json.dumps({c: iso(v) for c, v in zip(columns, values, strict=True)})


def dump_transaction(t: Transaction, tenant: str) -> str:
    return _dump(codec.TRANSACTION_COLUMNS, codec.transaction_values(t, tenant))


def dump_activity(a: Activity, tenant: str) -> str:
    return _dump(codec.ACTIVITY_COLUMNS, codec.activity_values(a, tenant))


def dump_event(e: LogEvent, tenant: str, sequence: int, recorded_at: datetime) -> str:
    columns = (*codec.EVENT_COLUMNS, codec.RECORDED_AT)
    return _dump(columns, [*codec.event_values(e, tenant, sequence), recorded_at])


def dump_deadline(d: Deadline, tenant: str) -> str:
    return json.dumps(
        {
            "tenant_id": tenant,
            "transaction_id": d.transaction_id,
            "owner": d.owner,
            "due_at": iso(d.due_at),
            "claimed_until": iso(d.claimed_until),
            "event_due_at": iso(d.event_due_at),
            "suspended_at": iso(d.suspended_at),
        }
    )


def dump_snapshot(s: Snapshot, tenant: str) -> str:
    return json.dumps(
        {
            "tenant_id": tenant,
            "transaction_id": s.transaction_id,
            "kind": str(s.kind),
            "sequence": s.sequence,
            "state": codec.dumps(s.state),
            "created_at": iso(s.created_at),
        }
    )


def dump_participant(p: Participant, tenant: str) -> str:
    return json.dumps(
        {
            "tenant_id": tenant,
            "name": p.name,
            "region": p.region,
            "owner": p.owner,
            "db_role": p.db_role,
        }
    )


def load(raw: bytes | str) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(raw)
    return loaded


def _glob(text: str) -> str:
    """*text* matched literally in a Redis glob pattern."""
    return "".join(f"\\{c}" if c in "*?[]\\" else c for c in text)


class Keys:
    """The key names of one Redis saga log, all under the hash tag ``{prefix}``."""

    def __init__(self, prefix: str) -> None:
        self.tag = "{" + prefix + "}"

    def transaction(self, tenant: str, transaction_id: str) -> str:
        return f"{self.tag}:tx:{tenant}:{transaction_id}"

    def tenants_of(self, transaction_id: str) -> str:
        """The tenants that have a transaction with this id (a set)."""
        return f"{self.tag}:tenants:{transaction_id}"

    def activities(self, tenant: str, transaction_id: str) -> str:
        return f"{self.tag}:act:{tenant}:{transaction_id}"

    def events(self, tenant: str, transaction_id: str) -> str:
        return f"{self.tag}:ev:{tenant}:{transaction_id}"

    def event_id(self, event_id: str) -> str:
        return f"{self.tag}:eid:{event_id}"

    def snapshots(self, tenant: str, transaction_id: str, kind: str) -> str:
        return f"{self.tag}:snap:{tenant}:{transaction_id}:{kind}"

    def delivery(self, tenant: str, participant: str, event_id: str) -> str:
        return f"{self.tag}:dv:{tenant}{SEP}{participant}{SEP}{event_id}"

    def consumed(self, tenant: str, participant: str) -> str:
        """Sorted set of a participant's finished event ids, scored by when (#700)."""
        return f"{self.tag}:dvs:{tenant}{SEP}{participant}"

    def consumed_glob(self, tenant: str) -> str:
        """``SCAN`` pattern of the :meth:`consumed` sets of every participant of *tenant*."""
        return _glob(f"{self.tag}:dvs:{tenant}{SEP}") + "*"

    def deadline(self, tenant: str, transaction_id: str, owner: str) -> str:
        return f"{self.tag}:dl:{tenant}{SEP}{transaction_id}{SEP}{owner}"

    @property
    def deadlines_due(self) -> str:
        """Sorted set of deadline keys, scored by their due time."""
        return f"{self.tag}:dl:due"

    @property
    def transactions(self) -> str:
        """Sorted set of ``tenant SEP transaction_id``, scored by start time."""
        return f"{self.tag}:transactions"

    @property
    def commits(self) -> str:
        """List of the stored events, in commit order: what exporters read."""
        return f"{self.tag}:commits"

    @property
    def participants(self) -> str:
        return f"{self.tag}:participants"

    @property
    def cursors(self) -> str:
        return f"{self.tag}:cursors"

    @property
    def outbox_prefix(self) -> str:
        return f"{self.tag}:outbox"
