# Migrating to 3.0

sagaz 3.0.0 records every saga in the **unified saga log**
([ADR-041](../architecture/adr/adr-041-unified-saga-log.md)). The classic layout, which
kept a saga's state in a saga storage and its history in an optional event store, is
gone. This page lists what to change in your code, then the runbook that moves an
existing deployment's data over ([the cutover runbook](#the-cutover-runbook)). The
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
| `ParticipantState.prune()` on a SQL state | `SagaLogParticipantState.prune(older_than, participant=None)` deletes handled deliveries finished before the cutoff, in the current tenant. It keeps transactions, activities and events: they are the log's history (export them with `sagaz analytics export`). |
| `ChoreographyTracker(bus, storage=...)`, or `ChoreographyTracker(bus, storage)` | `ChoreographyTracker(bus, saga_log=...)`, on the log the participants write, or no store to keep the statuses in memory. A storage raises a `ValueError` that names this page. The tracker reads the log, so it sees a status as soon as the log has it, possibly before the bus carries the event. `sagaz migrate unify` copies the tracker's `choreography` records. |
| `completion_events=` on `ChoreographyEngine` or `ChoreographyTracker` | Declare them on the protocol: `Choreography(..., completion_events={...})`, and pass `choreography=` to the engine and the tracker. |
| `load_status(storage, correlation_id)` (`sagaz.choreography`, `sagaz.choreography.tracker`) | `status_from_log(log, correlation_id, completion_events)` (`sagaz.choreography.tracker`), or `await tracker.status(correlation_id)`. |
| `TRACKER_STORAGE_URL` in the choreography templates (`services.py`, `python services.py <role>`) | The services are FastAPI apps in `services/` (`uvicorn <service>:app`), each with its own `SAGA_LOG_URL`: a Redis database per service in `local/choreography/`, a PostgreSQL database per service in the others. Transactions begin on the `orders` service (`POST /orders`); the tracker keeps statuses in memory and serves them on `GET /transactions/{id}`. Start again with `docker compose down -v`: the databases are created with the data volume. |
| `ConsumerInbox(outbox_storage, "name")` | `ConsumerInbox(saga_log, "name")`: it deduplicates in the log's `saga_delivery`. An outbox storage raises a `TypeError`. `process_in_transaction` needs `PostgreSQLSagaLogStore`, and the handler's tables in its database; `process_idempotent` works on every log and takes `lease=` (default 5 minutes). `sagaz migrate unify` copies the `consumer_inbox` rows. |
| `PostgreSQLOutboxStorage.check_and_insert_inbox`, `update_inbox_duration`, `cleanup_inbox`, `inbox_transaction` | Removed. Use `ConsumerInbox`; for retention, `ConsumerInbox.cleanup_old_entries(days)` or `SagaLogStore.delete_deliveries(consumer_name, before)`. `consumer_inbox.processing_duration_ms` has no successor: read `sagaz_inbox_processing_duration_seconds`. |
| `SagaAnalyticsPipeline(storage)` (a saga storage or a `StorageManager`), `sagaz.analytics.sources.read_storage`, `bronze_records_from_storage` | `SagaAnalyticsPipeline(saga_log)`: the log is the only source, for orchestrated and choreographed transactions. A storage raises a `TypeError` that names this page; the two functions are gone (`read_saga_log` reads the log). Copy 2.x records, the tracker's `choreography` ones included, with `sagaz migrate unify`: the reports then match those 2.x gave, apart from timings. |
| `SagaStallMonitor(storage)` | `SagaStallMonitor(saga_log)`: the `SagaLogStore` the sagas record on, or its URL (3.0.1). The gauges and alerts keep their names and labels. A saga storage raises a `TypeError` that names `saga_log`; 3.0.0 accepted it and reported no saga. |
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

## The cutover runbook

A 2.x deployment moves to 3.0 in one maintenance window: stop the writers, back up,
copy the classic tables into the saga log with `sagaz migrate unify`, then start the
3.0 processes on the log. The steps below are what the cutover drills run
(`tests/unit/core/test_cutover_drill.py` on SQLite,
`tests/integration/test_cutover_drill_postgresql.py` on PostgreSQL).

`unify` reads every classic schema 2.1.0 or later wrote: sagas and their steps, the
tracker's `choreography` records, the ADR-033 event store (`saga_events`,
`saga_event_snapshots`), participant state (`choreography_actions`,
`choreography_transactions`, `choreography_deliveries`, `choreography_deadlines`,
`choreography_stops`, `choreography_settled`), `consumer_inbox` and the replay snapshots (`saga_snapshots`). It never changes or drops
the old tables. sagaz's own records in the saga storage (names starting `__sagaz_`:
tenants, versions, idempotency keys, manifests, webhook status) are not copied: 3.0
still reads them from `SagaConfig.storage`.

### 0. Before the window

