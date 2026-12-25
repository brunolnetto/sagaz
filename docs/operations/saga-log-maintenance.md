# Saga log maintenance

Moving existing data into the unified saga log, and keeping its delivery table small.
The tables it fills are in the [saga log reference](../reference/saga-log.md);
exporting the log is in [Streaming and historical analytics](analytics.md#exporting-the-log).

## Retention

The log is the history of every saga: `sagaz saga show`, the reports and the analytics
read its transactions, activities and events, so sagaz never deletes them. To keep that
history somewhere else, export it ([Exporting the log](analytics.md#exporting-the-log):
`sagaz analytics export`, or your own `SagaLogReader`); sagaz has no command that
deletes exported rows from the log.

What grows with the traffic and is not history is `saga_delivery`, one row per event a
participant or consumer handled. Delete old finished rows on a schedule, per tenant:

- choreography participants: `SagaLogParticipantState.prune(older_than, participant=None)`
  ([Retention of handled deliveries](../library/choreography/services.md#prune-handled-deliveries));
- a `ConsumerInbox`: `inbox.cleanup_old_entries(older_than_days)`
  ([Consumer inbox](../library/messaging/consumer-inbox.md)).

Both call `SagaLogStore.delete_deliveries(participant, before)` (a `None` participant
means every participant of the tenant). Reserved deliveries, whose handler is still
running, are never deleted. A redelivery of a deleted event is handled again, so keep
rows longer than your broker can redeliver.

## Migrating existing data

```bash
sagaz migrate unify --source postgresql://... --dry-run   # what would be copied
sagaz migrate unify --source postgresql://...             # copy into the same database
sagaz migrate unify --source sqlite:///old.db --target postgresql://...
```

It reads, across every tenant:

- sagas and their steps, through any saga storage;
- the choreography tracker's records;
- the event store;
- choreography participant state, deliveries and deadlines;
- `consumer_inbox` (2.x; 3.0 deduplicates consumers in `saga_delivery`);
- projection and replay snapshots.

It writes them into the unified tables and leaves the old tables untouched. Running it
again adds nothing: transactions are inserted once, activities, snapshots and
deadlines are upserted, deliveries are claimed once, and a transaction's log is only
filled while it is empty.

### Large databases

No table is read whole into memory. Each old table is read `--batch-size` rows at a
time (1000 by default), and the sagas a page at a time:

- **PostgreSQL** streams each table through a cursor, in a read-only, repeatable-read
  transaction. Each table is read as of one moment, and the copy's writes to the same
  database are not blocked.
- **SQLite** reads one page per query and holds no read open between pages, so the
  copy's writes to the same file go through.

Each saga's event stream is copied whole, in sequence, even when it spans batches.
While it runs, the count copied so far of each kind goes to stderr every 1000 items.

### Checking the copy

After copying, `unify` reads the old layout again and looks each item up in the log:
each transaction, each event of the event store, each activity and participant marker,
each deadline and each snapshot. It prints `Checked: every item is in the unified saga
log.`, or what is missing by kind on stderr, and exits with status 1. Deliveries are not
checked, because the log can only test one by claiming it. `--no-verify` skips the
check; `--dry-run` copies nothing and checks nothing.

### When it stops part way

A run that stops part way (the process killed, the database unreachable) leaves the
old tables as they were, and what it copied consistent: each transaction is written
with its activities and events in one write. Run it again with the same arguments, with
the writers still stopped. What the first run copied is skipped or rewritten with the
same values, the rest is copied, and the check confirms the result.

### Before and after

- **Back up the database first.** `unify` does not change the old tables, but nothing
  takes the unified tables back to their state before it ran. To undo a migration,
  restore the backup.
- Stop the processes that write the old layout while it runs, or let the running sagas
  finish while no new ones start. A saga copied while it runs keeps its status and
  events as of the copy: running `unify` again copies new sagas, but does not update
  one it already copied (the transaction is inserted once, and its log is only filled
  while empty).
- Upgrade the processes to 3.0.0, with `saga_log` set to the log, once the check
  passes ([Migrating to 3.0](../releases/migrating-to-3.0.md)). The old tables can be
  kept, read-only, until you no longer need them.

Orchestrated steps migrated from the old layout are attributed to the participant
`orchestrator`, because the old tables do not record which service ran them.
