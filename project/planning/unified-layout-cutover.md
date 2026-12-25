# ADR-041 phase 5: compatibility inventory and cutover design

Status: **decided** on 2026-12-23 (#697, part of #696); section 6 records the
maintainer's choices. The 3.0.0 work (#696) implements them. Facts are from `develop`
after v2.7.1 and #1012.

ADR-041 phase 5 makes `storage_layout="unified"` the default in 3.0.0 and removes the
old tables and the tracker's JSON records. This document lists what that touches, what
each backend supports, how the schemas are versioned, and how a deployment moves.

## 1. What the classic layout consists of

| Surface | Written by | Unified counterpart | Proposed 3.0.0 disposition |
|---|---|---|---|
| `sagas` rows (orchestrated state, steps in `steps`) | `SagaConfig.storage` (any `SagaStorage`) | `saga_transaction` + `saga_activity` | Removed on every backend, Redis included (**Decision 3**) |
| `sagas` rows with `saga_name = 'choreography'` (tracker JSON) | `ChoreographyTracker(storage=...)` | `saga_transaction` + `saga_log_event`, the tracker as a projection (phase 3) | Removed |
| `saga_events`, `saga_event_snapshots` (ADR-033 event store) | `storage_strategy="event_sourced"` with `SagaConfig.event_store` | `saga_log_event` (`SagaLogEventStore`), `saga_snapshot` (projection kind) | Removed; `event_sourced` without the log is rejected |
| `choreography_actions`, `choreography_transactions`, `choreography_deliveries`, `choreography_deadlines` | `SQLiteParticipantState`, `PostgreSQLParticipantState` | `saga_activity`, `saga_delivery`, `saga_deadline` (`UnifiedParticipantState`) | Removed |
| `consumer_inbox` | outbox consumers | `saga_delivery` | Removed; consumers outside sagas deduplicate in `saga_delivery` (**Decision 5**) |
| `saga_snapshots`, `saga_replay_log` (ADR-024 replay) | snapshot storages: memory, filesystem, PostgreSQL, Redis, S3 | `saga_snapshot` (replay kind) | Kept: replay stays on the snapshot storages (**Decision 4**) |
| `saga_outbox`, `saga_outbox_archive` | outbox storages | the same tables: the log queues into them (`log_event_id`) | Kept: not part of the classic layout |

Configuration and CLI surfaces:

| Surface | Today | Proposed 3.0.0 |
|---|---|---|
| `SagaConfig.storage_layout` | `"classic"` default; `"legacy"` accepted as an alias (#578); `"unified"` opt-in | `"unified"` default; `"classic"` and `"legacy"` rejected (**Decision 2**) |
| `SagaConfig.storage_strategy="event_sourced"` + `event_store` | ADR-033 event store | Folded into the unified layout, which always keeps the log |
| `SagaConfig.storage` together with `"unified"` | both written; the log is the authority for resume and resolve (`_stored_run.py`) | Not written for saga state; a warning says the log is the record (**Decision 6**) |
| `--storage-url` (`saga show/list`, `saga resume/resolve/pending`, `choreography status/list`, `monitor`, `replay`, `tenant`, `benchmark`) | reads the classic storage | Stays for replay snapshots; saga commands read the log |
| `--saga-log-url` (`saga`, recovery commands, `choreography`, `monitor`, `analytics export`) | reads the log | Becomes the default way to point at a deployment |
| `--event-store-url` (`event-log`) | reads the ADR-033 event store, or the log with `--layout unified` | `--layout unified` becomes the default |
| `sagaz migrate unify` | copies classic into unified (#698: batched, checked, rerunnable) | Kept through 3.x as the upgrade path |

## 2. Backend support

| Backend | Classic saga storage | Event store (ADR-033) | Participant state | Replay snapshots | Unified saga log |
|---|---|---|---|---|---|
| memory | yes | yes | yes | yes | yes |
| SQLite | yes | yes | yes | no | yes |
| PostgreSQL | yes | yes | yes | yes | yes |
| Redis | yes | no | no | yes | **3.0.0** (new, **Decision 3**) |
| filesystem, S3 | no | no | no | yes | no |

Redis has no unified saga log in 2.x (ADR-041: "Redis users keep the current snapshot
storage"). **Decision 3**: 3.0.0 adds one, with the contract of the PostgreSQL and SQLite
logs, so every backend that stores sagas stores them in the unified layout.

## 3. Schema versions

- **PostgreSQL:** each component (`saga`, `outbox`, `event_store`, `choreography_state`,
  `snapshot`, `saga_log`) records a hash of its DDL in `sagaz_schema_version`, and a
  process runs its DDL only when the hash differs, under an advisory lock
  (`_schema_version.py`). The DDL is additive and idempotent (`IF NOT EXISTS`, `ADD
  COLUMN IF NOT EXISTS`, constraints widened `NOT VALID`). There is no numeric version.
- **SQLite:** each store runs its additive DDL when it opens; no version is recorded.
- **What `unify` reads:** every classic schema 2.x writes, including rows from before
  tenancy (no `tenant_id` on `consumer_inbox`) and the pre-2.6 `compensated` status. It
  writes the log schema of the version that runs it.

Proposal: the 3.0.0 cutover defines the **source** as any classic schema written by
2.1.0 or later, and the **target** as the 3.0.0 log schema. `unify` stays the only
supported path; there is no in-place schema rewrite.

## 4. Mixed versions during a rollout

What holds today:

- Classic and unified processes can share a database: they use different tables. A
  given saga, though, must be written by processes of one layout. A classic process
  does not see a saga that a unified one started, and the other way round.
- An older process starting after a newer one finds a different DDL hash and runs its
  own DDL. The DDL is written to tolerate this; for example, a kind constraint that
  already allows `recovery` is left alone. Each such start still takes the schema lock
  and exclusive table locks, and the recorded hash goes back and forth between
  versions.
- `unify` does not update a saga it already copied: the transaction is inserted once
  and its log is filled only while empty. A saga that was running during the copy keeps
  its status and events as of that copy. Running `unify` again copies new sagas only.
  Nor does it overwrite an activity, stop or deadline the log holds, or put back a
  deadline of a participant that has ended its part (#701), so a rerun after 3.0
  processes wrote keeps what they wrote and lists the rows that differ.

Proposed deployment sequence for the cutover (2.x to 3.0.0):

1. Upgrade every process to the last 2.x release; keep `storage_layout="classic"`.
2. Back up the database.
3. Stop the writers (a maintenance window), or let in-flight sagas finish while no new
   ones start. This is required by the point above about running sagas.
4. Run `sagaz migrate unify`; it must report the check as passed.
5. Start the processes with `storage_layout="unified"` (3.0.0 or the last 2.x).
6. Keep the old tables read-only until you no longer need them; 3.0.0 neither reads nor
   drops them (**Decision 7**).

**Decision 1:** is a maintenance window (or a drain) an accepted requirement for the
cutover, or should `unify` gain a refresh mode that brings already-copied running sagas
up to date, so writers only stop for the final pass?

## 5. Backup, restore and rollback

- `unify` never changes the old tables. Nothing takes the unified tables back to their
  state before it ran: undoing a migration means restoring the backup.
- Rolling back after unified processes have run loses what they wrote after the backup.
  Before that point, switching back to `"classic"` is possible in 2.x, since the old
  tables are untouched; in 3.0.0 it is not.
- Proposal: the 3.0.0 migration notes say exactly this, and recommend a backup taken
  after the writers stop (step 3), so nothing is lost between backup and copy.

## 6. Decisions (2026-12-23)

1. **In-flight sagas: a maintenance window.** The cutover stops the writers (or drains
   them: no new sagas while the running ones finish), then runs `unify`. `unify` gains
   no refresh mode.
2. **`storage_layout="classic"` and `"legacy"` are rejected** at configuration time in
   3.0.0, with a message that points at `sagaz migrate unify` and the migration guide.
3. **Every saga store is unified, Redis included.** 3.0.0 adds a Redis saga log
   (transactions, activities, events, outbox queueing, deliveries, deadlines, export)
   that passes the log's contract tests, and `unify` reads Redis classic records. The
   classic saga storage is removed on every backend.
4. **Replay keeps the snapshot storages** (memory, filesystem, PostgreSQL, Redis, S3).
   `sagaz replay` and `SagaReplay` do not move onto `saga_snapshot`.
5. **Consumers outside sagas deduplicate in `saga_delivery`**, without a log
   transaction. `consumer_inbox` is removed; `unify` copies its rows.
6. **No dual writes.** Under the unified layout, `SagaConfig.storage` is not written for
   saga state; setting it logs a warning that the log is the record.
7. **The old tables are never dropped by sagaz.** The migration guide shows how to drop
   them once `unify` reported its check as passed and the backup is kept.

## 7. Follow-up work this implies

- The Redis saga log and `unify` from Redis classic records (Decision 3).
- `saga_delivery` without a transaction for consumers outside sagas (Decision 5).
- The default flip, the configuration errors and the warning for `SagaConfig.storage`
  under the unified layout (#699).
- The removal of the classic saga storage, the tracker's JSON records, the ADR-033
  event store tables, the classic participant state and `consumer_inbox` (#700).
- Tests: a 2.x classic database migrated by the 3.0.0 `unify`; mixed 2.x/3.0.0 processes
  per **Decision 2**.
- The 3.0.0 migration guide and the feature matrix rows for each backend.