- **Upgrade every process to the last 2.x release** and keep the classic layout. `unify`
  is the 3.0 one: install 3.0.0 where you run it.
- **Decide where `SagaConfig.storage` points in 3.0.** Keep it on the same database
  (simplest): the run leases, idempotency keys, tenants and versions stay where they are.

### 1. Stop or drain the writers

Start no new sagas or choreographed transactions, and let the running ones finish, or
stop the processes. `unify` copies what the tables hold when it runs and does not follow
them afterwards:

- a saga a 2.x process starts after the copy is not in the log; the check reports it as
  missing, and running `unify` again copies it;
- a change a 2.x process makes to a saga already copied (a step completing, a status
  change) is never carried over, and the check does not see it, since the saga is there.

Runs that are stopped are fine to leave: an orchestrated run left `executing` or
`compensating` is picked up by a 3.0 `RecoveryWorker`, a run stopped in
`forward_recovery` is resumed or resolved with the 3.0 commands, a choreographed
transaction waiting on its deadline is compensated by the 3.0 participants (step 4),
and a choreography stop waiting for a person is copied with its suspended deadline:
answer it in 3.0 (`engine.resume()` / `engine.resolve()`, or `sagaz choreography
resume | resolve`). An answered stop keeps its answer, and an action a 2.x participant
already undid or returned is not undone again.

### 2. Back up, after the writers stopped

A backup taken now holds exactly what `unify` copies, so a rollback loses nothing written
before the window.

| Backend | Backup | Restore |
|---|---|---|
| PostgreSQL | `pg_dump -Fc -f sagaz-2x.dump "$DATABASE_URL"` | `pg_restore --clean --if-exists -d "$DATABASE_URL" sagaz-2x.dump` (or restore into a new database) |
| SQLite | `sqlite3 sagaz.db ".backup sagaz-2x.db"` | copy `sagaz-2x.db` back over `sagaz.db` while no process has it open |
| Redis | `redis-cli --rdb sagaz-2x.rdb` | stop the server, put the file in place as its `dump.rdb` (AOF off while loading), start it |

### 3. Copy: `sagaz migrate unify`

```bash
sagaz migrate unify --source "$DATABASE_URL" --dry-run   # counts only, writes nothing
sagaz migrate unify --source "$DATABASE_URL"             # copies, then checks
```

| Option | Default | What |
|---|---|---|
| `--source URL` | required | The classic storage: `postgresql://`, `sqlite://<path>` or `redis://` |
| `--target URL` | the source | The saga log to write to; another database or server if you want one |
| `--batch-size N` | 1000 | Rows read from each old table per query. Lower it if memory is tight; the result is the same |
| `--dry-run` | off | Count what would be copied, by kind; nothing is written and nothing checked |
| `--verify` / `--no-verify` | verify | After copying, check that everything is in the log |

What it prints:

- progress on stderr, every 1000 items of a kind: `  ... orchestrated transactions: 3000`;
- the copy, by kind: `Copied into the unified saga log (<target>):`, then `actions`,
  `choreographed transactions`, `deadlines`, `deliveries`, `event streams`, `markers`,
  `orchestrated transactions`, `settled`, `snapshots`, `stops` with their counts
  (`nothing to migrate` for an empty database);
- on a rerun, the rows the log already holds with other values (3.0 wrote them since):
  `Already in the log with other values, left as they are (3.0 wrote them):`, then
  `steps`, `markers`, `deadlines` or `stop answers` with their counts;
- the check: `Checked: every item is in the unified saga log.` and exit code 0; or
  `Missing from the unified saga log after the copy:` with the missing count per kind,
  `Run it again to finish the copy; the old tables are untouched.` and exit code 1.
  The check looks every transaction, event, activity, deadline, stop and snapshot up in
  the log; a deadline of a participant that has ended its part since is not missing.
  It does not check deliveries or settled actions: the log can only test one by
  claiming it.

**If it stops part way** (the process is killed, the database goes away) or the check
fails, run the same command again. What was copied is skipped (a transaction is
inserted once, its events only while its log is empty, an activity or a stop only if the
log does not hold it, deliveries are claimed once), and the rest is copied. Repeat until
the check passes.

**Running `unify` after 3.0 processes wrote overwrites nothing.** A step, action,
marker, stop or answer the log holds is left as it is; a deadline is written only if the
participant has none and has not ended its part, so one that 3.0 claimed, moved, resumed
or cleared stays as 3.0 left it. The rows that differ from the 2.x ones are listed. Such a
rerun only adds what is missing, such as a saga a 2.x process started after the first
copy; it does not bring 3.0 back to the 2.x state. For that, restore the backup (step 6).

### 4. Start 3.0 on the log

Upgrade every process to 3.0.0 and change its configuration (the tables above):

- `SagaConfig(saga_log="<the target URL>", storage="<the storage URL>")`, without
  `storage_layout`, `storage_strategy` or `event_store`;
