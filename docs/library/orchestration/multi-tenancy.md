# Multi-tenancy

This guide shows how to run one sagaz deployment for many isolated tenants:

- each tenant sees only its own sagas and outbox events;
- quotas limit what a tenant can consume;
- PostgreSQL enforces the isolation with row-level security.

[ADR-020](../../architecture/adr/adr-020-multi-tenancy.md) explains the design.

## Run a saga as a tenant

```python
from sagaz import Saga, action
from sagaz.core.tenant import TenantContext, TenantQuotas

class OrderSaga(Saga):
    @action("charge")
    async def charge(self, ctx):
        ...  # ctx["tenant_id"] == "acme"

acme = TenantContext("acme", plan="premium", quotas=TenantQuotas(max_concurrent_sagas=50))
await OrderSaga().run({"order_id": "o-1"}, tenant=acme)
```

While the saga runs, every storage read and write is scoped to `acme`. The tenant's
quotas apply, and `ctx["tenant_id"]` is set. An initial context that already names a
*different* tenant is rejected.

A `SagaOrchestrator` runs every saga it is given as its tenant, and tracks their
outcome:

```python
from sagaz.core.execution.orchestrator import SagaOrchestrator

orchestrator = SagaOrchestrator(tenant="acme", tenant_registry=registry)
await orchestrator.run(OrderSaga(), {"order_id": "o-1"})   # a sagaz.Saga
await orchestrator.get_statistics()
```

Any other code, such as a request handler that reads the saga log, can open a scope
itself:

```python
from sagaz.core.tenant import tenant_scope

with tenant_scope("acme"):
    run = await log.get_transaction(saga_id)  # None if it belongs to another tenant
```

The scope is a `contextvars.ContextVar`, so concurrent asyncio tasks each keep their
own tenant. The previous tenant comes back when the block exits, even on error.

## Choose tenant ids

A tenant id has 1 to 63 characters: lowercase letters, digits, `-`, `_` and `.`. It
starts with a letter or a digit, as in `acme` or `acme-corp_eu.1`. This format is safe in
Redis keys and PostgreSQL settings. Any other id raises `InvalidTenantIdError`.

## Run without tenants

Code that never sets a tenant runs as the **`default`** tenant. Records written without a
tenant belong to `default`: PostgreSQL rows have `tenant_id = 'default'`, and Redis keys
of the default tenant have no tenant prefix. A single-tenant deployment sees no
difference.

## Register tenants and set quotas {#registry-and-quotas}

`TenantRegistry` stores the tenants with their plan, quotas and status. Keep it in the
saga storage so every process sees the same tenants:

```python
from sagaz.core.config import SagaConfig, configure
from sagaz.core.tenant import TenantRegistry

registry = await TenantRegistry.from_storage(storage)
configure(SagaConfig(storage=storage, tenant_registry=registry))

await OrderSaga().run(ctx, tenant="acme")  # resolved through the registry
```

With a registry configured, an unregistered tenant id raises `TenantNotFoundError`, and a
suspended tenant raises `TenantSuspendedError`.

| Quota | Effect |
|---|---|
| `max_concurrent_sagas` | Sagas of the tenant running at once **in this process**; one more raises `QuotaExceededError` |
| `max_step_duration_seconds` | Lowers every step and compensation timeout to this value |
| `max_retries` | Lowers every step's and compensation's retry count to this value |

`None` means unlimited. Concurrency is counted per process. For a global bound across
workers, put a shared limiter in front of saga submission.

