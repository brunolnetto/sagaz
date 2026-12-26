# Storage

Until now each saga lived in an in-memory saga log, lost with the process. Give sagaz
a saga log in a database, and it records every saga's state as it runs. You can then
look a saga up later, from another process. The protections of
[Running once](run-once.md) then hold across your whole service.

```python title="storage.py"
--8<-- "docs/library/tour/code/storage.py"
```

It prints:

```text
--8<-- "docs/library/tour/code/storage.out"
```

What to notice:

- **`SagaConfig(saga_log=...)`** is all a saga needs: a store, or a URL such as
  `"postgresql://..."`. To set it once for every saga, call
  `sagaz.configure(SagaConfig(...))` when your application starts.
- **The run has every step's status:** the failed order shows `charge` failed and
  `reserve` compensated. `sagaz saga show order-2 --saga-log-url sqlite://sagas.db`
  prints the same from the command line.
- **SQLite is for one machine.** The PostgreSQL and Redis saga logs have the same
  interface.

## Next

- [Configuration](../configuration.md): storages, brokers and environment variables.
- [Unified saga log](../state/unified-saga-log.md): state, events and outbox in one transaction.
- [Saga replay](../state/saga-replay.md): snapshots, and running a saga again from a step.
- [Your first choreography](choreography.md).
