# Saga lifecycle after a pivot

A saga that fails after a [pivot](../guides/pivots-and-forward-recovery.md) ends in one of
two statuses that #570 and #571 added: `partially_committed` or `forward_recovery`.
`SagaFailedError.status`, the classic stored state, listeners, metrics and the
choreography tracker report them. The event stream and the unified saga log record them
since #720, and the reports built on them count them since #722 (#673). This page is the
contract that closed the gap.

The issues that implement it are #720 (events, recorder and unified log), #721
(projections and status reporting), #722 (analytics: DuckDB, Flink SQL, Iceberg) and the
tests of #723 (transitions, migration and parity). All four have shipped, so this page
describes what sagaz does, except two deferred parts: writing the `pivot` kind (one minor
release after #720, see [Upgrading](#upgrading)) and `SagaResumed` / `SagaResolved`
([Reserved names](#reserved-names)).

- #720: the events, the recorder, the unified log's statuses, the `pivot` kind with its
  read rule and migration, and `migrate`.
- #721: the summary projection, `sagaz event-log` and the asset monitor show both
  statuses.
- #722: the embedded (DuckDB), Flink SQL and Iceberg reports count both statuses, and
  leave the pivot notice out of the business events and of the steps.
- #723: tests generated from the transition tables below, on the memory, SQLite and
  PostgreSQL logs; the migration on an old schema; the old rows as fixtures; embedded and
  lakehouse parity, in the lakehouse release gates too; and the
  [execution guarantees](execution-guarantees.md#outcomes-after-a-pivot).

[Who implements what](#who-implements-what) maps each section to its issue. The `sagaz
saga list` and `sagaz choreography list` commands of #674 read the statuses defined here;
they and the waiting gauge have shipped.

## The statuses

| Status | Ended | Meaning |
|---|---|---|
| `executing` | no | Steps run |
| `compensating` | no | A step failed; completed steps are being undone |
| `completed` | yes | Every step succeeded |
| `rolled_back` | yes | A step failed and every completed step was undone |
| `partially_committed` | yes | A step failed after a pivot completed. What could be undone was; the pivot and its ancestors stay done |
| `failed` | yes | A compensation failed too: some effects remain that should not |
| `forward_recovery` | **no** | A step failed after a pivot, and its forward recovery stopped. Nothing was undone. The saga waits for a person (orchestrated sagas only) |

- **Ended** means the saga does not leave the status on its own. The unified log sets
  `ended_at` and writes the accumulated `context`; reports count it as finished.
- **`partially_committed` is ended.** Nothing in sagaz moves it again. It still needs a
  person, because the work after the pivot was not done, but no transition follows.
- **`forward_recovery` is open.** The run stopped; the saga did not end. `ended_at` stays
  `NULL`, the `context` is written (a person or a later resume needs it), and the time it
  stopped is the transaction row's `updated_at`. It is not in flight either: nothing runs.
- When more than one applies, the order is: `forward_recovery` (nothing was compensated),
  then `failed` (a compensation failed), then `partially_committed`, then `rolled_back`.
  This is `_failure_status()` today. A `COMPENSATE_PIVOT` answer undoes the pivot too, so
  the saga ends `rolled_back`.

Issue #674 lists both statuses as waiting for a person: `partially_committed` because the
work after the pivot was not done, `forward_recovery` because the saga itself waits.
`sagaz saga list --status partially_committed` (or `forward_recovery`) and `sagaz
choreography list --status partially_committed` find them; see
[Projections and listings](#projections-and-listings).

## Events

Two saga events join the ADR-033 events in `sagaz/core/events.py`. They are named like the
others: `Saga` and a past participle. A run that ends in one of the two statuses records
the matching event, once, where it recorded `SagaRolledBack` or `SagaFailed` before
#720.

### `SagaPartiallyCommitted`

The saga compensated what was reversible after a step failed downstream of a completed
pivot, and every compensation that ran succeeded. Terminal: it is in `TERMINAL_EVENTS`.

| Field | Type | Value |
|---|---|---|
| `failed_step` | `str` | The step whose failure started the compensation |
| `error_type` | `str` | The step error's class name |
| `error_message` | `str` | The step error's message |
| `pivot_steps` | `list[str]` | The completed pivots that stay done, in completion order |
| `kept_steps` | `list[str]` | Every executed step left done: the pivots and their ancestors (tainted steps), in execution order |
| `duration_ms` | `float` | From the start of the run, as `SagaRolledBack.duration_ms` |

### `SagaStoppedForRecovery`

A step failed downstream of a completed pivot, and its forward recovery stopped without
compensating. Not terminal: it is not in `TERMINAL_EVENTS`.

| Field | Type | Value |
|---|---|---|
| `failed_step` | `str` | The step that needs a person (`_needs_forward_recovery`) |
| `error_type` | `str` | The step error's class name |
| `error_message` | `str` | The step error's message |
| `pivot_steps` | `list[str]` | The completed pivots, in completion order |
| `reason` | `str` | Why recovery stopped: `manual_intervention` (the handler's answer), `retries_exhausted` (`RETRY` past `max_retries`), `handler_error` (the handler raised or timed out) or `invalid_answer` (not a `RecoveryAction`) |
| `attempts` | `int` | Times the step ran, retries included |
| `duration_ms` | `float` | From the start of the run |

Both payloads hold JSON-safe values only, like every event. `EVENT_VERSION` stays 1: the
events are new types, not a change to an existing one. A reader older than #720 reads them
as `UnrecognizedEvent` and does not fail.

### Where they are registered

- **The event registry:** `_EVENT_TYPES` and `__all__` in `sagaz/core/events.py`, so
  `SagaEvent.from_dict` and `event_class()` know them; `SagaPartiallyCommitted` also joins
  `TERMINAL_EVENTS`, whose docstring becomes "event types that end a saga".
- **The unified log's adapter** (`saga_log/event_store.py`): `_STATUS` maps them to
  `partially_committed` and `forward_recovery`.
- **Publications** (`sagaz/core/outbox/publication.py`): both are saga events a
  `Publication` can select, as `"SagaPartiallyCommitted"` and `"SagaStoppedForRecovery"`,
  with no step after a colon. The identity payload carries `error_type`, as it does for
  any event that has one.
- **The schema registry** (`sagaz/integrations/schema_registry.py`) has no built-in
  lifecycle entries: `payload_schemas` is keyed by the *public* event type a
  `Publication` gives, and the user supplies it. There is nothing to add in code. The
  identity payload of both events is `saga_id`, `saga_name`, `tenant_id`,
  `lifecycle_event`, `lifecycle_event_id`, `occurred_at` and `error_type`, all strings;
  `docs/integrations/schema-registry.md` gains an example for a selected lifecycle event.

### Reserved names

Nothing resumes or resolves a saga in `forward_recovery` yet: a [replay](../guides/saga-replay.md)
runs under a new saga id and leaves the original as it was. Two names are reserved for
the API that will. They are not registered until that API exists, and no sibling of #673
implements them:

| Event | Transition | Payload |
|---|---|---|
| `SagaResumed` | `forward_recovery` → `executing` | `failed_step`, `resumed_by` |
| `SagaResolved` | `forward_recovery` → `completed` or `partially_committed` | `resolution` (the status it ends in), `resolved_by`, `note`, `replayed_as` (the replay's saga id, or `null`) |

After `SagaResumed`, the run goes on as any run does, and ends with one of the events
above: `SagaCompleted` when forward completion succeeds. `SagaResolved` records a
person's decision: `completed` when the remaining work was done outside sagaz (or by a
replay that completed), `partially_committed` when it is left undone.

## Transitions: orchestrated sagas

The same table holds for event-sourced sagas (the projection) and the unified log (the
`saga_transaction` row): the log's adapter derives the row's status from the event.

| From | Event | To | When |
|---|---|---|---|
| (none) | `SagaStarted` | `executing` | A run starts |
| `executing` | `SagaCompleted` | `completed` | Every step succeeded |
| `executing` | `CompensationStarted` | `compensating` | A step failed and the saga does not stop for forward recovery |
| `executing` | `SagaStoppedForRecovery` | `forward_recovery` | A step after a pivot failed and its recovery stopped |
| `compensating` | `SagaRolledBack` | `rolled_back` | No completed pivot (or `COMPENSATE_PIVOT`), every compensation succeeded |
| `compensating` | `SagaPartiallyCommitted` | `partially_committed` | A completed pivot stays, every compensation that ran succeeded |
| `compensating` | `SagaFailed` | `failed` | A compensation failed |
| `forward_recovery` | `SagaResumed` (reserved) | `executing` | A resume API continues the run |
| `forward_recovery` | `SagaResolved` (reserved) | `completed`, `partially_committed` | A person closes it |

What #720 changed in the recorder:

- **`_record_outcome`** records `SagaPartiallyCommitted` for `PARTIALLY_COMMITTED` and
  `SagaStoppedForRecovery` for `FORWARD_RECOVERY`, instead of `SagaRolledBack` and
  `SagaFailed`. The event follows `_failure_status()`, so the event and
  `SagaFailedError.status` always agree.
- **No `CompensationStarted` before `SagaStoppedForRecovery`.** It was recorded on
  every failure, so a saga that compensated nothing passed through `compensating`. The
  step chart already went from executing to its final state directly
  (`fail_unrecoverable`).
- **`resume_compensation`** records `SagaPartiallyCommitted` when a resumed compensation
  of a saga with a completed pivot ends `PARTIALLY_COMMITTED`, instead of `SagaRolledBack`.
- **On the unified log**, `partially_committed` joins `completed`, `rolled_back` and
  `failed` as ended in `_change_status`. `forward_recovery` writes the context and leaves
  `ended_at` `NULL`.

The step chart's final states (ADR-040) keep `rolled_back` and `failed`: a partially
committed chart ends in `rolled_back` and a stopped one in `failed`. The chart is
internal and not part of this contract.

## Transitions: choreographed transactions

A choreography has no forward recovery yet (#665), so it has no `forward_recovery`
status and no `SagaStoppedForRecovery`. Its status is not driven by lifecycle events:
the tracker derives it from the facts it has seen (`TransactionStatus._derive`), and on
the unified log records each change as a `TransactionStatusChanged` lifecycle entry,
payload `{"status": ..., "previous": ...}`. Choreographed transactions do not record
`SagaPartiallyCommitted`; that entry, with `"status": "partially_committed"`, is their
record.

| From | Fact | To |
|---|---|---|
| (none) | first event | `executing` |
| `executing` | a completion event | `completed` |
| `executing` | `choreography.compensate` | `compensating` |
| `compensating` | every expected participant reported, no pivot notice | `rolled_back` |
| `compensating` | every expected participant reported, a pivot notice seen | `partially_committed` |
| `compensating` | a report says a compensation failed | `failed` |

- The tracker can skip `compensating` when every report is already in; the entry then has
  `"previous": "executing"`.
- The status is a function of the facts, not of their order. A pivot notice that reaches
  the tracker after the last compensation report moves `rolled_back` to
  `partially_committed`; the log records that change as one more entry.
- `partially_committed` is already ended for the tracker (`ENDED` in
  `sagaz/choreography/_status.py`), so the row's `ended_at` is set.

Where the two styles differ:

| | Orchestrated | Choreographed |
|---|---|---|
| Partially committed is recorded by | `SagaPartiallyCommitted` | `TransactionStatusChanged` to `partially_committed` |
| `forward_recovery` | yes | no (#665) |
| What stays done | the pivots and their ancestors, by step | the actions in the pivot notice's lineage, by participant |
| Status source | the event that ended the run | the facts the tracker has seen |

## The pivot notice

`choreography.pivoted` is a control event, like `choreography.compensate`. It is
written to the log as kind `business` (`choreography_kind` in `saga_log/_model.py`, used
by `choreography/state/unified.py` and `migrate.py`), so the log's `kind` column calls it
a business event. Each participant
also records it as an activity: `commit()` stores it with `record_action`, and `split()`
reads it back, so a compensation knows from its `lineage` what stays done.

**Decision: a new log event kind, `pivot` (option a), with a read rule that classifies by
event type.**

- **Writers** give `choreography.pivoted` the kind `pivot`: `EventKind.PIVOT = "pivot"`,
  in `to_log_event` and in `migrate`, one minor release after #720 (see
  [Upgrading](#upgrading)). The kind they write is one constant,
  `saga_log._model.PIVOT_NOTICE_KIND`, `EventKind.BUSINESS` in #720's release.
- **Readers** classify by event type, whatever the stored kind: an entry whose
  `event_type` is `choreography.pivoted` is a pivot notice (`LogEvent.is_pivot_notice`;
  `LogEvent.classified_kind` is `pivot` for it, `kind` otherwise; shipped in #720). Rows written before the
  change say `business`; the rule covers them without a rewrite, and covers a log that
  writers of two versions share during an upgrade.
- **Reports** count only kind `business` as business events: the analytics `_kind` maps
  `choreography.pivoted` to `pivot`, so `CHOREOGRAPHY_PARTICIPANTS.events_emitted` and
  `CHOREOGRAPHY_HOP_LATENCY` leave it out. The tracker already leaves it out of
  `participants`.

Why a kind rather than only a rule: `kind` is the column every reader filters on (the
Flink SQL, the Iceberg metrics, the analytics tables, the visualization). A rule alone
would have to be repeated in each of them for good; with a kind, the rule is needed only
for rows written before the change. The migration that allows the kind is safe (below).

### The PostgreSQL migration

The `CHECK` on `saga_log_event.kind` is declared inline, so PostgreSQL named it
`saga_log_event_kind_check`. The schema changes in two places:

1. The `CREATE TABLE` lists `'pivot'`, so a new database gets the new constraint.
2. After it, a `DO` block replaces the constraint of an existing table when it does not
   allow `pivot`:

```sql
DO $$
DECLARE c record;
BEGIN
    FOR c IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'saga_log_event'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%kind%'
          AND pg_get_constraintdef(oid) NOT LIKE '%pivot%'
    LOOP
        EXECUTE format('ALTER TABLE saga_log_event DROP CONSTRAINT %I', c.conname);
    END LOOP;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'saga_log_event'::regclass AND conname = 'saga_log_event_kind_check'
    ) THEN
        ALTER TABLE saga_log_event ADD CONSTRAINT saga_log_event_kind_check
            CHECK (kind IN ('lifecycle', 'business', 'compensate', 'compensated', 'pivot'))
            NOT VALID;
    END IF;
END $$;
```

- **Idempotent:** on a table whose constraint allows `pivot` (new, or already migrated)
  it finds nothing to drop and the constraint exists, so it does nothing.
- **Version-tolerant:** it finds the old constraint by what it checks, not by its name,
  so a constraint that PostgreSQL or an operator named otherwise is replaced too.
- **Atomic and serialized:** `apply_schema` runs the saga log's DDL in one transaction,
  under its per-component advisory lock, and only when the DDL's hash changed. There is
  no moment without a check, and two processes opening the log do not both migrate.
- **No table scan:** dropping the constraint and adding it `NOT VALID` take a brief
  `ACCESS EXCLUSIVE` lock and read no rows. `NOT VALID` checks every row written from
  then on; the rows already there passed the old constraint, whose values are a subset
  of the new one, so they need no scan. A `VALIDATE CONSTRAINT` in the same transaction
  would scan the table under that lock, blocking writes, so the migration leaves it out;
  an operator may run it off-peak, and it changes nothing but the catalog flag.
- **Rows are not touched:** old pivot notices keep `business`.

**SQLite** has no `CHECK` on `kind` (`_sqlite_schema.py`), and the memory store none: no
migration. The Fluss table and its Iceberg tier store `kind` as a string: no migration.

### Upgrading

A reader older than #720 parses `kind` with `EventKind(row["kind"])` (`_codec.py`, the
CDC reader), and fails on `pivot`. So the writers switch one minor release after the
readers:

1. **#720's release** adds `EventKind.PIVOT`, the migration and the read rule, and keeps
   writing `business` (shipped).
2. **The next minor release** writes `pivot`: `PIVOT_NOTICE_KIND = EventKind.PIVOT`.

Upgrade every service that reads the log (trackers, analytics, CDC readers,
visualization) to the first before any participant runs the second. The changelog of the
second says so.

**What the upgrade to #720's release does, and what an operator sees after it** (tested
by #723):

- **PostgreSQL.** The first process that opens the saga log runs the migration of
  [The PostgreSQL migration](#the-postgresql-migration): once, under the advisory lock,
  without a table scan. Nothing is to be done by hand; `VALIDATE CONSTRAINT` is optional
  and can run off-peak. **SQLite** and the **memory** store need no migration: a SQLite
  log file written by 2.6.0 opens as it is and takes the new rows. **Fluss and Iceberg**
  store `kind` as a string: no migration.
- **Old rows read as they were written** ([Rows written before](#rows-written-before)):
  a saga that failed after a pivot before the upgrade stays `rolled_back` or `failed`
  in every report, the event-sourcing view and the listings; a choreographed pivot notice
  keeps the kind `business` and reads as a pivot notice. Only sagas that run after the
  upgrade are `partially_committed` or `forward_recovery` on the log. The classic saga
  storage and the tracker's records had the right status all along.
- **The `migrate` exception.** A saga that `sagaz migrate` copies from the classic
  layout, and that was also event-sourced, gets its row from the classic record and its
  events from the old stream. When it failed after a pivot, the embedded reports count
  it `partially_committed` (or `forward_recovery`), and the lakehouse reports, which read
  the events, `rolled_back` (or `failed`). It is the only case where the two disagree;
  the classic record is the right one.

### Participants keep recording the notice

The notice stays a participant activity, under the name `choreography.pivoted` with
status `completed`: a compensation reads it back (`_actions`, then `split()`) to know what
stays done, so it is state, not a report. Readers that show or count a participant's work
leave out an activity named `choreography.pivoted`, as they leave out the
`__transaction__` marker: the visualization's transaction detail (`steps`), and any
report on `saga_activity` (the analytics step records, `fact_execution`, since #722).

## Rows written before

Nothing already written is rewritten, reclassified or backfilled.

| Row | Written | Read as |
|---|---|---|
| A partially committed orchestrated saga, event-sourced or on the unified log | `CompensationStarted` … `SagaRolledBack`; the log row `rolled_back` | `rolled_back` |
| An orchestrated saga stopped for forward recovery, event-sourced or on the unified log | `CompensationStarted`, `SagaFailed`; the log row `failed` | `failed` |
| The same sagas in the classic saga storage (2.6.0 and later) | status `partially_committed` or `forward_recovery` | as stored |
| A choreographed pivot notice on the log | kind `business` | a pivot notice, by the read rule |
| A choreographed partially committed transaction | `TransactionStatusChanged` to `partially_committed` | `partially_committed` (it was always recorded; reports start counting it) |

- **No best-effort reclassification.** A stream cannot tell a pivot that stayed done
  from a step that has no compensation, nor a stopped forward recovery from a failed
  compensation reliably. A guess would make reports disagree with the log. The classic
  saga record, listeners and the `SagazSagaNeedsAttention` alert had the right status
  all along; they are where to look for the history.
- **`migrate` copies events as they are.** A saga copied from the classic layout gets its
  transaction row from the classic record (`partially_committed`), and, when it was also
  event-sourced, its log from the old stream, ending `SagaRolledBack`. The embedded
  report reads the row and the lakehouse reads the events, so for such a saga they
  disagree. It is the one parity exception. The same holds for a saga stopped for
  forward recovery: its row says `forward_recovery`, its old stream ends `SagaFailed`.
  #723 documents both with a fixture (`migrate_exception` in
  `tests/unit/core/_pre_720_rows.py`).
- **The changelog** of #720 says, under Fixed: a saga that fails after a pivot is now
  recorded as `SagaPartiallyCommitted` or `SagaStoppedForRecovery`, and its unified-log
  row has the matching status; events and rows written before keep `SagaRolledBack` /
  `rolled_back` and `SagaFailed` / `failed`, and reports count them as before. The
  changelog of #722 says which report columns are added and that `compensation_rate_pct`
  no longer counts `forward_recovery` (see below).

## Reports

Every summary counts the same statuses under the same names, so the lakehouse summaries
equal the embedded one on the same log.

### Status columns

`SagaQueries.FLOW_SUMMARY`, `SagaQueries.CHOREOGRAPHY_SUMMARY`, the Flink SQL
`FLOW_SUMMARY` and the Iceberg `FLOW_SUMMARY` have these columns, in this order:

| Column | Counts |
|---|---|
| `transactions` | every transaction |
| `completed` | `completed` |
| `rolled_back` | `rolled_back` only: clean rollbacks |
| `compensated` | the old name of `rolled_back`, unchanged until 3.0 |
| `partially_committed` | `partially_committed` (**new**) |
| `forward_recovery` | `forward_recovery` (**new**; always 0 for a choreography until #665) |
| `failed` | `failed` |
| `in_flight` | `executing` and `compensating` |
| `compensation_rate_pct` | see below |
| `p50_duration_ms`, `p95_duration_ms` | over the durations below |

`CHOREOGRAPHY_SUMMARY` keeps its trailing `avg_participants`. The new columns go after
`compensated`, so a reader that selects by name is unaffected.

- **`compensation_rate_pct`** is the share of ended transactions that did not complete:
  `100 × (rolled_back + partially_committed + failed) / (completed + rolled_back +
  partially_committed + failed)`. `forward_recovery` is in neither part: it has not
  ended, and nothing was compensated. For orchestrated sagas the rate counted a stopped
  saga as failed before (it was recorded as `SagaFailed`); a partially committed one was
  in it already, as rolled back.
- **Durations.** Orchestrated: from the start to the event that ended the run, for
  `completed`, `rolled_back` and `partially_committed`; none for `failed` and
  `forward_recovery`, as for `failed` today. Choreographed: from the first to the last
  non-lifecycle event, for every ended status, `partially_committed` included. Pivot
  notices count in that span, so a choreographed duration does not change with the new
  kind.

### Where each engine reads the status

- **Embedded (DuckDB).** Orchestrated: `dim_saga.status`, from the classic record or the
  log's `saga_transaction` row. `fact_saga_lifecycle` gains `partially_committed_at`, set
  from `updated_at` for that status, and the durations of `FLOW_SUMMARY` and
  `SAGA_LIFECYCLE_MILESTONES` use `COALESCE(completed_at, rolled_back_at,
  partially_committed_at)`. Choreographed: `fact_choreography_transaction.status`;
  `partially_committed` joins `FINISHED` in `analytics/_choreography.py` (so it gets an
  `ended_at` and a duration) and `_CHOREOGRAPHY_STATUSES` in `analytics/sources.py` (so
  the row's status wins over the projection, as for the others).
- **Flink SQL and Iceberg.** The status `CASE` maps `SagaPartiallyCommitted` to
  `partially_committed` and `SagaStoppedForRecovery` to `forward_recovery`.
  `TransactionStatusChanged` already passes `partially_committed` through. The two
  queries stay the same SQL in two dialects.
- **`sagaz_flow_transactions{status}`** (the Iceberg collector) gains the
  `partially_committed` and `forward_recovery` series. The second is a gauge of
  orchestrated sagas waiting for a person, at the export's freshness: on the unified
  log, the counterpart of #674's `sagaz_saga_needs_attention`, which reads a saga
  storage.

### Other reports

- **`SAGA_SUMMARY`** gains `partially_committed` and `forward_recovery` columns;
  `compensated` keeps counting `rolled_back` and `compensating`.
- **`CHOREOGRAPHY_PARTICIPANTS` and `CHOREOGRAPHY_HOP_LATENCY`** count kind `business`
  only, so pivot notices leave them (by the analytics `_kind`, for old and new rows).
- **`fact_choreography_event.kind`** is `pivot` for a notice. `event_count` keeps counting
  every event of a transaction, control events included, as it does for compensation.
- **`CHOREOGRAPHY_FAILURES`** is unchanged: `left_inconsistent` counts `failed`.
- **`THROUGHPUT`** (Flink SQL) is unchanged: `events` counts every log entry.

## Projections and listings

#721 made `SagaSummaryProjection` apply the two events:

- `SagaPartiallyCommitted` sets `status = "partially_committed"`, `finished_at`,
  `duration_ms`, `failed_step`, `error`, `pivot_steps` and `kept_steps`.
- `SagaStoppedForRecovery` sets `status = "forward_recovery"`, a new `stopped_at`,
  `duration_ms`, `failed_step`, `error`, `pivot_steps`, `recovery_reason` and
  `recovery_attempts`; `finished_at` stays `None`, as the log's `ended_at` does.
- `error` is `"<error_type>: <error_message>"`, or only the message when `error_type` is
  empty (a resumed compensation); when both are empty it keeps the error seen before.
- `ended` is true for the ended statuses of [the table](#the-statuses);
  `awaiting_recovery` is true for `forward_recovery`. `SagaStarted` (a new run under the
  same id) clears the new fields.
- Old snapshots without the new fields load with their defaults, as for any field added
  to the projection. Old streams have neither event and read as before (`rolled_back`,
  `failed`).
- `sagaz event-log` prints the projection's status, and for `forward_recovery` the step
  it stopped at; its event lines show `pivot_steps`, `reason` and `attempts`.
- The asset monitor (`sagaz monitor --ui gradio`) offers both statuses in its filter. Its
  transaction detail leaves the `choreography.pivoted` activity out of `steps`, as the
  `__transaction__` marker, and shows a pivot notice's kind as `pivot` (by the read
  rule, so old rows too).

The listings of #674 (shipped) read, per saga: id, name, tenant, `failed_step` and when
it stopped.

- **Orchestrated**, `sagaz saga list --status <status>`: with `--storage-url`, the
  classic `list_sagas(status=)`, leaving out the tracker's `choreography` records and
  sagaz's reserved ones, with the `failed_step` from the saga's record (its first step
  that failed) and `updated_at` as when it stopped; with `--saga-log-url`, the
  orchestrated `saga_transaction` rows with that status, `updated_at` as when it stopped
  and the `failed_step` from the last `SagaPartiallyCommitted` /
  `SagaStoppedForRecovery`. A saga on the unified layout is on the log, and in the saga
  storage only if it also has `SagaConfig.storage`: list the log for it.
- **Choreographed**, `sagaz choreography list --status <status>`: the tracker's records
  (`--storage-url`) or the log's choreographed rows (`--saga-log-url`) with that status;
  the failed participant is in the tracker's `failure`, and when it stopped is the
  transaction's `ended_at`.
- Both read one tenant (`--tenant`, default `default`), or every tenant with
  `--all-tenants`; each row names its tenant. They print a page (`--limit`, 50 by
  default, and `--offset`), as a table or, with `--json`, as a JSON list.

The waiting gauge of #674 is `sagaz_saga_needs_attention{saga_name, status}`: how many
sagas of a name are `partially_committed` or `forward_recovery` in the saga storage,
set by `SagaStallMonitor` from one indexed count per poll
([observability-signals.md](../monitoring/observability-signals.md)).

## Who implements what

| Part | Issue |
|---|---|
| The two events, their payloads, `_EVENT_TYPES`, `TERMINAL_EVENTS`, `Publication` selectors, the schema registry example | #720 (shipped) |
| `_record_outcome`, no `CompensationStarted` before a stop, `resume_compensation` | #720 (shipped) |
| The unified log: `_STATUS`, ended statuses, `forward_recovery` with context and no `ended_at` | #720 (shipped) |
| `EventKind.PIVOT`, the PostgreSQL migration, the read rule (`LogEvent.is_pivot_notice`, `classified_kind`) on what the codecs and the CDC reader return | #720 (shipped) |
| Writing `pivot` (`PIVOT_NOTICE_KIND`) | one minor release after #720 |
| `migrate`: `FINISHED` and `_status_from` with the new statuses and events, `choreography_kind` for the notice | #720 (shipped) |
| `SagaSummaryProjection`, status reporting, the visualization leaving out the notice activity | #721 (shipped) |
| `FLOW_SUMMARY`, `CHOREOGRAPHY_SUMMARY`, `SAGA_SUMMARY`, `fact_saga_lifecycle.partially_committed_at`, the analytics `FINISHED`, `_CHOREOGRAPHY_STATUSES` and `_kind`, the notice activity left out of the steps | #722 (shipped) |
| The Flink SQL and Iceberg summaries, `sagaz_flow_transactions{status}` | #722 (shipped) |
| Transition tests for both styles, the migration on an old schema, old-row fixtures (including the `migrate` exception), embedded and lakehouse parity, the execution-guarantee matrix | #723 (shipped) |
| `sagaz saga list` and `sagaz choreography list --status`, and the waiting gauge | #674 (shipped) |
| `SagaResumed`, `SagaResolved` and the API that records them | not in #673: a follow-up issue |
| Forward recovery for a choreography | #665 |
