# Saga Replay & Time-Travel - Getting Started

## Overview

Saga Replay enables you to reproduce failed sagas, test compensation logic, and debug production issues by replaying execution from any checkpoint with modified context.

## Quick Start

### 1. Enable Snapshots

Give the saga's configuration a `ReplayConfig` and a snapshot storage:

```python
from sagaz import ReplayConfig, Saga, SagaConfig, SnapshotStrategy, action, compensate
from sagaz.core.storage.backends.memory_snapshot import InMemorySnapshotStorage

snapshots = InMemorySnapshotStorage()
config = SagaConfig(
    replay_config=ReplayConfig(
        enable_snapshots=True,
        snapshot_strategy=SnapshotStrategy.BEFORE_EACH_STEP,
        retention_days=30,
    ),
    snapshot_storage=snapshots,
)


class OrderSaga(Saga):
    saga_name = "order"

    @action("reserve_inventory")
    async def reserve(self, ctx): ...

    @compensate("reserve_inventory")
    async def release(self, ctx): ...

    @action("charge_payment", depends_on=["reserve_inventory"])
    async def charge(self, ctx): ...

    @action("ship_order", depends_on=["charge_payment"])
    async def ship(self, ctx): ...


await OrderSaga(config=config).run({"order_id": "123", "amount": 99.99}, saga_id="order-123")
```

A snapshot holds the saga's context and the steps completed so far, in execution order.
The strategy says when one is taken:

| `snapshot_strategy` | A snapshot is taken |
|---|---|
| `BEFORE_EACH_STEP` | Before each step runs |
| `AFTER_EACH_STEP` | After each step completes |
| `ON_FAILURE` (default) | When a step fails, before compensation |
| `ON_COMPLETION` | When the saga completes |

The snapshot storage compresses, from its own `enable_compression=`: gzip files for
`FilesystemSnapshotStorage`, zstd for `RedisSnapshotStorage` and `S3SnapshotStorage`
(see [Snapshot storage](snapshot-storage.md)). `ReplayConfig` has no compression setting:
the 2.x `compression=`, which nothing read, is refused since 3.0.

`ReplayConfig.max_snapshots_per_saga` caps the snapshots kept per saga: each save
deletes that saga's oldest snapshots beyond the cap (#962). `None`, the default, keeps
them all until `retention_days` expires them.

A snapshot that cannot be saved is logged, and the run goes on. Snapshot storage
identifies a saga by a UUID: a saga id that is not one (`"order-123"`) gets a stable
UUID, and `SagaReplay` and `SagaTimeTravel` take either form.

### 2. Replay from Checkpoint

If the saga fails, replay it from a step, with a corrected context:

```python
from sagaz.core.replay.saga_replay import SagaReplay

replay = SagaReplay(
    "order-123",                                         # the run that failed
    snapshots,
    saga_factory=lambda saga_name: OrderSaga(config=config),
)
result = await replay.from_checkpoint(
    step_name="charge_payment",
    context_override={"payment_token": "corrected_token_xyz"},
)

if result.replay_status == "success":
    print(f"Replay succeeded! New saga ID: {result.new_saga_id}")
else:
    print(f"Replay failed: {result.error_message}")
```

- **A new run:** the replay runs under a new saga id; the original run is not changed.
- **Adopted steps:** the steps the snapshot completed are not run again. If the replay
  fails later, they are compensated with the others.
- **After a rollback:** a run that failed compensated its completed steps, so their
  effects are gone, while the snapshot still lists them as completed. Replaying from the
  failed step adopts them as done. Do that only if those effects still hold; otherwise
  replay from the first step whose effect was undone.
- **What a snapshot holds:** the saga's public context, without the engine's own
  bookkeeping keys.
- **Without `SagaReplay`:** `await saga.run_from_snapshot(snapshot, context_override)`
  does the same from a snapshot you loaded, and returns and raises what `run()` does.
- **The classic engine:** a factory may also return a classic `sagaz.core.saga.Saga`
  (deprecated since 2.6.0), replayed with its `execute_from_snapshot`.

### 3. Query Historical State

Read the saga's state at a point in time:

```python
from datetime import UTC, datetime

from sagaz.core.replay.time_travel import SagaTimeTravel

travel = SagaTimeTravel("order-123", snapshots)
state = await travel.get_state_at(datetime(2024, 12, 15, 10, 30, tzinfo=UTC))

if state:
    print(f"Step: {state.current_step}")
    print(f"Completed steps: {state.completed_steps}")
    print(f"Context at that time: {state.context}")
```

