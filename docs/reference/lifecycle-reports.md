# Lifecycle statuses in reports

Every summary counts the same statuses under the same names, so the lakehouse summaries
equal the embedded one on the same log. This page lists the columns, where each engine
reads a status, and how the saga log stores a choreography's pivot notice. The statuses
themselves are defined in [Saga lifecycle](saga-lifecycle.md#the-statuses). How to run
the reports is in [Analytics](../operations/analytics.md).

## Status columns

`SagaQueries.FLOW_SUMMARY`, `SagaQueries.CHOREOGRAPHY_SUMMARY`, the Flink SQL
`FLOW_SUMMARY` and the Iceberg `FLOW_SUMMARY` have these columns, in this order:

| Column | Counts |
|---|---|
| `transactions` | every transaction |
| `completed` | `completed` |
| `rolled_back` | `rolled_back` only: clean rollbacks |
| `partially_committed` | `partially_committed` |
| `forward_recovery` | `forward_recovery` |
| `failed` | `failed` |
| `in_flight` | `executing` and `compensating` |
| `compensation_rate_pct` | see below |
| `p50_duration_ms`, `p95_duration_ms` | over the durations below |

`CHOREOGRAPHY_SUMMARY` adds `avg_participants` at the end.

- **`compensation_rate_pct`** is the share of ended transactions that did not complete:
  `100 × (rolled_back + partially_committed + failed) / (completed + rolled_back +
  partially_committed + failed)`. `forward_recovery` is in neither part: it has not
  ended, and nothing was compensated.
- **Orchestrated durations** run from the start to the event that ended the run, for
  `completed`, `rolled_back` and `partially_committed`. `failed` and `forward_recovery`
  have none.
- **Choreographed durations** run from the first to the last non-lifecycle event, for
  every ended status, `partially_committed` included. Pivot notices count in that span.

## Where each engine reads the status

- **Embedded (DuckDB), orchestrated:** `dim_saga.status`, from the log's
  `saga_transaction` row. `fact_saga_lifecycle` has `partially_committed_at`, set from
  `updated_at` for that status. The durations of `FLOW_SUMMARY` and
  `SAGA_LIFECYCLE_MILESTONES` end at `COALESCE(completed_at, rolled_back_at,
  partially_committed_at)`.
- **Embedded (DuckDB), choreographed:** `fact_choreography_transaction.status`.
  `partially_committed` is in `FINISHED` in `analytics/_choreography.py`, so it gets an
  `ended_at` and a duration. It is also in `_CHOREOGRAPHY_STATUSES` in
  `analytics/sources.py`, so the row's status wins over the projection, as for the others.
- **Flink SQL and Iceberg:** the status `CASE` maps the lifecycle events to statuses:
  - `SagaPartiallyCommitted` to `partially_committed`;
  - `SagaStoppedForRecovery` to `forward_recovery`;
  - `SagaResumed` to `executing`, and `SagaResolved` to its payload's `resolution`, each
    counted only when the status before it is `forward_recovery`;
  - `TransactionStatusChanged` passes its status through.

  The two queries are the same SQL in two dialects.
- **`sagaz_flow_transactions{status}`**, the Iceberg collector, has a series per status.
  Its `forward_recovery` series is a gauge of orchestrated sagas waiting for a person, at
  the export's freshness.

## Other reports

- **`SAGA_SUMMARY`** has `partially_committed` and `forward_recovery` columns.
  `compensated` counts `rolled_back` and `compensating`.
- **`CHOREOGRAPHY_PARTICIPANTS` and `CHOREOGRAPHY_HOP_LATENCY`** count kind `business`
  only. The analytics `_kind` gives a pivot notice the kind `pivot`, so notices are left
  out, old rows included.
- **`fact_choreography_event.kind`** is `pivot` for a notice. `event_count` counts every
  event of a transaction, control events included.
- **`CHOREOGRAPHY_FAILURES`:** `left_inconsistent` counts `failed`.
- **`THROUGHPUT`** (Flink SQL): `events` counts every log entry.

## The pivot notice

`choreography.pivoted` is a control event, like `choreography.compensate`. Each
participant also records it as an activity: `commit()` stores it with `record_action`,
and `split()` reads it back. So a compensation knows from the notice's `lineage` what
stays done.

The activity is named `choreography.pivoted`, with status `completed`. It is state, not a
report. Readers that show or count a participant's work leave it out, as they leave out
the `__transaction__` marker:

- the visualization's transaction detail (`steps`);
- every report on `saga_activity`: the analytics step records and `fact_execution`.

The tracker leaves the notice out of `participants`.

### The log kinds of choreography events

`choreography_kind` in `saga_log/_model.py` gives each choreography event its `kind` on
the log. The participant state and `migrate` both use it:

| Event types | Kind written |
|---|---|
| `choreography.compensate` | `compensate` |
| `choreography.compensated` | `compensated` |
| The six forward recovery events (`RECOVERY_EVENTS`) | `recovery` (`RECOVERY_KIND`) |
| `choreography.pivoted` | `business` (`PIVOT_NOTICE_KIND`) |
| Any other event | `business` |

Readers classify by event type, whatever kind was stored:

- `LogEvent.is_pivot_notice` is true for `choreography.pivoted`;
- `LogEvent.is_recovery_event` is true for the six recovery events;
- `LogEvent.classified_kind` is `pivot` for a pivot notice, `recovery` for a recovery
  event, and the stored `kind` otherwise.

Reports count only kind `business` as business events, so the pivot notice is left out
of them. `kind` is the column every reader filters on: the Flink SQL, the Iceberg
metrics, the analytics tables and the visualization.

### The PostgreSQL schema

The `CHECK` on `saga_log_event.kind` is declared inline, so PostgreSQL names it
`saga_log_event_kind_check`. The schema sets it in two places:

1. The `CREATE TABLE` lists every kind, so a new database gets the full constraint.
2. After it, a `DO` block replaces the constraint of an existing table when it does not
   allow `recovery`. A check that allows `recovery` allows `pivot` too.

```sql
DO $$
DECLARE c record;
BEGIN
    FOR c IN
        SELECT conname FROM pg_constraint
        WHERE conrelid = 'saga_log_event'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%kind%'
          AND pg_get_constraintdef(oid) NOT LIKE '%recovery%'
    LOOP
        EXECUTE format('ALTER TABLE saga_log_event DROP CONSTRAINT %I', c.conname);
    END LOOP;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'saga_log_event'::regclass AND conname = 'saga_log_event_kind_check'
    ) THEN
        ALTER TABLE saga_log_event ADD CONSTRAINT saga_log_event_kind_check
            CHECK (kind IN ('lifecycle', 'business', 'compensate', 'compensated', 'pivot',
                       'recovery'))
            NOT VALID;
    END IF;
END $$;
```

- **Idempotent:** on a table whose constraint allows `recovery`, it finds nothing to drop
  and the constraint exists, so it does nothing.
- **Version-tolerant:** it finds the old constraint by what it checks, not by its name. A
  constraint that PostgreSQL or an operator named otherwise is replaced too.
- **Atomic and serialized:** `apply_schema` runs the saga log's DDL in one transaction,
  under its per-component advisory lock, and only when the DDL's hash changed. There is
  no moment without a check, and two processes opening the log do not both migrate.
- **No table scan:** dropping the constraint and adding it `NOT VALID` take a brief
  `ACCESS EXCLUSIVE` lock and read no rows. `NOT VALID` checks every row written from
  then on. The rows already there passed the old constraint, whose values are a subset
  of the new one, so they need no scan.
- **`VALIDATE CONSTRAINT` is left out.** In the same transaction it would scan the table
  under that lock and block writes. An operator may run it off-peak; it changes nothing
  but the catalog flag.
- **Rows are not touched:** old notices and recovery events keep the kind they were
  written with.

SQLite has no `CHECK` on `kind` (`_sqlite_schema.py`), and the memory store none. The
Fluss table and its Iceberg tier store `kind` as a string. None of them needs a
migration.

## Compatibility

- **The pivot notice's kind.** A reader older than 2.6.1 parses `kind` with
  `EventKind(row["kind"])`, in `_codec.py` and the CDC reader, and fails on `pivot`. So
  writers still give the notice the kind `business`. A later release may switch
  `PIVOT_NOTICE_KIND` to `pivot`; its changelog will say to upgrade every reader first.
  Readers since 2.6.1 classify a notice by its event type, so either kind reads the same.
- **The recovery kind.** 2.7.0 read `recovery` and kept writing `business`; 2.8.0 and
  later write `recovery`. Recovery events written as `business` still read as recovery
  events.
- **The PostgreSQL migration** runs when the first process opens a saga log created
  before 2.7.0, whose constraint lacks `recovery`: once, under the advisory lock, without
  a table scan. Nothing is to be done by hand.
- **Lakehouse summaries before 2.7.0** kept a resumed or resolved saga in
  `forward_recovery`: they did not map `SagaResumed` and `SagaResolved`.
- **`compensation_rate_pct` before 2.6.1** counted a stopped orchestrated saga as
  failed, since it was recorded as `SagaFailed`. A partially committed saga was in it
  already, as rolled back.
- Sagas that failed after a pivot before 2.6.1 keep their old statuses: see
  [Saga lifecycle, Compatibility](saga-lifecycle.md#compatibility).
