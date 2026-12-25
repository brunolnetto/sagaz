"""Deliveries of the in-memory saga log: reservations (#561), release and cleanup (#700)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TypeAlias

from sagaz.core.storage._tenancy import write_tenant

#: ``(tenant, participant, event_id)``
DeliveryKey: TypeAlias = tuple[str, str, str]


class MemoryDeliveryMixin:
    # Provided by the store.
    _consumed: dict[DeliveryKey, datetime]  # finished for good, and when
    _leases: dict[DeliveryKey, datetime]  # reserved until

    async def claim_delivery(self, participant: str, event_id: str) -> bool:
        key = (write_tenant(), participant, event_id)
        if key in self._consumed or key in self._leases:
            return False
        self._consumed[key] = datetime.now(UTC)
        return True

    async def lease_delivery(self, participant: str, event_id: str, lease: timedelta) -> bool:
        key = (write_tenant(), participant, event_id)
        now = datetime.now(UTC)
        if key in self._consumed or self._leases.get(key, now) > now:
            return False
        self._leases[key] = now + lease
        return True

    async def finish_delivery(self, participant: str, event_id: str) -> None:
        key = (write_tenant(), participant, event_id)
        self._leases.pop(key, None)
        self._consumed[key] = datetime.now(UTC)

    async def release_delivery(self, participant: str, event_id: str) -> None:
        self._leases.pop((write_tenant(), participant, event_id), None)

    async def delete_deliveries(
        self, participant: str | None, before: datetime, *, keep_prefix: str | None = None
    ) -> int:
        tenant = write_tenant()
        old = [
            key
            for key, at in self._consumed.items()
            if key[0] == tenant
            and participant in (None, key[1])
            and at < before
            and not (keep_prefix is not None and key[2].startswith(keep_prefix))
        ]
        for key in old:
            del self._consumed[key]
        return len(old)