Choreographed participants use the same registry and quotas. Pass
`ChoreographyEngine(tenant_registry=...)`, or let the engine take the configured one.
[Check each event's tenant](../choreography/security.md#check-each-events-tenant) says
how a participant treats an unknown tenant and a delivery over the quota.

## Manage tenants from the command line

```bash
export SAGAZ_STORAGE_URL=postgresql://user:pass@db/sagas   # or --storage-url

sagaz tenant create acme --plan premium --max-concurrent-sagas 50
sagaz tenant quota acme --max-step-duration 30 --max-retries 2
sagaz tenant quota acme              # show
sagaz tenant quota acme --clear      # unlimited
sagaz tenant suspend acme            # stop it from running sagas
sagaz tenant activate acme
sagaz tenant list
sagaz tenant delete acme --yes       # removes the registration, not the tenant's data
```

## How each backend isolates tenants

| Backend | Isolation |
|---|---|
| PostgreSQL | A `tenant_id` column on every saga log, storage and outbox table, and a **row-level security** policy on `app.tenant_id`. sagaz sets `app.tenant_id` on every pooled connection it acquires. Queries also filter by tenant. |
| Redis | Keys of tenant `T` live under `sagaz:T:…`. The default tenant's keys have no prefix. |
| SQLite | `tenant_id` column with an idempotent migration, and tenant filters. |
| In-memory | Records partitioned by tenant. |

**PostgreSQL superusers and roles with `BYPASSRLS` ignore row-level security.** Run the
application with an ordinary role, so the database itself enforces isolation. The tenant
filters in sagaz's queries isolate tenants even without row-level security. Row-level
security also protects against queries outside sagaz.

## Run infrastructure across tenants: the system scope

Some components must see every tenant: the outbox worker, storage transfers and
migrations, and analytics. They run inside `system_scope()`:

```python
from sagaz.core.tenant import system_scope

with system_scope():
    async for record in storage.export_all():  # every tenant, each record with its tenant_id
        ...
```

`sagaz migrate run` and `sagaz migrate status` run in the system scope. They move every
tenant's records into the same tenant on the target. `TransferService` and
`SagaStorageMigrator`, called from your own code, follow your scope. Without
`system_scope()` they move only the current tenant, or `default` if none is set.

sagaz keeps its own records, such as the tenant registry, in the saga storage under
names that start with `__sagaz_`. `cleanup_completed_sagas` never deletes them.

The outbox worker always runs in the system scope. Each event carries its `tenant_id`,
and the worker passes it along with the published message. Tenant-facing outbox reads,
such as DLQ listing and requeue, stay restricted to the current tenant.

## Encrypt each tenant's data

Wrap the saga log to encrypt each tenant's data with that tenant's own key
(AES-256-GCM). Install the extra with `pip install 'sagaz[encryption]'`, and add
`sagaz[aws]` for KMS.

```python
from sagaz.core.tenant.encryption import EncryptedSagaLogStore, EnvKeyProvider

log = EncryptedSagaLogStore(PostgreSQLSagaLogStore(url), EnvKeyProvider())
configure(SagaConfig(saga_log=log, tenant_registry=registry))
```

Sagas run unchanged, and the log returns plaintext. `EncryptedSagaStorage` does the
same for what the saga storage keeps.

**What is encrypted:** a transaction's `context`, each step's `result`, every event
payload and every snapshot.

**What stays in plaintext**, because the log's own logic, listings and recovery need it:
ids, flows, statuses, versions, participants, activity names and errors, event types and
times, deadlines and deliveries.

Exports through `read_committed`, and so to Fluss and Iceberg, carry the ciphertext.
Outbox payloads are not encrypted, because brokers and consumers read them. Leave
secrets out of event payloads.

### Key providers

| Provider | Keys | Notes |
|---|---|---|
| `EnvKeyProvider()` | `SAGAZ_TENANT_KEY_<TENANT>` per tenant, or one `SAGAZ_TENANT_MASTER_KEY` from which each tenant's key is derived (HKDF-SHA256) | Base64 32-byte keys. `<TENANT>` is the id upper-cased, with every character outside `A-Z0-9` replaced by `_` (`acme-eu` → `SAGAZ_TENANT_KEY_ACME_EU`) |
| `AwsKmsKeyProvider("alias/sagaz-{tenant_id}")` | One KMS key per tenant; data keys from `GenerateDataKey` | The encryption context `{"sagaz:tenant": <tenant>}` makes KMS refuse to unwrap a tenant's data key for another tenant |
| `VaultTransitKeyProvider(url, token)` | One Transit key per tenant (`sagaz-<tenant>`), data keys from `transit/datakey` | Defaults to `VAULT_ADDR` / `VAULT_TOKEN`. Create the keys yourself: `vault write -f transit/keys/sagaz-acme` |

Generate a key with `python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`.

**Rotate environment keys** by listing several as `new-id:<key>,old-id:<key>`. The
first one encrypts, and all of them decrypt. A record is re-encrypted with the new key
the next time it is saved. With KMS or Vault, rotate the tenant's key in the service. The
stored wrapped data keys keep working.

**Failure is closed.** A tenant without a key cannot write: `TenantKeyError` is raised
and nothing is stored in plaintext. Each ciphertext is bound to its tenant, saga and
field. A ciphertext copied into another tenant's row raises `TenantDecryptionError`
instead of decrypting.

**Caching.** KMS and Vault data keys are reused for 5 minutes or 100,000 encryptions
(`data_key_ttl`, `max_key_uses`). Unwrapped keys are cached, so sagaz calls the key
service once per data key, not once per record.

**Data written without encryption** stays readable as it is. What is written after you
wrap the log is encrypted. `sagaz migrate` copies ciphertext as it is, so the target
needs the same keys.

## Performance

Running sagas as many tenants instead of one costs little. The
[multi-tenancy overhead benchmark](../../operations/performance/tenancy-overhead.md) gives:

- measured numbers on every backend;
- the cost of PostgreSQL row-level security and of the per-connection `set_config`;
- how to run the full configuration of 1000 tenants × 10 concurrent sagas yourself.
