# Which feature do I need?

Most services need what [your first saga service](first-saga-service.md) covers: a saga
per request, a saga log in PostgreSQL, one run per id, failure handling, tests and looking
a run up. Reach for the rest when the need comes up:

| You need to… | Use | Guide |
|---|---|---|
| Publish events reliably when a saga's steps run | Transactional outbox and its worker | [Optimistic sending](messaging/optimistic-sending.md) |
| Stream the outbox from the database log instead of polling | CDC (PostgreSQL logical replication, Debezium) | [CDC](integrations/cdc.md) |
| Coordinate services by events, with no orchestrator | Choreography | [Choreography](choreography/index.md) |
| Wait for an approval or a webhook, for minutes or days | Choreography with a deadline | [Waiting for a person](waiting-for-a-person.md) |
| Keep an audit trail of every event of a run | The saga log's events, read as a stream | [Event sourcing](state/event-sourcing.md) |
| Know where a saga's state, events and outbox are kept | Unified saga log | [Unified saga log](state/unified-saga-log.md) |
| Isolate customers' sagas and data | Multi-tenancy | [Multi-tenancy](orchestration/multi-tenancy.md) |
| Run steps in a specific region (data residency) | Multi-region | [Multi-region](orchestration/multi-region.md) |
| Stop after a pivot for a person to resume or resolve | Forward recovery | [Pivots and forward recovery](orchestration/pivots-and-forward-recovery.md) |
| Finish the sagas whose process died, see where each step is | `RecoveryWorker`, step charts | [Step charts](orchestration/step-statechart.md) |
| Re-run a saga from a past point, for debugging | Snapshots and replay | [Saga replay](state/saga-replay.md) |
| Analytics over months of runs | Fluss and Iceberg lakehouse | [Lakehouse analytics](../operations/analytics.md) |
