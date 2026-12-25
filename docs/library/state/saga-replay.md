# Saga replay and time travel

This guide shows how to take snapshots of a saga, run a failed saga again from one of
its steps with a corrected context, and read a saga's state at a past moment. Use it to
reproduce failures, test compensations and debug production issues.
[ADR-024](../../architecture/adr/adr-024-saga-replay.md) explains the design.

## Take snapshots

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

A snapshot holds the saga's public context and the steps completed so far, in execution
order. The strategy says when a snapshot is taken:

| `snapshot_strategy` | A snapshot is taken |
|---|---|
| `BEFORE_EACH_STEP` | Before each step runs |
| `AFTER_EACH_STEP` | After each step completes |
| `ON_FAILURE` (default) | When a step fails, before compensation |
| `ON_COMPLETION` | When the saga completes |

`BEFORE_EACH_STEP` lets you replay from any step. Use it in development and for
critical sagas, and `ON_FAILURE` for the others.

How long snapshots are kept:

- `retention_days` expires them, 30 days by default. Choose it for your rules, such as
  7 years (2,555 days) for HIPAA or SOC 2.
- `max_snapshots_per_saga` caps the snapshots kept per saga. Each save deletes that
  saga's oldest snapshots beyond the cap. `None`, the default, keeps them all until they
  expire.

Other things to know:

- A snapshot that cannot be saved is logged, and the run goes on.
- Snapshot storage identifies a saga by a UUID. A saga id that is not a UUID, such as
  `"order-123"`, gets a stable UUID. `SagaReplay` and `SagaTimeTravel` take either form.
- The snapshot storage compresses, if you pass it `enable_compression=`. `ReplayConfig`
  has no compression setting.

Snapshots can be kept in memory, on the local filesystem, in Redis, in PostgreSQL or in
S3. [Snapshot storage](snapshot-storage.md) compares them and lists each one's options.

## Replay from a step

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

What to know:

- **A new run.** The replay runs under a new saga id. The original run does not change.
- **Adopted steps.** The steps the snapshot completed do not run again. If the replay
  fails later, they are compensated with the others.
- **After a rollback.** A run that failed compensated its completed steps, so their
  effects are gone. The snapshot still lists them as completed, and replaying from the
  failed step adopts them as done. Do that only if those effects still hold. Otherwise,
  replay from the first step whose effect was undone.
- **Override only what needs correcting.** `context_override` is merged into the
  snapshot's context. Replacing the whole context loses the rest.
- **Check the result.** Log `result.original_saga_id`, `result.checkpoint_step` and
  `result.error_message` when `result.replay_status` is not `"success"`.
- **Fix the cause first.** If an external service is still down, the replay fails
  again. Check it before you replay.
- **Without `SagaReplay`.** `await saga.run_from_snapshot(snapshot, context_override)`
  does the same from a snapshot you loaded. It returns and raises what `run()` does.

The factory receives the saga's name, and can be async. Pass it to `SagaReplay`, not to
`from_checkpoint()`:

```python
async def create_order_saga(saga_name: str) -> OrderSaga:
    inventory = await InventoryService.connect()
    payment = await PaymentGateway.connect()
    return OrderSaga(inventory, payment, config=config)

replay = SagaReplay("order-123", snapshot_storage, saga_factory=create_order_saga)
result = await replay.from_checkpoint(step_name="charge_payment")
```

### Check a replay first

A dry run checks that a snapshot exists before the step and merges the override into
its context. It runs nothing and needs no `saga_factory`:

```python
result = await replay.from_checkpoint(step_name="charge_payment", dry_run=True)
```

It raises `SnapshotNotFoundError` when there is no snapshot. To see which steps have
one:

```python
checkpoints = await SagaReplay("order-123", snapshot_storage).list_available_checkpoints()
```

An empty list means the snapshots expired or were never taken.

### Replay many failed sagas

When a payment gateway failed for many orders, list the rolled-back sagas from the saga
log and replay each one with a backup gateway:

