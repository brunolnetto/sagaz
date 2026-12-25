# Snapshot Storage

## Overview

Sagaz provides multiple storage backends for saga snapshots and replay logs. Choose the backend that best fits your deployment architecture and requirements.

These are the [replay](saga-replay.md) snapshots, set with `SagaConfig(snapshot_storage=...)`.
They are kept apart from the [saga log](unified-saga-log.md), which records the run
itself: in 3.0 replay keeps these storages and their tables (`saga_snapshots`,
`saga_replay_log`). The event-stream snapshots of the saga log (`snapshot_threshold`)
are a different thing, kept in the log.

## Choosing a Backend

| Criteria | InMemory | Filesystem | Redis | PostgreSQL | S3 |
|----------|----------|------------|-------|------------|-----|
| **Setup Complexity** | ⭐ Easy | ⭐ Easy | ⭐⭐ Moderate | ⭐⭐⭐ Complex | ⭐⭐⭐ Complex |
| **Performance** | ⭐⭐⭐⭐⭐ | ⭐⭐ | ⭐⭐⭐⭐ | ⭐⭐⭐ | ⭐⭐ |
| **Durability** | ❌ None | ⚠️ Local disk | ⭐⭐⭐ High | ⭐⭐⭐⭐⭐ Very High | ⭐⭐⭐⭐⭐ Very High |
| **Scalability** | ⭐ Limited | ⭐ Single node | ⭐⭐⭐⭐ High | ⭐⭐⭐ Good | ⭐⭐⭐⭐⭐ Unlimited |
| **Cost** | Free | Free | Low | Medium | Low-Medium |
| **ACID** | ❌ No | ❌ No | ❌ No | ✅ Yes | ❌ No |
| **Compression** | ❌ No | ✅ gzip (opt-in) | ✅ Yes | ❌ No | ✅ Yes |
| **Encryption** | ✅ With keys | ✅ With keys | ✅ With keys | ✅ With keys | ✅ With keys, plus SSE-S3 |
| **TTL** | ❌ No | ⚠️ Manual | ✅ Native | ⚠️ Manual | ⚠️ Lifecycle |
| **Human readable** | ❌ No | ✅ JSON files | ❌ No | ❌ No | ❌ No |
| **Production ready** | ❌ No | ❌ No | ⚠️ Maybe | ✅ Yes | ✅ Yes |

**Recommendations:**

1. **Development/Testing:** InMemorySnapshotStorage, or FilesystemSnapshotStorage when you want to inspect snapshots on disk
2. **Production (small-medium scale):** RedisSnapshotStorage
3. **Compliance/Audit:** PostgreSQLSnapshotStorage
4. **Large-scale/Archive:** S3SnapshotStorage

**Hybrid Approach:**
Use Redis for recent snapshots (hot data) and S3 for archival (cold data):

```python
# Hot data: Redis, which expires each snapshot after 7 days
redis_storage = RedisSnapshotStorage(default_ttl=604800)

# Cold data: S3 (archive)
s3_storage = S3SnapshotStorage(
    bucket_name="snapshots-archive",
    storage_class="GLACIER",
    prefix="archive/snapshots/"
)

# Sagas write to Redis: SagaConfig(snapshot_storage=redis_storage, ...).
# A scheduled job copies the snapshots to S3 before Redis expires them
# (saga_uuid: the snapshot storage's UUID for the saga):
for snapshot in await redis_storage.list_snapshots(saga_uuid):
    await s3_storage.save_snapshot(snapshot)
```

The snapshot is copied, not moved: S3 keeps it after Redis expires it. Objects in the
`GLACIER` class must be restored before they can be read, so a replay from the archive
needs that restore first.

---

## Available Backends

### 1. InMemorySnapshotStorage

**Use Case:** Development, testing, and single-instance deployments

**Features:**
- No external dependencies
- Fast in-memory operations
- Automatic cleanup on restart

