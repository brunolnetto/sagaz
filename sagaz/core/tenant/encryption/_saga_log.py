"""A saga log that encrypts each tenant's saga data at rest (ADR-020 phase 2, 3.0).

Since 3.0 the saga log is the only record of a saga's state, so this is where a
tenant's data is encrypted: it wraps any :class:`SagaLogStore`, as
:class:`EncryptedSagaStorage` wraps a saga storage.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, TypeAlias

from sagaz.core.storage._tenancy import write_tenant
from sagaz.core.storage.saga_log._base import SagaLogStore
from sagaz.core.storage.saga_log._model import SnapshotKind
from sagaz.core.tenant.encryption._cipher import TenantCipher, associated_data, is_encrypted
from sagaz.core.tenant.encryption._keys import KeyProvider

if TYPE_CHECKING:
    from collections.abc import Collection

    from sagaz.core.storage._saga_attention import SagaAttentionRow
    from sagaz.core.storage._saga_idle import SagaIdleRow
    from sagaz.core.storage.interfaces import OutboxStorage
    from sagaz.core.storage.saga_log._model import (
        Activity,
        Deadline,
        ExportBatch,
        LogEvent,
        LogWrite,
        Participant,
        Snapshot,
        Transaction,
    )

CONTEXT_FIELD = "context"
#: A JSON value: what is encrypted, and what decrypting gives back.
Json: TypeAlias = Any


def _activity_field(activity: Activity) -> str:
    return f"activity:{activity.activity_id}"


def _event_field(event: LogEvent) -> str:
    return f"event:{event.event_id}"


def _snapshot_field(snapshot: Snapshot) -> str:
    return f"snapshot:{snapshot.kind}:{snapshot.sequence}"


class EncryptedSagaLogStore(SagaLogStore):
    """Wraps any :class:`SagaLogStore` and encrypts each tenant's saga data.

    Encrypted with the tenant's key (AES-256-GCM, :class:`TenantCipher`): a
    transaction's context, activity results, event payloads and snapshot states.
    In plaintext, because the log's own logic, listings and recovery need them:
    ids, flows, statuses, versions, participants, activity names and errors, event
    types and times, deadlines and deliveries. Messages queued for the outbox are
    published in plaintext: brokers and their consumers read them.

    What the log returns is decrypted, except for :meth:`read_committed`: exporters
    carry the ciphertext, so a projection of the log keeps the data encrypted.
    Records written before encryption was enabled are read as they are.
    """

    def __init__(self, inner: SagaLogStore, provider: KeyProvider | TenantCipher) -> None:
        self.inner = inner
        self.cipher = provider if isinstance(provider, TenantCipher) else TenantCipher(provider)

    def __getattr__(self, name: str) -> object:
        # Backend-specific API (pools, paths, ...) of the wrapped log.
        return getattr(self.inner, name)

    # -- the cipher ------------------------------------------------------------------

    async def _seal(self, tenant: str, transaction_id: str, field: str, value: Json) -> Json:
        if value is None or is_encrypted(value):
            return value
        aad = associated_data(tenant, transaction_id, field)
        return await self.cipher.encrypt(tenant, value, aad)

    async def _open(self, tenant: str, transaction_id: str, field: str, value: Json) -> Json:
        aad = associated_data(tenant, transaction_id, field)
        return await self.cipher.decrypt(tenant, value, aad)

    async def _sealed(self, tenant: str, batch: LogWrite) -> LogWrite:
        t, change = batch.transaction, batch.status
        if t is not None:
            context = await self._seal(tenant, t.transaction_id, CONTEXT_FIELD, t.context)
            t = replace(t, context=context)
        if change is not None and change.context is not None:
            context = await self._seal(tenant, change.transaction_id, CONTEXT_FIELD, change.context)
            change = replace(change, context=context)
        return replace(
            batch,
            transaction=t,
            status=change,
            events=[await self._sealed_event(tenant, e) for e in batch.events],
            activities=[await self._sealed_activity(tenant, a) for a in batch.activities],
            claims=[await self._sealed_activity(tenant, a) for a in batch.claims],
        )

    async def _sealed_event(self, tenant: str, event: LogEvent) -> LogEvent:
        payload = await self._seal(tenant, event.transaction_id, _event_field(event), event.payload)
        return replace(event, payload=payload)

    async def _sealed_activity(self, tenant: str, activity: Activity) -> Activity:
        field = _activity_field(activity)
        return replace(
            activity,
            result=await self._seal(tenant, activity.transaction_id, field, activity.result),
        )

    async def _opened_event(self, event: LogEvent) -> LogEvent:
        tenant = event.tenant_id or write_tenant()
        payload = await self._open(tenant, event.transaction_id, _event_field(event), event.payload)
        return replace(event, payload=payload)

    async def _opened_activity(self, activity: Activity) -> Activity:
        tenant = activity.tenant_id or write_tenant()
        field = _activity_field(activity)
        result = await self._open(tenant, activity.transaction_id, field, activity.result)
        return replace(activity, result=result)

    async def _opened_transaction(self, t: Transaction) -> Transaction:
        context = await self._open(t.tenant_id, t.transaction_id, CONTEXT_FIELD, t.context)
        return replace(t, context=context)

    # -- writes ----------------------------------------------------------------------

    async def write(self, batch: LogWrite) -> list[LogEvent]:
        tenant = write_tenant()
        stored = await self.inner.write(await self._sealed(tenant, batch))
        plain = {e.event_id: e.payload for e in batch.events}
        return [replace(e, payload=plain.get(e.event_id, e.payload)) for e in stored]

    async def claim_activity(self, activity: Activity) -> Activity:
        sealed = await self._sealed_activity(write_tenant(), activity)
        return await self._opened_activity(await self.inner.claim_activity(sealed))

    async def save_snapshot(self, snapshot: Snapshot) -> None:
        tenant = write_tenant()
        state = await self._seal(
            tenant, snapshot.transaction_id, _snapshot_field(snapshot), snapshot.state
        )
        await self.inner.save_snapshot(replace(snapshot, state=state))

    # -- reads -----------------------------------------------------------------------

    async def get_transaction(self, transaction_id: str) -> Transaction | None:
        found = await self.inner.get_transaction(transaction_id)
        return None if found is None else await self._opened_transaction(found)

    async def list_transactions(
        self,
        *,
        flow: str | None = None,
        coordination: str | None = None,
        status: str | None = None,
        limit: int = 1000,
    ) -> list[Transaction]:
        found = await self.inner.list_transactions(
            flow=flow, coordination=coordination, status=status, limit=limit
        )
        return [await self._opened_transaction(t) for t in found]

    async def activities(self, transaction_id: str) -> list[Activity]:
        return [await self._opened_activity(a) for a in await self.inner.activities(transaction_id)]

    async def events(self, transaction_id: str, after_sequence: int = 0) -> list[LogEvent]:
        found = await self.inner.events(transaction_id, after_sequence)
        return [await self._opened_event(e) for e in found]

    async def latest_snapshot(
        self, transaction_id: str, kind: SnapshotKind = SnapshotKind.PROJECTION
    ) -> Snapshot | None:
        found = await self.inner.latest_snapshot(transaction_id, kind)
        if found is None:
            return None
        tenant = found.tenant_id or write_tenant()
        state = await self._open(tenant, transaction_id, _snapshot_field(found), found.state)
        return replace(found, state=state)

    async def read_committed(self, after: str | None = None, limit: int = 500) -> ExportBatch:
        return await self.inner.read_committed(after, limit)  # exports keep the ciphertext

    # -- the rest, as the wrapped log does it ----------------------------------------

    def keeps_stops(self) -> bool:
        return self.inner.keeps_stops()

    def outbox_storage(self) -> OutboxStorage:
        return self.inner.outbox_storage()

    async def register_participant(self, participant: Participant) -> None:
        await self.inner.register_participant(participant)

    async def participants(self) -> list[Participant]:
        return await self.inner.participants()

    async def claim_delivery(self, participant: str, event_id: str) -> bool:
        return await self.inner.claim_delivery(participant, event_id)

    async def lease_delivery(self, participant: str, event_id: str, lease: timedelta) -> bool:
        return await self.inner.lease_delivery(participant, event_id, lease)

    async def finish_delivery(self, participant: str, event_id: str) -> None:
        await self.inner.finish_delivery(participant, event_id)

    async def release_delivery(self, participant: str, event_id: str) -> None:
        await self.inner.release_delivery(participant, event_id)

    async def delete_deliveries(
        self, participant: str | None, before: datetime, *, keep_prefix: str | None = None
    ) -> int:
        return await self.inner.delete_deliveries(participant, before, keep_prefix=keep_prefix)

    async def claim_due_deadlines(
        self, owners: Collection[str], now: datetime, lease: timedelta, limit: int = 100
    ) -> list[Deadline]:
        return await self.inner.claim_due_deadlines(owners, now, lease, limit)

    async def deadline(self, owner: str, transaction_id: str) -> Deadline | None:
        return await self.inner.deadline(owner, transaction_id)

    async def claim_deadline(
        self, owner: str, transaction_id: str, now: datetime, lease: timedelta
    ) -> bool:
        return await self.inner.claim_deadline(owner, transaction_id, now, lease)

    async def suspend_deadline(self, owner: str, transaction_id: str, at: datetime) -> bool:
        return await self.inner.suspend_deadline(owner, transaction_id, at)

    async def resume_deadline(
        self, owner: str, transaction_id: str, at: datetime
    ) -> Deadline | None:
        return await self.inner.resume_deadline(owner, transaction_id, at)

    async def saga_idle_summary(self, stall_after: float) -> list[SagaIdleRow]:
        return await self.inner.saga_idle_summary(stall_after)  # plaintext columns only

    async def saga_attention_summary(self) -> list[SagaAttentionRow]:
        return await self.inner.saga_attention_summary()

    async def load_cursor(self, name: str) -> str | None:
        return await self.inner.load_cursor(name)

    async def save_cursor(self, name: str, position: str) -> None:
        await self.inner.save_cursor(name, position)

    async def close(self) -> None:
        await self.inner.close()
