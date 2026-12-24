"""
Integration tests for Saga Replay with actual saga execution.

Tests the complete replay flow: snapshot capture, resume from checkpoint, etc.
"""

from uuid import UUID, uuid4

import pytest

from sagaz.core.context import SagaContext
from sagaz.core.replay import ReplayConfig, SnapshotStrategy
from sagaz.core.replay.saga_replay import SagaReplay
from sagaz.core.storage.backends.memory_snapshot import InMemorySnapshotStorage

# Sample saga for integration tests


class TestReplayErrorHandling:
    """Test error handling in replay scenarios"""

    @pytest.mark.asyncio
    async def test_replay_without_saga_factory_requires_dry_run(self):
        storage = InMemorySnapshotStorage()

        # Create a snapshot
        from sagaz.core.replay import SagaSnapshot

        saga_id = uuid4()
        snapshot = SagaSnapshot.create(
            saga_id=saga_id,
            saga_name="TestSaga",
            step_name="step1",
            step_index=0,
            status="executing",
            context={},
            completed_steps=[],
        )
        await storage.save_snapshot(snapshot)

        # Replay without saga_factory should require dry_run
        replay = SagaReplay(saga_id=saga_id, snapshot_storage=storage)

        # This should fail without dry_run
        from sagaz.core.replay import ReplayError

        with pytest.raises(ReplayError, match="no saga_factory provided"):
            await replay.from_checkpoint(step_name="step1", dry_run=False)

        # But should work with dry_run
        result = await replay.from_checkpoint(step_name="step1", dry_run=True)
        assert result.replay_status.value == "success"