**Example:**
```python
from sagaz.core.storage.backends.memory_snapshot import InMemorySnapshotStorage

storage = InMemorySnapshotStorage()
await storage.save_snapshot(snapshot)
```

**Limitations:**
- Data lost on restart
- Not suitable for distributed systems
- Limited by available RAM

---

### 2. FilesystemSnapshotStorage

**Use Case:** Local development, testing, debugging and research

`FilesystemSnapshotStorage` stores snapshots as JSON files in an organized directory structure.

⚠️ **Not recommended for production** - Use S3, PostgreSQL, or Redis for production deployments.

**Features:**
- Human-readable JSON - easy to inspect and debug
- Snapshots grouped by saga_id
- Optional gzip compression for disk space savings
- No external dependencies - only requires filesystem access
- Built-in disk usage statistics

#### Quick Start

##### Basic Usage

```python
from sagaz import ReplayConfig, Saga, SagaConfig, SnapshotStrategy, action, compensate
from sagaz.core.storage.backends.filesystem_snapshot import FilesystemSnapshotStorage

# Create storage instance
storage = FilesystemSnapshotStorage(
    base_path="./dev-snapshots",     # Local directory
    enable_compression=False,         # Disable for readability
    pretty_json=True                  # Format JSON nicely
)

# Use in saga
class PaymentSaga(Saga):
    saga_name = "payment"

    @action("authorize_payment")
    async def authorize(self, ctx): ...

    @compensate("authorize_payment")
    async def cancel_authorization(self, ctx): ...

# Execute with snapshots
saga = PaymentSaga(
    config=SagaConfig(
        replay_config=ReplayConfig(
            enable_snapshots=True,
            snapshot_strategy=SnapshotStrategy.BEFORE_EACH_STEP,
        ),
        snapshot_storage=storage,
    )
)

context = await saga.run({"amount": 100.0, "currency": "USD"})
```

##### Live Example

