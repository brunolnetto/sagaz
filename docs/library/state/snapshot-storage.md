# Snapshot storage

This guide shows how to choose and set up the storage of [replay](saga-replay.md)
snapshots, set with `SagaConfig(snapshot_storage=...)`. The storage also keeps the
replay log: each replay's checkpoint, override and outcome.

Replay snapshots are kept apart from the [saga log](unified-saga-log.md), which records
the run itself. The saga log's own snapshots, set with `snapshot_threshold`, are a
different thing, kept in the log.

## Choose a backend

| | In memory | Filesystem | Redis | PostgreSQL | S3 |
|---|---|---|---|---|---|
| Durability | None | Local disk | High | Very high | Very high |
| Scale | One process | One node | High | Good | Unlimited |
| Transactions (ACID) | No | No | No | Yes | No |
| Compression | No | gzip, opt-in | zstd | No | zstd |
| Encryption | With keys | With keys | With keys | With keys | With keys, plus SSE-S3 |
| Expiry | No | Manual | Native TTL | Manual | Lifecycle rules |
| Human-readable | No | JSON files | No | No | No |
| For production | No | No | Small to medium scale | Yes | Yes |

Use:

- **in memory** for tests, or **the filesystem** when you want to read the snapshots on
  disk;
- **Redis** in production at small to medium scale;
- **PostgreSQL** for compliance and audit;
- **S3** at large scale and for archives.

All backends have the same interface, so moving from one to another changes only how
you build the storage. Use each one as an async context manager, so it closes its
connections:

```python
async with storage:
    await storage.save_snapshot(snapshot)
```

The figures below for latency and compression are rough orders of magnitude, not the
result of a sagaz benchmark.

## Keep snapshots in memory

```python
from sagaz.core.storage.backends.memory_snapshot import InMemorySnapshotStorage

storage = InMemorySnapshotStorage()
```

It needs nothing else and is the fastest. Snapshots live in the process: they are lost
on restart, other processes cannot see them, and RAM limits how many you keep. The
`sagaz replay` CLI cannot read them.

## Keep snapshots in files

`FilesystemSnapshotStorage` writes each snapshot as a JSON file. Use it for local
development, tests, debugging and research, not in production: it runs on one node,
with no replication, and is slower than memory or a database.

```python
from sagaz import ReplayConfig, Saga, SagaConfig, SnapshotStrategy, action, compensate
from sagaz.core.storage.backends.filesystem_snapshot import FilesystemSnapshotStorage

storage = FilesystemSnapshotStorage(
    base_path="./dev-snapshots",
    enable_compression=False,
    pretty_json=True,
)


class PaymentSaga(Saga):
    saga_name = "payment"

    @action("authorize_payment")
    async def authorize(self, ctx): ...

    @compensate("authorize_payment")
    async def cancel_authorization(self, ctx): ...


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

| Argument | Default | Effect |
|-----------|---------|-------------|
| `base_path` | `"./saga-snapshots"` | Root directory |
| `enable_compression` | `False` | gzip each file (`.json.gz`), typically 60–80% smaller |
| `pretty_json` | `True` | Indent the JSON by 2 |

The files are laid out by saga:

```
dev-snapshots/
├── snapshots/
│   ├── {saga_id_1}/
│   │   ├── {snapshot_id_1}.json
│   │   └── {snapshot_id_2}.json
│   └── {saga_id_2}/
├── indexes/
│   └── {saga_id_1}.json  # the saga's snapshots, with timestamps
└── replays/
    └── {replay_id_1}.json
```

Read a snapshot with any JSON tool:
`cat dev-snapshots/snapshots/{saga_id}/{snapshot_id}.json | jq '.'`.

`get_storage_info()` reports the counts and the size on disk:

```python
info = storage.get_storage_info()
# {'storage_type': 'filesystem', 'base_path': '/path/to/snapshots',
#  'compression_enabled': False, 'total_sagas': 5, 'total_snapshots': 23,
#  'total_replays': 3, 'total_size_bytes': 145892, 'total_size_mb': 0.14}
```

Delete snapshots when you no longer need them:

```python
deleted = await storage.cleanup_saga(saga_id)          # every snapshot of one saga
expired = await storage.delete_expired_snapshots()     # those past retention_until
```

In tests, point it at a temporary directory:

```python
import tempfile
import pytest

@pytest.fixture
async def snapshot_storage():
    with tempfile.TemporaryDirectory() as tmp_dir:
        yield FilesystemSnapshotStorage(base_path=tmp_dir)
