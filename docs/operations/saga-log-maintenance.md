# Saga log maintenance

Moving existing data into the unified saga log. The tables it fills are in the
[saga log reference](../reference/saga-log.md); exporting the log is in
[Streaming and historical analytics](analytics.md#exporting-the-log).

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
- `consumer_inbox`;
- projection and replay snapshots.

It writes them into the unified tables and leaves the old tables untouched. Running it
again adds nothing: transactions are inserted once, activities, snapshots and
deadlines are upserted, deliveries are claimed once, and a transaction's log is only
filled while it is empty.

Orchestrated steps migrated from the old layout are attributed to the participant
`orchestrator`, because the old tables do not record which service ran them.
