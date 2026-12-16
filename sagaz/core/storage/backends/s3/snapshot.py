# ============================================
# FILE: sagaz/storage/backends/s3/snapshot.py
# ============================================

"""
S3 Snapshot Storage

AWS S3-based storage for saga snapshots with automatic compression,
encryption, lifecycle management, and scalable object storage.

Requires: pip install aioboto3 zstandard
"""

import asyncio
import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sagaz.core.exceptions import MissingDependencyError
from sagaz.core.replay import SagaSnapshot
from sagaz.core.storage.backends.s3._snapshot_index import _S3SagaIndexMixin
from sagaz.core.storage.backends.s3._snapshot_replay import _S3ReplayLogMixin
from sagaz.core.storage.interfaces.snapshot import SnapshotStorage
from sagaz.core.storage.snapshot_encryption import SnapshotEncryption

try:
    import aioboto3

    AIOBOTO3_AVAILABLE = True
except ImportError:
    AIOBOTO3_AVAILABLE = False
    aioboto3 = None

# mypy reads the import alone, so it needs no ignore whether or not the extra is installed.
if TYPE_CHECKING:
    import zstandard as zstd
else:
    try:
        import zstandard as zstd
    except ImportError:
        zstd = None

ZSTD_AVAILABLE = zstd is not None