```python
failed = await log.list_transactions(flow="order", status="rolled_back", limit=2000)

for transaction in failed:
    replay = SagaReplay(
        transaction.transaction_id,
        snapshot_storage,
        saga_factory=lambda saga_name: OrderSaga(config=config),
    )
    await replay.from_checkpoint(
        step_name="charge_payment",
        context_override={"payment_gateway": "backup_gateway_url"},
    )
```

The snapshot storage cannot list sagas: it lists the snapshots of one saga only.

### Test a compensation

`from_checkpoint()` has no option to force a failure. Make the step fail through the
context your saga reads, against test doubles rather than production services. Here a
test double of the shipping service checks a flag:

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

assert await inventory_service.check_released(order_id)
assert await payment_service.check_refunded(order_id)
```

## Read the state at a past moment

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

An auditor's question, such as the state of a consent saga on a given date, is one
`get_state_at()` call. `state` also has `saga_id`, `timestamp` and `status`.

## Use the command line

The `sagaz replay` commands read the snapshots your sagas wrote. Point `--storage` and
`--storage-url` at the same snapshot storage: `redis`, `postgres`, or a `filesystem`
directory, `./saga-snapshots` by default. The CLI cannot read an in-memory snapshot
storage, which lives in the process that took the snapshots.

A replay runs the saga again, so the CLI must build it. `--saga module:attribute` names
the saga class, or a factory `(saga_name) -> saga` that adds its steps. The factory can
be sync or async.

```bash
# Replay from a step
sagaz replay run 3f2c9a7e-0b1d-4c6e-9a51-6d2f0e8b7c41 \
  --from-step charge_payment \
  --override payment_token=new_token \
  --storage redis \
  --storage-url redis://localhost:6379 \
  --saga myapp.sagas:build_order_saga

# Check without running; no --saga needed
sagaz replay run 3f2c9a7e-0b1d-4c6e-9a51-6d2f0e8b7c41 \
  --from-step charge_payment \
  --storage-url ./saga-snapshots \
  --dry-run

# The state at a moment
sagaz replay time-travel abc-123 --at "2024-12-15T10:30:00Z" --format json
# {"saga_id": "abc-123", "status": "executing",
#  "completed_steps": ["reserve_inventory", "charge_payment"], "context": {...}}

# The state changes of a saga, optionally in a time range
sagaz replay list-changes abc-123 --limit 50
sagaz replay list-changes abc-123 --after "2024-12-15T00:00:00Z" --before "2024-12-15T23:59:59Z"
```

Every command exits non-zero when it fails. `sagaz replay --help` lists every option.

## Encrypt snapshots {#context-encryption}

The snapshot storage encrypts snapshots at rest when it has keys. Every backend encrypts
each snapshot's `context` and each replay log's `context_override` with AES-256-GCM.
Pass the keys to the storage, or set `SAGAZ_SNAPSHOT_ENCRYPTION_KEYS` for every process
that writes or reads snapshots, the `sagaz replay` CLI included:

```python
from sagaz.core.storage.snapshot_encryption import SnapshotEncryption

storage = RedisSnapshotStorage(
    "redis://localhost:6379",
    encryption=SnapshotEncryption({"2026-12": new_key, "2026-06": old_key}),
)
```

Reads decrypt, so `SagaReplay`, `SagaTimeTravel` and `run_from_snapshot()` see the plain
context. Without keys, nothing is encrypted.
[Encrypt snapshots at rest](snapshot-storage.md#encryption-at-rest) gives the key
format, rotation and the errors.

`ComplianceManager.encrypt_context()` is a separate, field-level tool, for data you hand
to other systems:

- It encrypts the values of sensitive keys, such as `password`, `token`, `ssn` and
  `card`, with AES-256-GCM.
- `ComplianceConfig(enable_encryption=True)` requires `encryption_key`, as
  `"<key-id>:<base64 32-byte key>"` entries. The first entry encrypts, and all of them
  decrypt.
- A passphrase is refused. To read values encrypted with one, add the entry that
  `passphrase_key(<passphrase>)` returns after your key.
- Values that old releases XOR-obfuscated still decrypt, with a `DeprecationWarning`.
- `ComplianceConfig` does not configure snapshot encryption, and has no
  `sensitive_fields` option.
