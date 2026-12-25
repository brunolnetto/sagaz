# Migrating to 3.0

sagaz 3.0.0 records every saga in the **unified saga log**
([ADR-041](../architecture/adr/adr-041-unified-saga-log.md)). The classic layout, which
kept a saga's state in a saga storage and its history in an optional event store, is
gone. This page lists what to change and how to move existing data over. The
decisions behind it are in the
[cutover plan](https://github.com/brunolnetto/sagaz/blob/develop/project/planning/unified-layout-cutover.md).

## What changes in your code

| 2.x | 3.0 |
|---|---|
| `SagaConfig(storage_layout="classic")` or `"legacy"`, or `Meta.storage_layout` | Remove it. Unified is the only layout: these values raise a `ValueError` that names this page. |
| `SagaConfig(storage_layout="unified", saga_log=...)` | `SagaConfig(saga_log=...)`. `storage_layout="unified"` is still accepted. |
| No `saga_log` | Sagas record on an in-memory log that belongs to the config and is lost on exit. In production, set `saga_log` to a store or a URL: `postgresql://`, `sqlite://<path>` or `redis://`. |
| `storage_strategy="event_sourced"`, `event_store=` (on `SagaConfig` or a saga's `Meta`) | Remove them. The log records every event, and the ADR-033 view (projections, snapshots, `sagaz event-log`) reads the log. Both fields are gone from `SagaConfig`: `event_store` and any `storage_strategy` but `"snapshot"` raise a `ValueError` that names this page; `storage_strategy="snapshot"`, the 2.x default, only warns (`DeprecationWarning`). `sagaz migrate unify` copies the `saga_events` and `saga_event_snapshots` tables. |
| `InMemoryEventStore`, `SQLiteEventStore`, `PostgreSQLEventStore`, `create_event_store` (`sagaz.core.storage.event_store`) | Read a saga's events from the log: `SagaLogEventStore(create_saga_log_store(url))` (`sagaz.core.storage.saga_log.event_store`). `SagaEventStore`, `SagaSnapshot` and the projections stay. |
| `EncryptedSagaStorage` around the saga storage | Wrap the log as well: `EncryptedSagaLogStore(log, provider)` encrypts each tenant's context, step results, event payloads and snapshots. |
| `SagaConfig.storage` | Still used for everything that is not a saga's state: run leases (`RecoveryWorker`), trigger slots, step idempotency keys, tenants, webhook status, manifests and versions. It no longer receives saga state, so a classic record does not move as the saga runs. |
| `SagaConfig.recovery_claim_lease`, `SAGAZ_RECOVERY_CLAIM_LEASE` | Remove them. Of two operators the log lets one win by a version check, so no claim record or lease is needed. |
| `saga.to_mermaid_with_execution(saga_id, storage)` | Pass the saga log: `saga.to_mermaid_with_execution(saga_id, log)`. |
| `resume_forward`, `resolve`, `resume_compensation`, `RecoveryWorker` on a 2.x record | They read the log only. Move the runs that are still open before upgrading (below). |
| `ChoreographyEngine(state="sqlite://...")` or `"postgresql://..."`, `SQLiteParticipantState`, `PostgreSQLParticipantState` | `ChoreographyEngine(saga_log="sqlite://...")` (or `postgresql://`, `redis://`). Events go out through the log's outbox: the engine's relay publishes them every `relay_interval` seconds, or call `await engine.relay.relay()`. `sagaz migrate unify` copies the `choreography_*` tables. |
| `UnifiedParticipantState` (`sagaz.choreography.state.unified`) | `SagaLogParticipantState` (`sagaz.choreography.state.saga_log`, or `sagaz.choreography.state`). |
| `ParticipantState.prune()` on a SQL state | The saga log keeps deliveries and finished transactions; there is no retention for them yet. |
| `ChoreographyTracker(bus, storage=...)`, or `ChoreographyTracker(bus, storage)` | `ChoreographyTracker(bus, saga_log=...)`, on the log the participants write, or no store to keep the statuses in memory. A storage raises a `ValueError` that names this page. The tracker reads the log, so it sees a status as soon as the log has it, possibly before the bus carries the event. `sagaz migrate unify` copies the tracker's `choreography` records. |
| `load_status(storage, correlation_id)` (`sagaz.choreography`, `sagaz.choreography.tracker`) | `status_from_log(log, correlation_id, completion_events)` (`sagaz.choreography.tracker`), or `await tracker.status(correlation_id)`. |
| `TRACKER_STORAGE_URL` in the choreography templates (`services.py`) | `SAGA_LOG_URL`, for participants and tracker alike: `local/choreography/` keeps the log in Redis, the other templates in PostgreSQL. |
| `ConsumerInbox(outbox_storage, "name")` | `ConsumerInbox(saga_log, "name")`: it deduplicates in the log's `saga_delivery`. An outbox storage raises a `TypeError`. `process_in_transaction` needs `PostgreSQLSagaLogStore`, and the handler's tables in its database; `process_idempotent` works on every log and takes `lease=` (default 5 minutes). `sagaz migrate unify` copies the `consumer_inbox` rows. |
| `PostgreSQLOutboxStorage.check_and_insert_inbox`, `update_inbox_duration`, `cleanup_inbox`, `inbox_transaction` | Removed. Use `ConsumerInbox`; for retention, `ConsumerInbox.cleanup_old_entries(days)` or `SagaLogStore.delete_deliveries(consumer_name, before)`. `consumer_inbox.processing_duration_ms` has no successor: read `sagaz_inbox_processing_duration_seconds`. |
| `SagaAnalyticsPipeline(storage)` (a saga storage or a `StorageManager`), `sagaz.analytics.sources.read_storage`, `bronze_records_from_storage` | `SagaAnalyticsPipeline(saga_log)`: the log is the only source, for orchestrated and choreographed transactions. A storage raises a `TypeError` that names this page; the two functions are gone (`read_saga_log` reads the log). Copy 2.x records, the tracker's `choreography` ones included, with `sagaz migrate unify`: the reports then match those 2.x gave, apart from timings. |
| `launch(storage=...)`, `AssetSource(storage=...)` (`sagaz.visualization.gradio`) | `launch(saga_log=...)`, `AssetSource(saga_log=...)`, a `SagaLogStore` or its URL. A storage raises a `ValueError` that names this page. |
| A saga id already used | Still raises `SagaAlreadyExistsError`, which is now checked in the log. `allow_rerun=True` runs the id again. |

## What changes on the command line

| 2.x | 3.0 |
|---|---|
| `sagaz saga show ID --storage-url URL` | `sagaz saga show ID --saga-log-url URL` (or `SAGAZ_SAGA_LOG_URL`) |
| `sagaz saga list --storage-url URL` | `sagaz saga list --saga-log-url URL` |
| `sagaz saga resolve ID --storage-url URL` | `sagaz saga resolve ID --saga-log-url URL`, or `--saga module:attr` |
| `sagaz event-log ID --event-store-url URL [--layout unified]` | `sagaz event-log ID --saga-log-url URL` |
| `sagaz monitor --storage-url URL` (web reports) | `sagaz monitor --saga-log-url URL`. The reports read the log; `--storage-url` still opens what the storage keeps, such as choreography manifests. |
| `sagaz monitor --ui gradio --storage-url URL` | `sagaz monitor --ui gradio --saga-log-url URL`. `--storage-url` alone is refused, naming this page. |
| `sagaz choreography status ID --storage-url URL`, `sagaz choreography list --storage-url URL` | `--saga-log-url URL` (or `SAGAZ_SAGA_LOG_URL`); give `--completion-event` to `status` for a transaction no tracker marked completed. |

## Moving existing data: a maintenance window

`sagaz migrate unify` copies the classic tables into the log: sagas and their steps, the
tracker's choreography records, the ADR-033 event store, participant state, consumer
inboxes and replay snapshots. It does not change the old tables, and running it again
adds nothing.

1. **Stop or drain the writers.** Start no new sagas, and let the running ones finish
   or stop them. `unify` copies what the tables hold when it runs: a saga still being
   written by a 2.x process is not followed afterwards.
2. **Back up the database.**
3. **Copy:** `sagaz migrate unify --source <storage URL> [--target <saga log URL>]`.
   Without `--target`, the log goes into the same database. It reads a batch at a time
   (`--batch-size`), reports progress on stderr, and then checks that everything is in
   the log (`--no-verify` skips the check). If the check fails, run it again: the copy
   finishes where it stopped.
4. **Upgrade every process to 3.0.0**, set `saga_log` to the log, and start them.
5. **Keep the old tables** until you no longer need them. sagaz never drops them. Once
   the check has passed and the backup is kept, drop them yourself, for example on
   PostgreSQL: `DROP TABLE sagas, saga_steps, saga_events, saga_event_snapshots,
   consumer_inbox, choreography_actions, choreography_transactions,
   choreography_deliveries, choreography_deadlines;`.

Redis users can run the same command: `--source redis://...` copies the classic Redis
records into a Redis saga log, on the same server unless `--target` names another.

Do not run 2.x and 3.0 processes against the same data at the same time: a 2.x process
writes saga state where 3.0 does not read it.