See a complete, runnable example in [examples/monitoring_and_observability/filesystem_snapshot_demo.py](https://github.com/brunolnetto/sagaz/blob/main/examples/monitoring_and_observability/filesystem_snapshot_demo.py).

Run it with:

```bash
python examples/monitoring_and_observability/filesystem_snapshot_demo.py
```

This demonstrates:
- Creating filesystem snapshot storage
- Creating and saving snapshots
- Retrieving snapshots
- Checking storage statistics
- Inspecting snapshot files

##### Directory Structure

```
dev-snapshots/
├── snapshots/
│   ├── {saga_id_1}/
│   │   ├── {snapshot_id_1}.json
│   │   ├── {snapshot_id_2}.json
│   │   └── ...
│   ├── {saga_id_2}/
│   │   └── ...
│   └── ...
├── indexes/
│   ├── {saga_id_1}.json  # List of snapshots with timestamps
│   └── ...
└── replays/
    ├── {replay_id_1}.json
    └── ...
```

#### Configuration Options

```python
storage = FilesystemSnapshotStorage(
    base_path="./saga-snapshots",    # Where to store files
    enable_compression=False,         # Use gzip compression
    pretty_json=True                  # Indent JSON for readability
)
```

| Parameter | Default | Description |
|-----------|---------|-------------|
| `base_path` | `"./saga-snapshots"` | Root directory for storage |
| `enable_compression` | `False` | Enable gzip compression (.json.gz) |
| `pretty_json` | `True` | Pretty-print JSON (indent=2) |

#### Use Cases

##### 1. Local Development

Perfect for testing without infrastructure:

```python
# Quick setup for development
storage = FilesystemSnapshotStorage(
    base_path="./dev-snapshots",
    enable_compression=False,  # Keep readable
    pretty_json=True
)

# All sagas in development use it
saga = MySaga(
    config=SagaConfig(
        replay_config=ReplayConfig(
            enable_snapshots=True,
            snapshot_strategy=SnapshotStrategy.ON_FAILURE
        ),
        snapshot_storage=storage,
    )
)
```

##### 2. Research & Analysis

Inspect snapshots as JSON files:

```python
storage = FilesystemSnapshotStorage(base_path="./research-data")

# Save snapshots
await storage.save_snapshot(snapshot)

# Later, manually inspect:
# cat research-data/snapshots/{saga_id}/{snapshot_id}.json | jq '.'
```

##### 3. Testing

Use in test fixtures:

```python
import tempfile
import pytest

@pytest.fixture
async def snapshot_storage():
    with tempfile.TemporaryDirectory() as tmp_dir:
        storage = FilesystemSnapshotStorage(base_path=tmp_dir)
        yield storage
        # Auto-cleanup on exit
```

##### 4. Debugging

Enable full snapshots for debugging:

```python
# Debug mode - snapshot everything
debug_storage = FilesystemSnapshotStorage(
    base_path="./debug-snapshots",
    enable_compression=False,  # Keep readable
    pretty_json=True
)

saga = ProblematicSaga(
    config=SagaConfig(
        replay_config=ReplayConfig(
            enable_snapshots=True,
            snapshot_strategy=SnapshotStrategy.BEFORE_EACH_STEP,  # Every step
            retention_days=7  # Clean up after debugging
        ),
        snapshot_storage=debug_storage,
    )
)
```

#### Advanced Features

##### Storage Statistics

Monitor disk usage:

```python
storage = FilesystemSnapshotStorage(base_path="./snapshots")

# Get statistics
info = storage.get_storage_info()
print(info)
# {
#     'storage_type': 'filesystem',
#     'base_path': '/path/to/snapshots',
#     'compression_enabled': False,
#     'total_sagas': 5,
#     'total_snapshots': 23,
#     'total_replays': 3,
#     'total_size_bytes': 145892,
#     'total_size_mb': 0.14
# }
```

##### Cleanup Operations

```python
# Clean up all snapshots for a saga
deleted = await storage.cleanup_saga(saga_id)
print(f"Deleted {deleted} snapshots")

# Clean up expired snapshots (retention_until passed)
expired = await storage.delete_expired_snapshots()
print(f"Deleted {expired} expired snapshots")
```

##### With Compression

Save disk space with gzip:

```python
# Enable compression
storage = FilesystemSnapshotStorage(
    base_path="./compressed-snapshots",
    enable_compression=True  # Creates .json.gz files
)

# Savings: typically 60-80% for JSON data
```

##### Context Manager

Proper resource cleanup:

```python
async with FilesystemSnapshotStorage(base_path="./snapshots") as storage:
    await storage.save_snapshot(snapshot)
    snapshots = await storage.list_snapshots(saga_id)
# Auto-cleanup
```

#### Limitations

⚠️ **Not for production use:**
- Single-node only (no distribution)
- Slower than in-memory or database solutions
- Manual scaling required
- No built-in replication
- Limited query performance

✅ **Perfect for:**
- Local development
- Research and data exploration
- Testing and debugging
- Prototyping
- Learning and experimentation

#### Migration Path

When moving to production, switch to S3:

```python
# Development
from sagaz.core.storage.backends.filesystem_snapshot import FilesystemSnapshotStorage

dev_storage = FilesystemSnapshotStorage(base_path="./dev-snapshots")

# Production
from sagaz.core.storage.backends.s3 import S3SnapshotStorage

prod_storage = S3SnapshotStorage(
    bucket_name="company-saga-snapshots",
    region_name="us-east-1",
    enable_compression=True,
    enable_encryption=True
)

# Same interface - no code changes needed!
```

#### Example: Full Workflow

```python
from uuid import UUID

from sagaz import Saga, action, compensate
from sagaz.core.storage.backends.filesystem_snapshot import FilesystemSnapshotStorage
from sagaz import SagaConfig, ReplayConfig, SnapshotStrategy

# Setup storage
storage = FilesystemSnapshotStorage(
    base_path="./research-snapshots",
    enable_compression=False,
    pretty_json=True
)

# Define saga
class ResearchSaga(Saga):
    saga_name = "research"

    @action("step1")
    async def process_data(self, ctx):
        return {"processed": True}

    @compensate("step1")
    async def rollback_processing(self, ctx):
        pass

# Execute with full snapshots
saga = ResearchSaga(
    config=SagaConfig(
        replay_config=ReplayConfig(
            enable_snapshots=True,
            snapshot_strategy=SnapshotStrategy.BEFORE_EACH_STEP,
            retention_days=30,
        ),
        snapshot_storage=storage,
    )
)

context = await saga.run({"experiment_id": "exp-001"})

# Analyze snapshots
info = storage.get_storage_info()
print(f"Captured {info['total_snapshots']} snapshots")
print(f"Storage size: {info['total_size_mb']} MB")

# List snapshots
snapshots = await storage.list_snapshots(UUID(context["saga_id"]))  # a generated id is a UUID
for snapshot in snapshots:
    print(f"Step: {snapshot.step_name}, Status: {snapshot.status}")
```

#### Troubleshooting

##### Permission Errors

```python
# Ensure directory is writable
import os
os.makedirs("./snapshots", exist_ok=True)
os.chmod("./snapshots", 0o755)
```

##### Disk Space Issues

```python
# Enable compression
storage = FilesystemSnapshotStorage(
    base_path="./snapshots",
    enable_compression=True  # 60-80% savings
)

# Or clean up regularly
await storage.delete_expired_snapshots()
```

##### Performance Concerns

```python
# For better performance, use InMemory for tests
from sagaz.core.storage.backends.memory_snapshot import InMemorySnapshotStorage

test_storage = InMemorySnapshotStorage()  # Much faster

# Or upgrade to Redis/PostgreSQL for production
```

---

### 3. RedisSnapshotStorage

**Use Case:** Distributed systems, caching, TTL-based expiration

**Features:**
- Distributed snapshot storage
- Automatic TTL expiration
- Built-in compression (zstd)
- Sorted set indexing for fast queries
- Clustering support

**Requirements:**
```bash
pip install redis zstandard
```

**Example:**
```python
from sagaz.core.storage.backends.redis import RedisSnapshotStorage

storage = RedisSnapshotStorage(
    redis_url="redis://localhost:6379",
    key_prefix="saga:snapshot:",
    default_ttl=2592000,  # 30 days
    enable_compression=True,
    compression_level=3  # 1-22, higher = better compression
)

async with storage:
    await storage.save_snapshot(snapshot)
    latest = await storage.get_latest_snapshot(saga_id)
```

**Configuration:**
- `redis_url`: Redis connection string
- `key_prefix`: Namespace prefix for keys (default: "snapshot:")
- `default_ttl`: Default TTL in seconds (optional)
- `enable_compression`: Enable zstd compression (default: True)
- `compression_level`: Compression level 1-22 (default: 3)

**Performance:**
- Snapshot save: ~5-10ms
- Snapshot retrieval: ~3-5ms
- Compression ratio: ~70% (10KB → 3KB)

---

### 4. PostgreSQLSnapshotStorage

**Use Case:** ACID compliance, complex queries, audit requirements

**Features:**
- ACID-compliant transactions
- Full SQL querying capabilities
- Referential integrity
- Advanced indexing
- Backup/restore support

**Requirements:**
```bash
pip install asyncpg
```

**Schema:**
The storage backend automatically creates the required tables:

```sql
CREATE TABLE saga_snapshots (
    snapshot_id      UUID PRIMARY KEY,
    saga_id          UUID NOT NULL,
    saga_name        VARCHAR(255) NOT NULL,
    step_name        VARCHAR(255) NOT NULL,
    step_index       INTEGER NOT NULL,
    status           VARCHAR(50) NOT NULL,
    context          JSONB NOT NULL,
    completed_steps  JSONB NOT NULL,
    created_at       TIMESTAMPTZ DEFAULT NOW(),
    retention_until  TIMESTAMPTZ
);

CREATE TABLE saga_replay_log (
    replay_id        UUID PRIMARY KEY,
    original_saga_id UUID NOT NULL,
    new_saga_id      UUID NOT NULL,
    checkpoint_step  VARCHAR(255) NOT NULL,
    context_override JSONB,
    initiated_by     VARCHAR(255) NOT NULL,
    replay_status    VARCHAR(50) NOT NULL,
    error_message    TEXT,
    created_at       TIMESTAMPTZ DEFAULT NOW(),
    completed_at     TIMESTAMPTZ
);
```

**Example:**
```python
from sagaz.core.storage.backends.postgresql import PostgreSQLSnapshotStorage

storage = PostgreSQLSnapshotStorage(
    connection_string="postgresql://user:pass@localhost:5432/sagaz",
    pool_min_size=5,
    pool_max_size=20
)

async with storage:
    await storage.save_snapshot(snapshot)
    
    # Complex queries possible via SQL
    snapshots = await storage.list_snapshots(saga_id, limit=100)
```

**Configuration:**
- `connection_string`: PostgreSQL connection URL
- `pool_min_size`: Minimum connection pool size (default: 5)
- `pool_max_size`: Maximum connection pool size (default: 20)

**Performance:**
- Snapshot save: ~20-50ms (with indexes)
- Snapshot retrieval: ~10-30ms
- Batch operations: ~100-500ms (100 snapshots)

---

### 5. S3SnapshotStorage

**Use Case:** Large-scale storage, archival, multi-region deployments

**Features:**
- Unlimited scalability
- Built-in compression (zstd)
- Server-side encryption (SSE-S3)
- Lifecycle policies
- Cross-region replication
- Storage classes (STANDARD, STANDARD_IA, GLACIER)

**Requirements:**
```bash
pip install aioboto3 zstandard
```

**Example:**
```python
from sagaz.core.storage.backends.s3 import S3SnapshotStorage

storage = S3SnapshotStorage(
    bucket_name="my-saga-snapshots",
    region_name="us-east-1",
    prefix="production/snapshots/",
    enable_compression=True,
    enable_encryption=True,
    storage_class="STANDARD_IA"  # For infrequent access
)

async with storage:
    await storage.save_snapshot(snapshot)
    snapshot = await storage.get_snapshot(snapshot_id)
```

**Configuration:**
- `bucket_name`: S3 bucket name (required)
- `region_name`: AWS region (default: "us-east-1")
- `prefix`: Object key prefix (default: "snapshots/")
- `enable_compression`: Enable zstd compression (default: True)
- `compression_level`: Compression level 1-22 (default: 3)
- `enable_encryption`: Server-side encryption, SSE-S3, with AWS's keys (default: True)
- `storage_class`: S3 storage class (default: "STANDARD")
- `encryption`: Client-side encryption with your keys, as every backend takes it: see
  [Encryption at rest](#encryption-at-rest)

**Storage Classes:**
- `STANDARD`: General purpose, low latency
- `STANDARD_IA`: Infrequent access, lower cost
- `GLACIER`: Archive, very low cost, retrieval delay
- `GLACIER_DEEP_ARCHIVE`: Long-term archive, lowest cost

**Performance:**
- Snapshot save: ~100-300ms (with compression)
- Snapshot retrieval: ~50-150ms (depends on storage class)
- Compression ratio: ~70% (10KB → 3KB)

**Cost Optimization:**
Use S3 lifecycle policies to transition old snapshots:
```json
{
  "Rules": [{
    "Id": "ArchiveOldSnapshots",
    "Status": "Enabled",
    "Transitions": [
      {
        "Days": 90,
        "StorageClass": "STANDARD_IA"
      },
      {
        "Days": 365,
        "StorageClass": "GLACIER"
      }
    ]
  }]
}
```

---

## Compression

Redis and S3 backends support zstd compression to reduce storage costs and network bandwidth.
The filesystem backend uses optional gzip compression instead (`enable_compression=True`, `.json.gz` files).

**Compression Levels:**
- Level 1: Fastest, ~50% compression ratio
- Level 3: Balanced (default), ~70% compression ratio
- Level 10: Better compression, ~75% compression ratio
- Level 22: Maximum compression, ~80% compression ratio

**Benchmark (10KB snapshot):**
```
No compression:     10,240 bytes
zstd level 1:        5,120 bytes  (2x faster save/load)
zstd level 3:        3,072 bytes  (balanced)
zstd level 10:       2,560 bytes  (10% slower save)
zstd level 22:       2,048 bytes  (50% slower save)
```

**Recommendation:** Use level 3 for most cases, level 10 for high-volume storage.

---

## Encryption at rest

Every snapshot storage encrypts at rest when it has keys (#947): the snapshot's `context`
and the replay log's `context_override` are stored as AES-256-GCM ciphertext. The
encryption happens in `SnapshotStorage` itself, the same for every backend. It needs the
`encryption` extra:

```bash
pip install 'sagaz[encryption]'
```

Give the storage its keys with `encryption=`, or set `SAGAZ_SNAPSHOT_ENCRYPTION_KEYS`
(read when `encryption=` is not given: that is how the `sagaz replay` CLI and workers get
them):

```python
import os

from sagaz.core.storage.backends.filesystem_snapshot import FilesystemSnapshotStorage
from sagaz.core.storage.snapshot_encryption import SnapshotEncryption

encryption = SnapshotEncryption.from_spec(os.environ["SNAPSHOT_KEYS"])
storage = FilesystemSnapshotStorage(base_path="./snapshots", encryption=encryption)
```

```bash
# <key-id>:<base64 of a 32-byte key>, comma separated; the first one encrypts
export SAGAZ_SNAPSHOT_ENCRYPTION_KEYS="2026-12:$(head -c 32 /dev/urandom | base64)"
```

**Keys and rotation.** `SnapshotEncryption({"2026-12": new_key, "2026-06": old_key})`
takes 32-byte keys (raw bytes or base64 text). The first key encrypts new snapshots;
every key decrypts, by the key id stored with each ciphertext. To rotate, put the new key
first and keep the old one until the snapshots it encrypted have expired.

**What is encrypted.** The context (the JSON of it, compressed with zlib, then
encrypted) and the replay context override. The snapshot and saga ids, the saga and step
names, the status, the completed step names and the timestamps stay in the clear: the
backends index and query them. The snapshot and saga ids are authenticated with the
ciphertext, so a context copied into another snapshot does not decrypt. Encrypted data
does not compress, so the backends' own compression (`enable_compression`) gains little
on an encrypted context.

**Reading.** Reads return the decrypted snapshot. Snapshots written before encryption was
turned on, in plaintext, still read. Otherwise a read raises:

| Error | When |
|-------|------|
| `SnapshotKeyMissingError` | The snapshot is encrypted and the storage has no keys |
| `SnapshotDecryptionError` | Its key id is not configured, the key is wrong, or the data was altered |
| `MissingDependencyError` | Keys are configured and `cryptography` is not installed |
| `ValueError` | A key is not 32 bytes, or not valid base64 |

Both errors are in `sagaz.core.replay`; `SnapshotKeyMissingError` is a
`SnapshotDecryptionError`. Deleting a snapshot needs no key.

---

## Migration Between Backends

The storage transfer service (`sagaz.core.storage.transfer`) moves saga and outbox data,
not snapshots. Copy snapshots with the snapshot storage API, one saga at a time
(`saga_id`: the snapshot storage's UUID for the saga):

```python
from sagaz.core.storage.backends.redis import RedisSnapshotStorage
from sagaz.core.storage.backends.s3 import S3SnapshotStorage

# Source
redis_storage = RedisSnapshotStorage()

# Target
s3_storage = S3SnapshotStorage(bucket_name="snapshots-archive")

async with redis_storage, s3_storage:
    # Migrate all snapshots for a saga
    snapshots = await redis_storage.list_snapshots(saga_id)
    for snapshot in snapshots:
        await s3_storage.save_snapshot(snapshot)
```

---

## Monitoring & Metrics

Snapshot storages have no health check and expose no metrics of their own. Inspect them
with backend-specific calls:

```python
# Filesystem: counts and size on disk
if isinstance(storage, FilesystemSnapshotStorage):
    info = storage.get_storage_info()
    print(f"Snapshots: {info['total_snapshots']}, size: {info['total_size_bytes']}")

# Redis: the server's memory use
if isinstance(storage, RedisSnapshotStorage):
    info = await storage._get_redis().info("memory")
    print(f"Redis memory used: {info['used_memory_human']}")
```

---

## Best Practices

1. **Always use context managers** for proper connection cleanup:
   ```python
   async with storage:
       await storage.save_snapshot(snapshot)
   ```

2. **Set retention policies** to avoid unbounded growth:
   ```python
   config = ReplayConfig(retention_days=2555)  # 7 years for HIPAA
   ```

3. **Enable compression** for Redis and S3 to reduce costs:
   ```python
   storage = S3SnapshotStorage(bucket_name="snapshots", enable_compression=True)
   ```

4. **Use connection pooling** for PostgreSQL:
   ```python
   storage = PostgreSQLSnapshotStorage(
       "postgresql://user:pass@localhost/db",
       pool_min_size=10,
       pool_max_size=50
   )
   ```

5. **Monitor storage size** and implement cleanup:
   ```python
   deleted = await storage.delete_expired_snapshots()
   print(f"Cleaned up {deleted} expired snapshots")
   ```

---

## Troubleshooting

### Redis Connection Issues
```python
from sagaz.core.exceptions import MissingDependencyError

try:
    storage = RedisSnapshotStorage()
except MissingDependencyError as e:
    print(f"Install dependencies: pip install {e.package}")
```

### PostgreSQL Schema Issues
```python
# The schema is created on first use; to create the tables by hand:
pool = await storage._get_pool()
async with pool.acquire() as conn:
    await conn.execute(PostgreSQLSnapshotStorage.CREATE_TABLES_SQL)
```

### S3 Permissions
Ensure your AWS credentials have these permissions:
- `s3:PutObject`
- `s3:GetObject`
- `s3:DeleteObject`
- `s3:ListBucket`

---

## Security Considerations

### All backends
- Encrypt snapshots at rest: see [Encryption at rest](#encryption-at-rest)
- Keep the keys in a secret store, not next to the snapshots

### Redis
- Use TLS: `redis_url="rediss://..."`
- Enable authentication: Include password in URL
- Network isolation: Deploy in private subnet

### PostgreSQL
- Use SSL: `sslmode=require` in connection string
- Enable TDE (Transparent Data Encryption)
- Row-level security for multi-tenancy

### S3
- Enable SSE-S3 or SSE-KMS encryption
- Use bucket policies to restrict access
- Enable versioning for audit trail
- Configure CORS if accessing from web UI

---

## See Also

- [ADR-024: Saga Replay & Time-Travel](../../architecture/adr/adr-024-saga-replay.md)
- [Snapshot Storage Interface](https://github.com/brunolnetto/sagaz/blob/main/sagaz/core/storage/interfaces/snapshot.py)
- [Replay CLI Commands](https://github.com/brunolnetto/sagaz/blob/main/sagaz/cli/replay.py)
