"""Races around winning a recovery claim on the classic storage (#913, #915).

Each test makes the storage change between two steps of ``RecoveryClaim.acquire``, as
another operator or worker would, and checks the claim is refused and given back.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sagaz import SagaStatus
from sagaz.core.decorators._recovery_claim import (
    CLAIM_RECORD_NAME,
    HeldClaim,
    RecoveryClaim,
    claim_id,
)
from sagaz.core.storage.backends.memory.saga import InMemorySagaStorage
from sagaz.core.storage.saga_log import NotAwaitingRecoveryError
from tests.unit.core.test_forward_resume_engine import Layout, World, stop


class _Racing(InMemorySagaStorage):
    """A storage that runs ``on_claim`` after each claim record it is asked to create."""

    def __init__(self) -> None:
        super().__init__()
        self.on_claim = None

    async def create_saga_state(self, saga_id, saga_name, *args, **kwargs):
        created = await super().create_saga_state(saga_id, saga_name, *args, **kwargs)
        if saga_name == CLAIM_RECORD_NAME and self.on_claim is not None:
            await self.on_claim(saga_id, created)
        return created


@pytest.fixture
async def storage() -> _Racing:
    racing = _Racing()
    await stop(World(), Layout("classic-memory", storage=racing))
    return racing


async def _decide(storage: InMemorySagaStorage) -> None:
    """Close the stop, as another operator's recorded decision does."""
    state = await storage.load_saga_state("o-1")
    await storage.save_saga_state(
        "o-1", state["saga_name"], SagaStatus.COMPLETED, [], state["context"]
    )


async def _claims(storage: InMemorySagaStorage) -> list[str]:
    return [s["saga_id"] for s in await storage.list_sagas() if s["saga_id"].startswith("__")]


class TestAcquire:
    async def test_a_stop_decided_right_after_the_claim_is_refused_and_deleted(self, storage):
        async def decided(_record_id, _created):
            storage.on_claim = None
            await _decide(storage)

        storage.on_claim = decided

        with pytest.raises(NotAwaitingRecoveryError, match="is completed, not forward_recovery"):
            await RecoveryClaim.acquire(storage, "o-1", decision="resume", by="a")
        assert await _claims(storage) == []  # the stop is closed: nothing to keep

    async def test_a_newer_generation_found_by_the_fence_is_refused(self, storage):
        async def taken_over(record_id, _created):
            storage.on_claim = None
            held = await storage.load_saga_state(record_id)  # generation 0 of the stop
            fields = {**held["context"], "by": "b", "generation": 1}
            stop = held["context"]["stop"]
            await storage.create_saga_state(
                claim_id("o-1", stop, 1), CLAIM_RECORD_NAME, SagaStatus.COMPLETED, [], fields
            )

        storage.on_claim = taken_over

        with pytest.raises(NotAwaitingRecoveryError, match=r"another operator \(b\) took"):
            await RecoveryClaim.acquire(storage, "o-1", decision="resume", by="a")
        state = await storage.load_saga_state("o-1")
        assert state["status"] == "forward_recovery"  # still open: the claim is only released

    async def test_a_claim_deleted_between_the_insert_and_the_read_is_tried_again(self, storage):
        original = storage.create_saga_state
        calls = iter([False, False])

        async def insert_loses_twice(saga_id, saga_name, *args, **kwargs):
            if saga_name == CLAIM_RECORD_NAME and next(calls, True) is False:
                return False  # another request held it, and deleted it before the read
            return await original(saga_id, saga_name, *args, **kwargs)

        storage.create_saga_state = insert_loses_twice

        claim = await RecoveryClaim.acquire(storage, "o-1", decision="resume", by="a")
        assert claim.generation == 0

    async def test_one_that_keeps_disappearing_is_refused_after_the_retries(self, storage):
        async def never(*_args, **_kwargs):
            return False

        storage.create_saga_state = never

        with pytest.raises(NotAwaitingRecoveryError, match="not forward_recovery"):
            await RecoveryClaim.acquire(storage, "o-1", decision="resume", by="a")


class TestHeldClaim:
    def test_a_naive_time_is_read_as_utc(self):
        naive = datetime(2026, 1, 1, 12)  # noqa: DTZ001 - as an old record stored it
        held = HeldClaim.of({"context": {"expires_at": naive}}, 0, 60)
        assert held.expires_at == naive.replace(tzinfo=UTC)

    def test_an_unreadable_time_falls_back_to_the_lease(self):
        claimed = datetime(2026, 1, 1, tzinfo=UTC)
        record = {"context": {"expires_at": "soon", "claimed_at": claimed.isoformat()}}
        held = HeldClaim.of(record, 0, 60)
        assert held.expires_at == claimed + timedelta(seconds=60)