class S3SnapshotStorage(_S3SagaIndexMixin, _S3ReplayLogMixin, SnapshotStorage):
    """
    AWS S3 implementation of snapshot storage

    Uses S3 for scalable, durable snapshot storage with optional
    compression, encryption, and lifecycle policies.

    Example:
        >>> storage = S3SnapshotStorage(
        ...     bucket_name="my-saga-snapshots",
        ...     region_name="us-east-1"
        ... )
        >>> async with storage:
        ...     await storage.save_snapshot(snapshot)
    """

    def __init__(
        self,
        bucket_name: str,
        region_name: str = "us-east-1",
        prefix: str = "snapshots/",
        enable_compression: bool = True,
        compression_level: int = 3,  # zstd compression level (1-22)
        enable_encryption: bool = True,  # Server-side encryption (SSE-S3)
        storage_class: str = "STANDARD",  # or "STANDARD_IA", "GLACIER", etc.
        encryption: SnapshotEncryption | None = None,  # client-side, at rest (#947)
        **s3_kwargs: Any,
    ) -> None:
        if not AIOBOTO3_AVAILABLE:
            msg = "aioboto3"
            raise MissingDependencyError(msg, "S3 snapshot storage backend")

        if enable_compression and not ZSTD_AVAILABLE:
            msg = "zstandard"
            raise MissingDependencyError(
                msg, "Snapshot compression (install with: pip install zstandard)"
            )

        self.bucket_name = bucket_name
        self.region_name = region_name
        self.prefix = prefix
        self.enable_compression = enable_compression and ZSTD_AVAILABLE
        self.compression_level = compression_level
        self.enable_encryption = enable_encryption
        self.storage_class = storage_class
        self.s3_kwargs = s3_kwargs
        if encryption is not None:
            self.encryption = encryption
        self._session: Any = None
        self._s3_client: Any = None
        self._lock = asyncio.Lock()
        self._compressor = (
            zstd.ZstdCompressor(level=compression_level) if self.enable_compression else None
        )
        self._decompressor = zstd.ZstdDecompressor() if self.enable_compression else None

    async def _get_s3_client(self) -> Any:
        """Get S3 client, creating if necessary"""
        if self._s3_client is None:
            try:
                self._session = aioboto3.Session()
                self._s3_client = await self._session.client(  # pylint: disable=unnecessary-dunder-call
                    "s3", region_name=self.region_name, **self.s3_kwargs
                ).__aenter__()
            except Exception as e:
                msg = f"Failed to create S3 client: {e}"
                raise ConnectionError(msg) from e

        return self._s3_client

    def _snapshot_key(self, snapshot_id: UUID) -> str:
        """Generate S3 key for snapshot"""
        return (
            f"{self.prefix}snapshot/{snapshot_id}.json.zst"
            if self.enable_compression
            else f"{self.prefix}snapshot/{snapshot_id}.json"
        )

    def _saga_index_key(self, saga_id: UUID) -> str:
        """Generate S3 key for saga index"""
        return f"{self.prefix}index/saga/{saga_id}.json"

    def _replay_log_key(self, replay_id: UUID) -> str:
        """Generate S3 key for replay log"""
        return f"{self.prefix}replay/{replay_id}.json"

    def _serialize(self, data: dict[str, Any]) -> bytes:
        """Serialize and optionally compress data"""
        json_bytes = json.dumps(data, default=str).encode("utf-8")

        if self.enable_compression and self._compressor:
            compressed: bytes = self._compressor.compress(json_bytes)
            return compressed

        return json_bytes

    def _deserialize(self, data: bytes) -> dict[str, Any]:
        """Decompress and deserialize data"""
        if self.enable_compression and self._decompressor:
            json_bytes = self._decompressor.decompress(data)
        else:
            json_bytes = data

        return json.loads(json_bytes.decode("utf-8"))  # type: ignore[no-any-return]

    async def save_snapshot(self, snapshot: SagaSnapshot) -> None:
        """Save snapshot to S3"""
        s3 = await self._get_s3_client()

        # Serialize snapshot
        snapshot_data = snapshot.to_dict()
        serialized = self._serialize(snapshot_data)

        # Prepare S3 put parameters
        put_params = {
            "Bucket": self.bucket_name,
            "Key": self._snapshot_key(snapshot.snapshot_id),
            "Body": serialized,
            "StorageClass": self.storage_class,
            "Metadata": {
                "saga_id": str(snapshot.saga_id),
                "saga_name": snapshot.saga_name,
                "step_name": snapshot.step_name,
                "created_at": snapshot.created_at.isoformat(),
            },
        }

        # Add server-side encryption
        if self.enable_encryption:
            put_params["ServerSideEncryption"] = "AES256"

        # Set lifecycle expiration
        if snapshot.retention_until:
            put_params["Expires"] = snapshot.retention_until  # type: ignore[assignment]

        # Upload to S3
        await s3.put_object(**put_params)

        # Update saga index (list of snapshots for this saga)
        await self._update_saga_index(snapshot.saga_id, snapshot.snapshot_id, snapshot.created_at)

    async def get_snapshot(self, snapshot_id: UUID) -> SagaSnapshot | None:
        """Retrieve snapshot by ID"""
        s3 = await self._get_s3_client()

        try:
            response = await s3.get_object(
                Bucket=self.bucket_name, Key=self._snapshot_key(snapshot_id)
            )
            body = await response["Body"].read()
            snapshot_dict = self._deserialize(body)
            return SagaSnapshot.from_dict(snapshot_dict)
        except s3.exceptions.NoSuchKey:
            return None

    async def get_latest_snapshot(
        self, saga_id: UUID, before_step: str | None = None
    ) -> SagaSnapshot | None:
        """Get most recent snapshot for saga"""
        s3 = await self._get_s3_client()

        # Get saga index
        try:
            response = await s3.get_object(
                Bucket=self.bucket_name, Key=self._saga_index_key(saga_id)
            )
            body = await response["Body"].read()
            index_data = json.loads(body.decode("utf-8"))
        except s3.exceptions.NoSuchKey:
            return None

        # Find matching snapshot
        for entry in index_data.get("snapshots", []):
            snapshot_id = UUID(entry["snapshot_id"])
            snapshot = await self.get_snapshot(snapshot_id)

            if snapshot is None:
                continue

            # Filter by before_step if provided
            if before_step is None or snapshot.step_name == before_step:
                return snapshot

        return None

    async def get_snapshot_at_time(self, saga_id: UUID, timestamp: datetime) -> SagaSnapshot | None:
        """Get snapshot at or before given timestamp"""
        s3 = await self._get_s3_client()

        # Get saga index
        try:
            response = await s3.get_object(
                Bucket=self.bucket_name, Key=self._saga_index_key(saga_id)
            )
            body = await response["Body"].read()
            index_data = json.loads(body.decode("utf-8"))
        except s3.exceptions.NoSuchKey:
            return None

        # Find snapshot at or before timestamp
        target_snapshot = None
        for entry in index_data.get("snapshots", []):
            entry_time = datetime.fromisoformat(entry["created_at"])
            if entry_time <= timestamp:
                snapshot_id = UUID(entry["snapshot_id"])
                target_snapshot = await self.get_snapshot(snapshot_id)
                break

        return target_snapshot

    async def list_snapshots(self, saga_id: UUID, limit: int = 100) -> list[SagaSnapshot]:
        """List all snapshots for saga"""
        s3 = await self._get_s3_client()

        # Get saga index
        try:
            response = await s3.get_object(
                Bucket=self.bucket_name, Key=self._saga_index_key(saga_id)
            )
            body = await response["Body"].read()
            index_data = json.loads(body.decode("utf-8"))
        except s3.exceptions.NoSuchKey:
            return []

        # Fetch snapshots
        snapshots = []
        for entry in index_data.get("snapshots", [])[:limit]:
            snapshot_id = UUID(entry["snapshot_id"])
            snapshot = await self.get_snapshot(snapshot_id)
            if snapshot:
                snapshots.append(snapshot)

        return snapshots

    async def delete_snapshot(self, snapshot_id: UUID) -> bool:
        """Delete snapshot"""
        s3 = await self._get_s3_client()

        # Get snapshot to find saga_id
        snapshot = await self.get_snapshot(snapshot_id)
        if snapshot is None:
            return False

        # Delete snapshot
        try:
            await s3.delete_object(Bucket=self.bucket_name, Key=self._snapshot_key(snapshot_id))

            # Remove from saga index
            await self._remove_from_saga_index(snapshot.saga_id, snapshot_id)

            return True
        except Exception:
            return False

    async def delete_expired_snapshots(self) -> int:
        """
        Delete expired snapshots

        Note: S3 lifecycle policies are recommended for automatic expiration.
        This method provides manual cleanup.
        """
        s3 = await self._get_s3_client()
        now = datetime.now(UTC)
        deleted_count = 0

        # List all snapshot objects
        paginator = s3.get_paginator("list_objects_v2")
        async for page in paginator.paginate(
            Bucket=self.bucket_name, Prefix=f"{self.prefix}snapshot/"
        ):
            for obj in page.get("Contents", []):
                # Get object metadata
                try:
                    response = await s3.head_object(Bucket=self.bucket_name, Key=obj["Key"])
                    expires = response.get("Expires")

                    if expires and expires < now:
                        # Extract snapshot_id from key
                        key_parts = obj["Key"].split("/")
                        snapshot_id_str = (
                            key_parts[-1].replace(".json.zst", "").replace(".json", "")
                        )
                        snapshot_id = UUID(snapshot_id_str)

                        # Delete snapshot
                        if await self.delete_snapshot(snapshot_id):
                            deleted_count += 1
                except Exception:
                    continue

        return deleted_count

    async def close(self) -> None:
        """Close S3 client"""
        if self._s3_client:
            await self._s3_client.__aexit__(None, None, None)
            self._s3_client = None
            self._session = None

    async def __aenter__(self) -> "S3SnapshotStorage":
        """Context manager entry"""
        await self._get_s3_client()
        return self

    async def __aexit__(self, exc_type: object, exc_val: object, exc_tb: object) -> None:
        """Context manager exit"""
        await self.close()