## CLI Usage

The CLI reads the snapshots your sagas wrote: point `--storage` and `--storage-url` at
the same snapshot storage (`redis`, `postgres`, or a `filesystem` directory, the
default `./saga-snapshots`). An in-memory snapshot storage lives in the process that took
the snapshots, so the CLI cannot read it.

### Replay Command

Replaying runs the saga again, so the CLI needs to build it: `--saga module:attribute`
names the saga class, or a factory `(saga_name) -> saga` (sync or async) that adds its
steps.

```bash
# Replay from checkpoint
sagaz replay run 3f2c9a7e-0b1d-4c6e-9a51-6d2f0e8b7c41 \
  --from-step charge_payment \
  --override payment_token=new_token \
  --storage redis \
  --storage-url redis://localhost:6379 \
  --saga myapp.sagas:build_order_saga

# Dry-run mode (validate without executing; no --saga needed)
sagaz replay run 3f2c9a7e-0b1d-4c6e-9a51-6d2f0e8b7c41 \
  --from-step charge_payment \
  --storage-url ./saga-snapshots \
  --dry-run
```

Every command exits non-zero when it fails.

### Time-Travel Query

```bash
# Query state at specific time
sagaz replay time-travel abc-123 \
  --at "2024-12-15T10:30:00Z" \
  --format json

# Output:
# {
#   "saga_id": "abc-123",
#   "status": "executing",
#   "completed_steps": ["reserve_inventory", "charge_payment"],
#   "context": {...}
# }
```

### List State Changes

```bash
# List all state changes for a saga
sagaz replay list-changes abc-123 --limit 50

# Filter by time range
sagaz replay list-changes abc-123 \
  --after "2024-12-15T00:00:00Z" \
  --before "2024-12-15T23:59:59Z"
```

## Storage Backends

Snapshots can be kept in memory, on the local filesystem, in Redis, PostgreSQL or S3.
See [Snapshot Storage](snapshot-storage.md) for the comparison table and each backend's options.

## Common Patterns

### Pattern 1: Debug Production Failures

**Scenario:** Payment gateway fails for 1,500 orders during outage.

```python
from sagaz import SagaStatus

# Find failed sagas: the saga storage lists them by status (snapshot storage
# lists the snapshots of one saga only)
failed_sagas = await saga_storage.list_sagas(
    status=SagaStatus.ROLLED_BACK, saga_name="order", limit=2000
)

# Replay each with backup gateway
for saga in failed_sagas:
    replay = SagaReplay(
        saga["saga_id"],
        snapshot_storage,
        saga_factory=lambda saga_name: OrderSaga(config=config),
    )
    await replay.from_checkpoint(
        step_name="charge_payment",
        context_override={
            "payment_gateway": "backup_gateway_url"
        }
    )
```

### Pattern 2: Test Compensation Logic

**Scenario:** Need to verify rollback behavior without production impact.

`from_checkpoint()` has no option to force a failure. Make the step fail through the
context your saga reads (here, a flag a test double of the shipping service checks),
against test doubles rather than production services:

```python
replay = SagaReplay(
    "order-123",
    snapshot_storage,
    saga_factory=lambda saga_name: OrderSaga(config=test_config),  # wired to test doubles
)
result = await replay.from_checkpoint(
    step_name="ship_order",
    context_override={"test_mode": True, "fail_shipping": True},
)
assert result.replay_status == "failed"

# Verify compensations executed correctly
assert await inventory_service.check_released(order_id)
assert await payment_service.check_refunded(order_id)
```

### Pattern 3: Compliance Audit

**Scenario:** HIPAA auditor asks for patient consent saga state on specific date.

```python
# Time-travel to audit date
travel = SagaTimeTravel("patient-consent-789", snapshot_storage)
state = await travel.get_state_at(datetime(2024, 7, 15, 14, 30, tzinfo=UTC))

# Generate audit report
audit_report = {
    "saga_id": state.saga_id,
    "timestamp": state.timestamp,
    "status": state.status,
    "patient_id": state.context["patient_id"],
    "consent_given": state.context["consent_status"],
    "hipaa_compliance": True
}
```

## Advanced Features

### Dry-Run Validation

Test replay without executing:

```python
result = await replay.from_checkpoint(
    step_name="charge_payment",
    dry_run=True  # Only validate, don't execute
)

if result.replay_status == "success":  # a snapshot exists for the step
    # Proceed with actual replay
    pass
```

A dry run only checks that a snapshot exists before the step and merges the override
into its context; it raises `SnapshotNotFoundError` when there is none. It does not need
a `saga_factory`.