```

The directory must be writable. If disk space runs short, turn on compression or delete
expired snapshots regularly.

A runnable example is
[filesystem_snapshot_demo.py](https://github.com/brunolnetto/sagaz/blob/develop/examples/monitoring_and_observability/filesystem_snapshot_demo.py):
`python examples/monitoring_and_observability/filesystem_snapshot_demo.py`.

## Keep snapshots in Redis

Redis expires snapshots by itself, compresses them with zstd and indexes them in sorted
sets. It works on a cluster. Install `redis` and `zstandard`:

```python
from sagaz.core.storage.backends.redis import RedisSnapshotStorage

storage = RedisSnapshotStorage(
    redis_url="redis://localhost:6379",
    key_prefix="saga:snapshot:",
    default_ttl=2592000,       # 30 days
    enable_compression=True,
    compression_level=3,
)

async with storage:
    await storage.save_snapshot(snapshot)
    latest = await storage.get_latest_snapshot(saga_id)
```

| Argument | Default | Effect |
|---|---|---|
| `redis_url` | `"redis://localhost:6379"` | The server. Use `rediss://` for TLS, and put the password in the URL |
| `key_prefix` | `"snapshot:"` | Prefix of every key |
| `default_ttl` | `None` | Seconds before Redis expires a snapshot |
| `enable_compression` | `True` | Compress with zstd |
| `compression_level` | `3` | zstd level, 1 to 22 |

A save takes about 5–10 ms and a read 3–5 ms. Level 3 shrinks a 10 KB snapshot to about
3 KB. A missing `redis` package raises `MissingDependencyError`, whose `package` names
what to install.

## Keep snapshots in PostgreSQL

PostgreSQL gives transactions, SQL queries and the database's backups. Install
`asyncpg`:

```python
from sagaz.core.storage.backends.postgresql import PostgreSQLSnapshotStorage

storage = PostgreSQLSnapshotStorage(
    connection_string="postgresql://user:pass@localhost:5432/sagaz?sslmode=require",
    pool_min_size=5,
    pool_max_size=20,
)

async with storage:
    await storage.save_snapshot(snapshot)
    snapshots = await storage.list_snapshots(saga_id, limit=100)
```

`pool_min_size` and `pool_max_size` size the connection pool (defaults 5 and 20). A save
takes about 20–50 ms, a read 10–30 ms, and a batch of 100 snapshots 100–500 ms.

The storage creates its two tables on first use:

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

To create them by hand, run `PostgreSQLSnapshotStorage.CREATE_TABLES_SQL`:

```python
pool = await storage._get_pool()
async with pool.acquire() as conn:
    await conn.execute(PostgreSQLSnapshotStorage.CREATE_TABLES_SQL)
```

## Keep snapshots in S3

S3 scales without limit, compresses with zstd, encrypts on the server (SSE-S3) and
offers lifecycle rules, cross-region replication and storage classes. Install `aioboto3`
and `zstandard`:

```python
from sagaz.core.storage.backends.s3 import S3SnapshotStorage

storage = S3SnapshotStorage(
    bucket_name="my-saga-snapshots",
    region_name="us-east-1",
    prefix="production/snapshots/",
    enable_compression=True,
    enable_encryption=True,
    storage_class="STANDARD_IA",
)

async with storage:
    await storage.save_snapshot(snapshot)
    snapshot = await storage.get_snapshot(snapshot_id)
```