- `ChoreographyEngine(bus, saga_log=...)`, `ChoreographyTracker(bus, saga_log=...)`,
  `ConsumerInbox(saga_log, "name")`;
- run a `RecoveryWorker([YourSaga, ...], config=config)` to finish the orchestrated
  runs the 2.x processes left `executing` or `compensating`; the choreography engines'
  deadline watchers compensate the transactions whose deadline passed.

### 5. Verify

```bash
export SAGAZ_SAGA_LOG_URL="$DATABASE_URL"
sagaz saga list --status executing --all-tenants         # runs left open; the worker takes them
sagaz saga list --status forward_recovery --all-tenants  # stopped runs: resume or resolve them
sagaz saga show <saga id> --tenant <tenant>              # a run, its steps and context
sagaz event-log <saga id> --tenant <tenant>              # its history
sagaz choreography list --status executing --all-tenants
sagaz choreography status <correlation id> --tenant <tenant>
```

A stopped orchestrated run is decided as before: `sagaz saga pending | resume | resolve
| compensate` (`resume` and `compensate` take `--saga module:attr`; `resolve` works with
`--saga-log-url` alone). A run that 2.x recorded without the event store shows no
failed step in `saga list`, because the 2.x row kept it outside the steps; `pending`
and `resume` still find the step from the copied step statuses.

### 6. Rollback

- **Before any 3.0 process wrote:** start the 2.x processes again. `unify` did not
  change the old tables, so nothing is lost; the saga log tables can be dropped.
- **After 3.0 processes wrote:** stop them and restore the backup (step 2), then start
  the 2.x processes. Everything 3.0 wrote is lost: sagas started on 3.0, the progress and
  outcomes of the runs it finished, deliveries it recorded and the outbox messages it
  queued and had not yet published. 2.x does not read the log, so there is no way to
  carry that back.
- To try the cutover again, restore the backup and start at step 3: the copy gives the
  same log as the first time.

### 7. Drop the old tables, by hand

sagaz never drops them. Do it once the check has passed, the backup is kept, and you no
longer intend to roll back. Keep `saga_snapshots` and `saga_replay_log` (replay keeps its
snapshot storages), the outbox tables (`saga_outbox`, `saga_outbox_archive`,
`outbox_events` on SQLite), `sagaz_trigger_slots`, `sagaz_trigger_rates` and
`sagaz_schema_version`.

PostgreSQL, as the owner of the tables:

```sql
SET app.tenant_id = '*';  -- every tenant: the tables have row-level security
DROP TABLE IF EXISTS saga_events, saga_event_snapshots,
    choreography_actions, choreography_transactions, choreography_deliveries,
    choreography_deadlines, choreography_settled, choreography_stops, consumer_inbox;
-- The 2.x runs and tracker records; sagaz's own records stay (3.0 reads them).
-- Their saga_steps rows go with them (ON DELETE CASCADE).
DELETE FROM sagas WHERE saga_name NOT LIKE '\_\_sagaz\_%' ESCAPE '\';
```

If 3.0's `SagaConfig.storage` is another database, drop `sagas` and `saga_steps` instead
of deleting from them.

SQLite:

```sql
DROP TABLE IF EXISTS saga_events;
DROP TABLE IF EXISTS saga_event_snapshots;
DROP TABLE IF EXISTS choreography_actions;
DROP TABLE IF EXISTS choreography_transactions;
DROP TABLE IF EXISTS choreography_deliveries;
DROP TABLE IF EXISTS choreography_deadlines;
DROP TABLE IF EXISTS choreography_settled;
DROP TABLE IF EXISTS choreography_stops;
DELETE FROM sagas WHERE saga_name NOT LIKE '\_\_sagaz\_%' ESCAPE '\';
VACUUM;
```

Redis: the classic records are the saga storage's keys (prefix `saga:` by default, per
tenant). 3.0's Redis saga storage still keeps sagaz's own records under the same
prefix, so sagaz gives no command to delete the old ones; leaving them costs memory only.

### Known gaps in 3.0.0

- **No retention for the log's deliveries and finished choreographed transactions.**
  `ParticipantState.prune()` on the SQL states has no successor yet. Consumers can delete
  their old deliveries with `ConsumerInbox.cleanup_old_entries(days)` or
  `SagaLogStore.delete_deliveries(consumer_name, before)`.
- **Analytics over a saga storage still reads 2.x records.** `sagaz.analytics.sources`
  `read_storage` reads the orchestrated rows and the 2.x tracker's `choreography`
  records of a saga storage; on 3.0 point the pipeline at the log
  (`SagaAnalyticsPipeline(saga_log)`).
- **`unify` does not copy the `forward_recovery` metadata of a 2.x run recorded without
  the event store** (step 5): `saga list` shows no failed step for it.
