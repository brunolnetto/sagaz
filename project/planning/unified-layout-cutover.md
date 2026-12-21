# ADR-041 phase 5: compatibility inventory and cutover design

Status: **proposal** (#697, part of #696). Nothing here is implemented or removed yet.
Each item marked **Decision** needs the maintainer's choice before the 3.0.0 work
(#696) starts. Facts are from `develop` after v2.7.1 and #1012.

ADR-041 phase 5 makes `storage_layout="unified"` the default in 3.0.0 and removes the
old tables and the tracker's JSON records. This document lists what that touches, what
each backend supports, how the schemas are versioned, and how a deployment moves.

## 1. What the classic layout consists of

| Surface | Written by | Unified counterpart | Proposed 3.0.0 disposition |
|---|---|---|---|
| `sagas` rows (orchestrated state, steps in `steps`) | `SagaConfig.storage` (any `SagaStorage`) | `saga_transaction` + `saga_activity` | Kept only for Redis, if **Decision 3** keeps Redis; removed elsewhere |
| `sagas` rows with `saga_name = 'choreography'` (tracker JSON) | `ChoreographyTracker(storage=...)` | `saga_transaction` + `saga_log_event`, the tracker as a projection (phase 3) | Removed |
| `saga_events`, `saga_event_snapshots` (ADR-033 event store) | `storage_strategy="event_sourced"` with `SagaConfig.event_store` | `saga_log_event` (`SagaLogEventStore`), `saga_snapshot` (projection kind) | Removed; `event_sourced` without the log is rejected |
| `choreography_actions`, `choreography_transactions`, `choreography_deliveries`, `choreography_deadlines` | `SQLiteParticipantState`, `PostgreSQLParticipantState` | `saga_activity`, `saga_delivery`, `saga_deadline` (`UnifiedParticipantState`) | Removed |
| `consumer_inbox` | outbox consumers | `saga_delivery` | Removed (see **Decision 5**: consumers outside sagas) |
| `saga_snapshots`, `saga_replay_log` (ADR-024 replay) | snapshot storages: memory, filesystem, PostgreSQL, Redis, S3 | `saga_snapshot` (replay kind) | **Decision 4**: `sagaz replay` reads only the snapshot storages today |
| `saga_outbox`, `saga_outbox_archive` | outbox storages | the same tables: the log queues into them (`log_event_id`) | Kept: not part of the classic layout |

Configuration and CLI surfaces:

| Surface | Today | Proposed 3.0.0 |
|---|---|---|
| `SagaConfig.storage_layout` | `"classic"` default; `"legacy"` accepted as an alias (#578); `"unified"` opt-in | `"unified"` default; see **Decision 2** for `"classic"` and `"legacy"` |
| `SagaConfig.storage_strategy="event_sourced"` + `event_store` | ADR-033 event store | Folded into the unified layout, which always keeps the log |
| `SagaConfig.storage` together with `"unified"` | both written; the log is the authority for resume and resolve (`_stored_run.py`) | **Decision 6**: keep dual writes, or stop writing `storage` under `"unified"` |
| `--storage-url` (`saga show/list`, `saga resume/resolve/pending`, `choreography status/list`, `monitor`, `replay`, `tenant`, `benchmark`) | reads the classic storage | Stays for Redis and replay snapshots, or goes with them |
| `--saga-log-url` (`saga`, recovery commands, `choreography`, `monitor`, `analytics export`) | reads the log | Becomes the default way to point at a deployment |
| `--event-store-url` (`event-log`) | reads the ADR-033 event store, or the log with `--layout unified` | `--layout unified` becomes the default |
| `sagaz migrate unify` | copies classic into unified (#698: batched, checked, rerunnable) | Kept through 3.x as the upgrade path |

## 2. Backend support

| Backend | Classic saga storage | Event store (ADR-033) | Participant state | Replay snapshots | Unified saga log |
|---|---|---|---|---|---|
| memory | yes | yes | yes | yes | yes |
| SQLite | yes | yes | yes | no | yes |
| PostgreSQL | yes | yes | yes | yes | yes |
| Redis | yes | no | no | yes | **no** |
| filesystem, S3 | no | no | no | yes | no |

Redis has no unified saga log (ADR-041: "Redis users keep the current snapshot
storage"). **Decision 3** settles what Redis users get in 3.0.0.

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

## 6. Decisions needed

1. **Maintenance window or refresh mode** for in-flight sagas (section 4).
2. **Explicit `storage_layout="classic"` (and `"legacy"`) in 3.0.0:** reject at
   configuration time with a message pointing at `sagaz migrate unify` (proposed), or
   keep it working for one more major version.
3. **Redis in 3.0.0:** keep the classic saga storage for Redis only (two code paths
   remain), or drop Redis as a saga store and keep it for brokers and snapshots.
4. **Replay (ADR-024) on the unified layout:** move `sagaz replay` and
   `SagaReplay` onto `saga_snapshot`, or keep the snapshot storages as a separate
   feature.
5. **`consumer_inbox` for consumers outside sagas:** if outbox consumers that are not
   saga participants keep deduplicating, they need `saga_delivery` without a saga log
   transaction, or `consumer_inbox` stays.
6. **Dual writes:** under `"unified"`, keep writing `SagaConfig.storage` when it is set,
   or ignore it (and warn) so the log is the only record.
7. **Dropping the old tables:** never done by sagaz (proposed: a documented manual step),
   or a `sagaz migrate drop-classic` command that refuses unless the check passes.

## 7. Follow-up work this implies

- If **Decision 1** picks a refresh mode: `unify --refresh` updating the status,
  activities and later events of copied transactions.
- The default flip and the configuration errors (#696).
- Tests: a 2.x classic database migrated by the 3.0.0 `unify`; mixed 2.x/3.0.0 processes
  per **Decision 2**.
- The 3.0.0 migration guide and the feature matrix rows for each backend.