### Context Encryption

Snapshots are encrypted at rest by the snapshot storage, when it has keys: every
backend (in-memory, filesystem, Redis, PostgreSQL, S3) encrypts each snapshot's
`context` and each replay log's `context_override` with AES-256-GCM. Pass the keys to the
storage, or set `SAGAZ_SNAPSHOT_ENCRYPTION_KEYS` for every process that writes or reads
snapshots (the saga's, the `sagaz replay` CLI's):

```python
from sagaz.core.storage.snapshot_encryption import SnapshotEncryption

storage = RedisSnapshotStorage(
    "redis://localhost:6379",
    encryption=SnapshotEncryption({"2026-12": new_key, "2026-06": old_key}),
)
```

Reads decrypt, so `SagaReplay`, `SagaTimeTravel` and `run_from_snapshot()` see the plain
context. Without keys nothing is encrypted. See
[Encryption at rest](snapshot-storage.md#encryption-at-rest) for the key format,
rotation and the errors.

`ComplianceManager.encrypt_context()` is a separate, field-level tool: it encrypts the
values of sensitive keys (`password`, `token`, `ssn`, `card`, ...) with AES-256-GCM, for
data you hand to other systems. `ComplianceConfig(enable_encryption=True)` requires
`encryption_key`, given as `"<key-id>:<base64 32-byte key>"` entries (the first encrypts,
all decrypt). A passphrase is refused since 3.0: to read values 2.x encrypted with one, add
the entry `passphrase_key(<passphrase>)` returns after your key. Values that releases before
2.7.0 XOR-obfuscated still decrypt, with a `DeprecationWarning`. `ComplianceConfig` does not
configure snapshot encryption, and has no `sensitive_fields` option.

### Async Saga Factory

For complex saga instantiation, the factory can be async. It receives the saga's name
and is passed to `SagaReplay`, not to `from_checkpoint()`:

```python
async def create_order_saga(saga_name: str) -> OrderSaga:
    # Load dependencies, validate input, etc.
    inventory = await InventoryService.connect()
    payment = await PaymentGateway.connect()

    return OrderSaga(inventory, payment, config=config)

# Use in replay
replay = SagaReplay("order-123", snapshot_storage, saga_factory=create_order_saga)
result = await replay.from_checkpoint(step_name="charge_payment")
```

## Best Practices

### 1. Snapshot Strategy

- **Development/Testing:** `"before_each_step"` for maximum replay flexibility
- **Production:** `"before_each_step"` for critical sagas, `"on_failure"` for others

### 2. Retention Policy

- **HIPAA/SOC2:** 7 years (2,555 days)
- **Standard:** 30-90 days
- **Development:** 7 days

### 3. Context Overrides

Only override fields that need correction:

```python
# Good: Surgical override
context_override={"payment_token": "new_token"}

# Bad: Full context replacement (loses other data)
context_override={...full_context...}
```

### 4. Error Handling

Always check replay result:

```python
result = await replay.from_checkpoint(...)

if result.replay_status != "success":
    logger.error(
        f"Replay of {result.original_saga_id} from {result.checkpoint_step} failed: "
        f"{result.error_message}"
    )
    # Alert ops team, retry, or escalate
```

## Troubleshooting

### "Snapshot not found"

**Cause:** Snapshots may have been deleted or expired.

**Solution:**
```python
# Check if snapshots exist (SagaReplay maps the saga id to the storage's UUID)
checkpoints = await SagaReplay("order-123", snapshot_storage).list_available_checkpoints()
if not checkpoints:
    # Saga too old or snapshots disabled
    pass
```

### "Context override failed"

**Cause:** Invalid context data type or missing required fields.

**Solution:**
```python
# Validate context before replay
result = await replay.from_checkpoint(
    step_name="charge_payment",
    dry_run=True  # Validate first
)
```

### "Replay succeeded but saga still failing"

**Cause:** Original issue may still exist (e.g., external service down).

**Solution:** Verify external dependencies before replay:
```python
# Check dependencies first
if not await payment_gateway.health_check():
    raise Exception("Payment gateway still unavailable")

# Then replay
result = await replay.from_checkpoint(...)
```

## Next Steps

- [Snapshot Storage](snapshot-storage.md) - Choose the right backend
- [CLI Usage](#cli-usage) - The `sagaz replay` commands (`sagaz replay --help` lists every option)
- [ADR-024](../../architecture/adr/adr-024-saga-replay.md) - Design decisions