| Argument | Default | Effect |
|---|---|---|
| `bucket_name` | required | The bucket |
| `region_name` | `"us-east-1"` | The AWS region |
| `prefix` | `"snapshots/"` | Prefix of every object key |
| `enable_compression` | `True` | Compress with zstd |
| `compression_level` | `3` | zstd level, 1 to 22 |
| `enable_encryption` | `True` | Server-side encryption (SSE-S3), with AWS's keys |
| `storage_class` | `"STANDARD"` | `STANDARD`, `STANDARD_IA` (infrequent access), `GLACIER` or `GLACIER_DEEP_ARCHIVE` |
| `encryption` | from the environment | Client-side encryption with your keys: see [Encryption at rest](#encryption-at-rest) |

A save takes about 100–300 ms and a read 50–150 ms, depending on the storage class.
Objects in a `GLACIER` class must be restored before they can be read.

The credentials need `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject` and
`s3:ListBucket`. To cut costs, move old snapshots to cheaper classes with a lifecycle
rule:

```json
{
  "Rules": [{
    "Id": "ArchiveOldSnapshots",
    "Status": "Enabled",
    "Transitions": [
      {"Days": 90, "StorageClass": "STANDARD_IA"},
      {"Days": 365, "StorageClass": "GLACIER"}
    ]
  }]
}
```

## Choose a compression level

Redis and S3 compress with zstd. A higher level compresses more and saves more slowly:

| Level | 10 KB snapshot becomes | Speed |
|---|---|---|
| 1 | about 5 KB | about 2× faster save and load |
| 3 (default) | about 3 KB | balanced |
| 10 | about 2.5 KB | about 10% slower save |
| 22 | about 2 KB | about 50% slower save |

Level 3 suits most cases, and level 10 high-volume storage. The filesystem backend uses
gzip instead. An encrypted context does not compress, so compression gains little on
it.

## Encryption at rest

Every snapshot storage encrypts at rest when it has keys. The snapshot's `context` and
the replay log's `context_override` are stored as AES-256-GCM ciphertext. The encryption
happens in `SnapshotStorage` itself, the same for every backend. Install the extra:

```bash
pip install 'sagaz[encryption]'
```

Give the storage its keys with `encryption=`. Without it, the storage reads
`SAGAZ_SNAPSHOT_ENCRYPTION_KEYS`: that is how the `sagaz replay` CLI and workers get
them.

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

Keep the keys in a secret store, not next to the snapshots.

**Keys and rotation.** `SnapshotEncryption({"2026-12": new_key, "2026-06": old_key})`
takes 32-byte keys, as raw bytes or base64 text. The first key encrypts new snapshots.
Every key decrypts, chosen by the key id stored with each ciphertext. To rotate, put the
new key first. Keep the old one until the snapshots it encrypted have expired.

**What is encrypted.** The context is serialised to JSON, compressed with zlib, then
encrypted. The replay context override is encrypted too. These stay in the clear,
because the backends index and query them:

- the snapshot and saga ids;
- the saga and step names;
- the status and the completed step names;
- the timestamps.

The snapshot and saga ids are authenticated with the ciphertext, so a context copied
into another snapshot does not decrypt.

**Reading.** Reads return the decrypted snapshot. Plaintext snapshots, written before
encryption was turned on, still read. Otherwise a read raises:

| Error | When |
|-------|------|
| `SnapshotKeyMissingError` | The snapshot is encrypted and the storage has no keys |
| `SnapshotDecryptionError` | Its key id is not configured, the key is wrong, or the data was altered |
| `MissingDependencyError` | Keys are configured and `cryptography` is not installed |
| `ValueError` | A key is not 32 bytes, or not valid base64 |

Both snapshot errors are in `sagaz.core.replay`. `SnapshotKeyMissingError` is a
`SnapshotDecryptionError`. Deleting a snapshot needs no key.

## Copy snapshots to another backend

The storage transfer service (`sagaz.core.storage.transfer`) moves saga and outbox data,
not snapshots. Copy snapshots with the snapshot storage API, one saga at a time.
`saga_id` is the snapshot storage's UUID for the saga:

```python
from sagaz.core.storage.backends.redis import RedisSnapshotStorage
from sagaz.core.storage.backends.s3 import S3SnapshotStorage

redis_storage = RedisSnapshotStorage()
s3_storage = S3SnapshotStorage(bucket_name="snapshots-archive")

async with redis_storage, s3_storage:
    for snapshot in await redis_storage.list_snapshots(saga_id):
        await s3_storage.save_snapshot(snapshot)
```

The snapshot is copied, not moved.

### Keep recent snapshots in Redis and archive them in S3

Sagas write to Redis, which expires each snapshot. A scheduled job copies the snapshots
to S3 before Redis expires them:

```python
redis_storage = RedisSnapshotStorage(default_ttl=604800)  # 7 days
s3_storage = S3SnapshotStorage(
    bucket_name="snapshots-archive",
    storage_class="GLACIER",
    prefix="archive/snapshots/",
)

# Sagas use SagaConfig(snapshot_storage=redis_storage, ...). The scheduled job:
for snapshot in await redis_storage.list_snapshots(saga_uuid):
    await s3_storage.save_snapshot(snapshot)
```

S3 keeps each snapshot after Redis expires it. A replay from the `GLACIER` archive needs
the objects restored first.

## Watch the storage

Snapshot storages have no health check and expose no metrics of their own. Inspect them
with calls of each backend:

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

Set `ReplayConfig(retention_days=...)` so snapshots do not grow without bound, and run
`delete_expired_snapshots()` on the backends that do not expire them by themselves.

## Secure the backends

- **All:** encrypt snapshots at rest, as above.
- **Redis:** use TLS (`rediss://`), require a password, and keep the server in a
  private network.
- **PostgreSQL:** use SSL (`sslmode=require`), and consider transparent data encryption
  and row-level security for tenants.
- **S3:** use SSE-S3 or SSE-KMS, restrict access with bucket policies, and turn on
  versioning for an audit trail. Configure CORS only if a web UI reads the bucket.

The interface is
[`sagaz/core/storage/interfaces/snapshot.py`](https://github.com/brunolnetto/sagaz/blob/develop/sagaz/core/storage/interfaces/snapshot.py).
[ADR-024](../../architecture/adr/adr-024-saga-replay.md) explains the design.
