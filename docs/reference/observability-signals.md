# Observability Signals: the Missing-Metric Contract

#617 found alert rules that query metrics sagaz never emitted, so they could never fire.
Epic #637 adds the missing signals. This page is the contract its child issues implement
(#733): for each signal, whether sagaz implements it or drops the rule, and the metric's
name, type, meaning, labels and alert.

**Status: done.** Every signal below is emitted (#734, #735, #736), and every alert that
needs one can fire (#737). #674 added one more, the count of sagas that wait for a
person ([below](#sagas-that-wait-for-a-person-674)).

`tests/unit/observability/test_alert_metrics.py` keeps the shipped rules honest. Every
metric a rule, a dashboard or a PromQL example of the docs queries must be registered by
the library or owned by another exporter (Prometheus, kube-state-metrics, cAdvisor).
While the epic ran, a list, `NOT_EMITTED_YET`, let a rule query a metric that was still to
come, if this contract named the issue adding it. The list emptied as the metrics landed,
and #737 removed it: a new alert now lands with its metric. The same test checks that
every metric of the contract table below is registered, and `test_alert_rules.py` checks
that each alert of the [Alerts](#alerts) table is shipped with its expression.

## Decisions

Every signal is **implemented**: none of them is covered by a metric sagaz already
emits, and sagaz can observe each of them. What exists today, and why it is not enough:

| Signal (rule) | Closest existing metric | Why it does not cover the rule | Decision | Owner |
|---|---|---|---|---|
| Stalled sagas (`SagaStuckExecution`, `SagaStuckInRunning`) | `sagaz_saga_active_count{saga_name}` | Counts sagas running in this process, not their age. A saga left `executing` by a crashed process is in storage, not in any process's gauge. The choreography tracker's `stalled` status (`stalled_view`, `stall_after`) is per transaction, on request, and not a metric. | Implement, computed from storage | #734 |
| Saga starts (`SagaNoActivity`) | `sagaz_saga_execution_total`, `sagaz_saga_active_count` | The counter counts sagas that *finished*; a gauge cannot give a rate of starts. No `*_started_total` exists under another name. | Implement, in process | #734 |
| Storage errors (`SagaStorageErrors`) | `sagaz_cdc_errors_total` (CDC only) | No storage backend counts its failures. | Implement, in process | #735 |
| Database pool (`DatabasePoolExhausted`) | none | The asyncpg pools are not exported. | Implement, read on scrape | #735 |
| DLQ age (`DLQStaleMessages`) | `sagaz_dlq_depth` | A count, not an age. | Implement, computed from storage | #736 |
| Outbox lag (`OutboxHighLag`) | `sagaz_outbox_pending_events_total`, `sagaz_cdc_lag_seconds` | The first is a count; the second is observed only when an event *is* processed, so it stays silent while the outbox is stuck. | Implement, computed from storage | #736 |
| CDC connector (`CDCConnectorDown`) | `sagaz_cdc_errors_total{kind="stream"}` | Counts stream failures in the worker; it cannot say that a Debezium connector in Kafka Connect is `FAILED` or `PAUSED`. | Implement, polled | #736 |
| Broker connections (`BrokerConnectionIssues`) | `sagaz_outbox_failed_events_total` | Counts failed publishes of any cause; a lost connection while idle publishes nothing. | Implement, in process | #736 |

`SagaStuckInRunning` and `SagaStorageErrors` were dropped from
`k8s/monitoring/alerts/postgres-alerts.yaml` by #617, because they queried metrics that did
not exist. They come back in the pull request that adds their metric (#734 and #735), with
the expressions below. This contract does not re-add them.

## Contract

All names follow the existing `sagaz_*` convention: `_total` for counters, `_seconds` for
durations, no unit suffix for counts. A new metric gets no pre-2.6.0 name (see
[Metrics Compatibility](metrics-compatibility.md)).

**Where a value is computed** matters for the alert:

- *in process*: the code that sees the event updates the metric. Each process reports its
  own series; aggregate with `sum`.
- *from storage, on poll*: a background task in the process that owns the storage (the
  outbox worker, or a saga-metrics poller) reads an aggregate at a fixed interval
  (default 30 s) and sets a gauge. The poll must be one indexed aggregate query, never a
  scan of all rows, and runs in the system scope, across tenants. Every replica that polls
  reports the same value; aggregate with `max`, never `sum`.
- *on scrape*: a custom collector reads in-memory state when Prometheus scrapes. No I/O.

No metric has a `tenant_id`, `saga_id`, `event_id` or `correlation_id` label: they are
unbounded. Per-tenant and per-instance detail stays in storage, the CLI and the logs.
`saga_name` and `event_type` are bounded by the code that defines them, as in the metrics
sagaz already emits.

| Metric | Type | Labels (values) | Semantics | Computed | Alert | Owner |
|---|---|---|---|---|---|---|
| `sagaz_saga_max_idle_seconds` | gauge | `saga_name`; `status` (`executing`, `compensating`) | Seconds since the last recorded progress (`updated_at`) of the least recently updated saga in that status, per saga name. A series exists only while such a saga exists. | From storage, on poll | `SagaStuckExecution`, `SagaStuckInRunning` | #734 |
| `sagaz_saga_stalled` | gauge | `saga_name`; `status` (`executing`, `compensating`) | Number of sagas in that status with no recorded progress for longer than `stall_after` (default 300 s), the same rule as the choreography tracker's `stalled` status. | From storage, on poll | none (dashboards) | #734 |
| `sagaz_saga_needs_attention` | gauge | `saga_name`; `status` (`partially_committed`, `forward_recovery`) | Number of sagas in that status in the saga storage: they failed after a pivot and wait for a person (docs/reference/saga-lifecycle.md). A series exists only while such a saga exists; a saga leaves it when its record leaves the storage. | From storage, on poll | none (dashboards; `SagaNeedsAttention` fires on `sagaz_saga_execution_total`) | #674 |
| `sagaz_saga_started_total` | counter | `saga_name` | Sagas started: incremented once per run, when the saga starts executing (`MetricsSagaListener.on_saga_start`, the same call that increments `sagaz_saga_active_count`). A run resumed after a crash should not count again; #734 documents what `on_saga_start` does on resume. | In process | `SagaNoActivity` | #734 |
| `sagaz_storage_errors_total` | counter | `store` (`saga`, `outbox`, `snapshot`, `event_store`, `saga_log`); `backend` (`postgresql`, `sqlite`, `redis`, `memory`, `s3`, `filesystem`); `operation` (the storage method, e.g. `save`, `load`, `delete`, `list`, `update_step`, `claim`, `mark_sent`, `cleanup`); `kind` (`connection`, `timeout`, `serialization`, `transaction`, `concurrency`, `capacity`, `other`) | A storage call that raised to its caller, counted once per failed call after the backend's own retries. A miss (`NotFoundError`, or a `None` return) is not an error. | In process | `SagaStorageErrors` | #735 |
| `sagaz_db_pool_available` | gauge | `backend` (`postgresql`); `pool` (`saga`, `outbox`, `snapshot`, `event_store`, `saga_log`, `shared`) | Connections that can still be acquired: maximum pool size minus connections in use, so 0 means the next acquire waits. | On scrape | `DatabasePoolExhausted` | #735 |
| `sagaz_db_pool_max` | gauge | as above | The pool's maximum size, to plot saturation (`1 - available / max`). | On scrape | none (dashboards) | #735 |
| `sagaz_dlq_oldest_message_age_seconds` | gauge | none | Seconds since the oldest event still in the dead letter queue entered it (`dead_letter_at`, else `created_at`). 0 when the queue is empty. | From storage, on poll | `DLQStaleMessages` | #736 |
| `sagaz_outbox_lag_seconds` | gauge | none | Seconds since the oldest `pending` outbox event was created. 0 when nothing is pending. Unlike `sagaz_cdc_lag_seconds`, it grows while nothing is processed. | From storage, on poll | `OutboxHighLag` | #736 |
| `sagaz_cdc_connector_status` | gauge | `source` (`debezium`, `pg_logical`); `connector` (the configured connector or slot name) | 1 while the CDC source runs, 0 otherwise. Debezium: polls Kafka Connect's `GET /connectors/<name>/status` (`connector_status`, `is_running`); 0 when the connector or a task is not `RUNNING`, or Kafka Connect cannot be reached. `pg_logical`: 1 while the worker consumes the replication stream, 0 after it fails and until it reconnects. | Polled (Debezium) / in process (`pg_logical`) | `CDCConnectorDown` | #736 |
| `sagaz_broker_connection_errors_total` | counter | `broker` (`kafka`, `rabbitmq`, `redis`, `memory`); `operation` (`connect`, `publish`, `health_check`, `declare`) | Times an outbox broker raised `BrokerConnectionError`: a failed connect, a publish or health check on a lost connection, or a RabbitMQ `declare_queue` while not connected (`declare`, added by #737). | In process | `BrokerConnectionIssues` | #736 |

The cardinality is bounded by the label values above: at most a few series per saga name
for the saga gauges, and a few dozen series in all for the others.

## Alerts

| Alert | File | Expression | For | Severity | Owner |
|---|---|---|---|---|---|
| `SagaStuckExecution` | `alertmanager-rules.yml` | `max by (saga_name, status) (sagaz_saga_max_idle_seconds) > 300` | 1m | warning | #734 |
| `SagaStuckInRunning` | `postgres-alerts.yaml` | `max by (saga_name, status) (sagaz_saga_max_idle_seconds) > 3600` | 10m | critical | #734 |
| `SagaNoActivity` | `alertmanager-rules.yml` | `sum(rate(sagaz_saga_started_total[10m])) == 0` | 15m | warning | #734 |
| `SagaStorageErrors` | `postgres-alerts.yaml` | `sum by (store, backend, operation) (rate(sagaz_storage_errors_total[5m])) > 1` | 5m | warning | #735 |
| `DatabasePoolExhausted` | `alertmanager-rules.yml` | `min by (backend, pool) (sagaz_db_pool_available) == 0` | 1m | critical | #735 |
| `DLQStaleMessages` | `alertmanager-rules.yml` | `max(sagaz_dlq_oldest_message_age_seconds) > 86400` | 0m | warning | #736 |
| `OutboxHighLag` | `alertmanager-rules.yml` | `max(sagaz_outbox_lag_seconds) > 60` | 2m | warning | #736 |
| `CDCConnectorDown` | `alertmanager-rules.yml` | `min by (source, connector) (sagaz_cdc_connector_status) == 0` | 2m | critical | #736 |
| `BrokerConnectionIssues` | `alertmanager-rules.yml` | `sum by (broker) (increase(sagaz_broker_connection_errors_total[5m])) > 0` | 1m | warning | #736 |

Thresholds are starting points; tune them to your sagas. Notes on the expressions:

- `SagaStuckExecution` used to query `sagaz_saga_running_duration_seconds` with a
  `saga_id` label: one series per saga, unbounded. The contract measures time without
  progress, per saga name, so a long saga that keeps completing steps is not stuck.
- `SagaNoActivity` stays silent until some process has started a saga (a counter has no
  series before its first increment), so it does not fire in a deployment that does not
  run sagas.
- `CDCConnectorDown` used `absent(sagaz_cdc_connector_status{status="running"})`, which
  fires in every deployment without CDC. A dead worker takes the gauge with it: the `up`
  alerts cover that case.
- `BrokerConnectionIssues` used `sagaz_broker_connection_errors_total > 0`: a counter stays
  above 0 after its first error, so the alert would have fired until the process
  restarted. It now looks at the last 5 minutes.
- `DatabasePoolExhausted` and the storage-derived gauges aggregate with `min` or `max`,
  so several replicas reporting the same pool or the same table do not add up.
- `postgres-alerts.yaml` had another `OutboxHighLag` alert, on the pending-event count.
  #737 renamed it `OutboxBacklogCritical` (and `OutboxElevatedLag`, also a count,
  `OutboxBacklogElevated`): `OutboxHighLag` is the age of the oldest pending event. A
  test now refuses two rules with one name and different expressions.

## What each child issue does

- **#734** (done) registers `sagaz_saga_max_idle_seconds`, `sagaz_saga_stalled` and
  `sagaz_saga_started_total`, removes the two saga entries from `NOT_EMITTED_YET`, and
  re-adds `SagaStuckInRunning`:
  - **The poller** is `SagaStallMonitor` (`sagaz.observability.monitoring`), opt-in:
    start it in a process that owns the saga storage, next to `start_metrics_server`
    (`SagaStallMonitor(storage).start()` in a running event loop, or `async with`). The
    gauges are process-wide, so run one monitor per process; each poll runs in
    `system_scope()`, and on PostgreSQL that sets `app.tenant_id = '*'`, which the RLS
    policy admits, so it sees every tenant without a privileged role. A failed poll is
    logged and keeps the last values; `stop()` removes the series.
  - **The query** is the storage's `saga_idle_summary(stall_after)`: one `GROUP BY
    saga_name, status` over the `executing` and `compensating` sagas, with `MIN(updated_at)`
    and a count older than `stall_after`. sagaz's reserved records are left out.
    PostgreSQL and SQLite read it from a new partial index, `idx_sagas_active` on
    `(saga_name, status, updated_at) WHERE status IN ('executing', 'compensating')`,
    created idempotently with the schema. The memory storage computes it from its dicts.
    Redis cannot answer it with one indexed query (no index by `updated_at`), so the
    monitor refuses a Redis storage with a `TypeError`.
  - **What is covered.** Orchestrated sagas whose state is in a saga storage, and
    choreographed transactions that a `ChoreographyTracker` keeps in one (saga name
    `choreography`, `updated_at` moved by every event), so no separate
    `sagaz_choreography_*` gauge is added. Not covered: a tracker that keeps its state in
    memory or on the unified saga log, and the unified log's `saga_transaction` table,
    whose `updated_at` moves only on status changes, not on each step, so it would report
    a long saga that keeps completing steps as stuck. An orchestrated saga on the unified
    layout is covered when it also has `SagaConfig.storage`.
  - **The started counter** is incremented by `PrometheusMetrics.saga_started`, which
    `MetricsSagaListener.on_saga_start` calls once per `run()`, after the saga is stored
    and before its first step; a run refused because its `saga_id` exists is not
    counted. `resume_compensation()` does not call `on_saga_start`, so resuming
    a crashed run's compensation does not count again. `run_from_snapshot()` starts a new
    run, with a new saga id, and counts once. For a choreography the tracker calls it
    once per transaction it first records.
- **#735** registers `sagaz_storage_errors_total` in every storage backend, with a parity
  test across backends, and `sagaz_db_pool_available` / `sagaz_db_pool_max` for each
  asyncpg pool; removes `sagaz_db_pool_available` from `NOT_EMITTED_YET`; re-adds
  `SagaStorageErrors`. **Done.** See [Storage errors and pools](#storage-errors-and-pools-735)
  for how the three metrics are emitted.
- **#736** (done) registers `sagaz_dlq_oldest_message_age_seconds` and
  `sagaz_outbox_lag_seconds` in the outbox worker's poll, `sagaz_cdc_connector_status` and
  `sagaz_broker_connection_errors_total`, removes their entries from `NOT_EMITTED_YET`,
  and derives `sagaz_dlq_depth` from storage in the same poll:
  - The outbox worker's health poll (`sagaz/core/outbox/_worker_health.py`) runs beside
    `OutboxWorker.start()`, in polling and CDC mode, every `OUTBOX_METRICS_INTERVAL`
    seconds (`OutboxConfig.metrics_poll_interval_seconds`, 30 by default, 0 off). It reads
    `OutboxStorage.get_backlog()` once, in the system scope: one aggregate query on
    PostgreSQL (`idx_outbox_pending`, and `idx_outbox_dead_letter`, added idempotently)
    and SQLite, the in-memory store, and Redis, whose dead letters are indexed in a sorted
    set (`{tp}:dlq:index`) since Redis has no index by status. A saga log's
    `log.outbox_storage()` is one of these backends. A custom backend that does not
    implement `get_backlog()` returns `None` and the gauges stay unset.
  - `sagaz_dlq_depth` keeps its name and type (a gauge without labels), but is now set by
    the same poll instead of being incremented in process: it falls on replay and purge
    and survives restarts. `DLQMessagesPresent` takes its `max`.
  - `sagaz_cdc_connector_status`: `pg_logical` is set by the worker around the stream it
    consumes (`connector` is the slot). Debezium is polled from Kafka Connect when the
    worker knows where it is (`SAGAZ_CDC_CONNECT_URL`, connector `SAGAZ_CDC_CONNECTOR`,
    default `sagaz-outbox`); without it there is no Debezium series.
  - `sagaz_broker_connection_errors_total` is counted in the Kafka, RabbitMQ, Redis and
    in-memory outbox brokers, where they raise `BrokerConnectionError` (connect, publish)
    and where a health-check probe fails. The choreography buses are not counted.
    RabbitMQ's `declare_queue`, which also raises `BrokerConnectionError` when the broker
    is not connected, is counted as `operation="declare"` since #737.
- **#737** (done) reconciles the inventory and the shipped alerts:
  - `NOT_EMITTED_YET` is removed. Rule files are found by content (every YAML file under
    `sagaz/deployment` and `docs` that defines an alert), and the PromQL examples of the
    docs are checked too. Rules and dashboards must use the canonical `sagaz_*` names,
    not the pre-2.6.0 ones (#690).
  - The pending-count `OutboxHighLag` of `postgres-alerts.yaml` is `OutboxBacklogCritical`.
  - `docs/monitoring/alertmanager-rules.yml` is a copy of the rule groups of
    `k8s/monitoring/alertmanager-rules.yml`, and a test fails while they differ. Its own
    `Sagaz*` rules duplicated shipped ones; the [alerting guide](../operations/alerting.md#former-names)
    maps the old names. The Kubernetes file loses its `inhibit_rules`, which Prometheus
    refuses in a rules file; they are in the guide's AlertManager example.
  - Every alert links a runbook section of [alerting.md](../operations/alerting.md#runbooks) that
    names it, and a test checks that the anchor exists.
  - The Helm chart sets `OUTBOX_METRICS_INTERVAL` (`outbox.metricsInterval`), and for
    Debezium `SAGAZ_CDC_CONNECT_URL` and `SAGAZ_CDC_CONNECTOR`
    (`outbox.cdc.debezium.connectUrl`, `connector`), so a chart-deployed worker can emit
    `sagaz_cdc_connector_status`.

## Storage errors and pools (#735)

`sagaz_storage_errors_total`, `sagaz_db_pool_available` and `sagaz_db_pool_max` are
emitted, and `SagaStorageErrors` is back in `postgres-alerts.yaml`.

- **Every backend counts the same way.** The storage interfaces (`SagaStorage`,
  `OutboxStorage`, `SnapshotStorage`, `SagaEventStore`, `SagaLogStore`, and the
  choreography `ParticipantState`) derive from `InstrumentedStorage`
  (`sagaz/core/storage/_error_metrics.py`). When a backend class is defined, it wraps
  each of its public `async` methods, inherited ones included, so a method added later
  is counted too. `operation` is the method name. `backend` comes from the backend's
  module name (`...backends.postgresql.saga` is `postgresql`); a store that only
  delegates to another one (`SagaLogEventStore`, `UnifiedParticipantState`,
  `EncryptedSagaStorage`) is not wrapped, and the store it delegates to counts the
  failure. A choreography participant's state counts as `store="saga"`: it is the
  choreographed saga's state.
- **Once per failed call.** Only the outermost storage call counts: when one storage
  method calls another and lets its error through, that is one failure, under the
  outer method. Retries inside a backend run below that call.
- **What is not an error.** A miss: `NotFoundError`, `SagaNotFoundError`, `KeyError`
  (an outbox event that does not exist), `FileNotFoundError` (a snapshot file that does
  not exist), or a `None` return. `NotImplementedError` neither: it says a backend does
  not offer an operation, and the outbox worker catches it to fall back.
- **`kind`** comes from the exception: sagaz's storage errors by class
  (`ConnectionError`, `SerializationError`, `TransactionError`, `ConcurrencyError`,
  `CapacityError`, `SagaStorageConnectionError`), then the driver's by name (asyncpg's
  `TooManyConnectionsError` is `capacity`, `TransactionRollbackError` and its subclasses
  `transaction`, `QueryCanceledError` and `TimeoutError` `timeout`, redis's `WatchError`
  `concurrency`, a `ConnectionError` `connection`, `JSONDecodeError` `serialization`).
  Anything else is `other`.
- **Pools.** Each store that creates an asyncpg pool registers it under its component
  name (`track_pool` in `sagaz/core/storage/_pool_metrics.py`) and unregisters it before
  closing it; a pool closed another way is dropped at the next scrape. A custom
  collector reads `get_max_size()`, `get_size()` and `get_idle_size()` when Prometheus
  scrapes: `available = max - (size - idle)`. A pool a caller passes in is not
  registered again. Two pools with the same name in one process (two saga stores) are
  added up.

## Sagas that wait for a person (#674)

`SagaNeedsAttention` fires on the increase of `sagaz_saga_execution_total{status=~
"partially_committed|forward_recovery"}`: it says that one happened, not how many still
wait. `sagaz_saga_needs_attention{saga_name, status}` says how many are in the saga
storage now.

- **The poller** is the same `SagaStallMonitor` (#734): each poll also calls the
  storage's `saga_attention_summary()`, in `system_scope()`, when the storage has it
  (memory, SQLite, PostgreSQL). A storage without it keeps the stalled-saga gauges only.
- **The query** is one `GROUP BY saga_name, status` with `COUNT(*)` over the
  `partially_committed` and `forward_recovery` sagas, leaving out sagaz's reserved
  records. PostgreSQL reads it from a new partial index, `idx_sagas_waiting` on
  `(saga_name, status) WHERE status IN ('partially_committed', 'forward_recovery')`,
  created idempotently with the schema (SQLite too); the query repeats the statuses as
  literals, so the planner can always use it, and its cost grows with the waiting sagas,
  not with the table. SQLite's planner may prefer `idx_sagas_status`, an index all the
  same. The memory storage counts its dicts.
- **What is covered.** Orchestrated sagas whose state is in a saga storage, and
  choreographed transactions a `ChoreographyTracker` keeps in one (saga name
  `choreography`, status `partially_committed`). Not covered: the unified saga log's
  `saga_transaction` rows; an orchestrated saga on the unified layout is covered when it
  also has `SagaConfig.storage`. On the log, `sagaz_flow_transactions{status}` of the
  Iceberg collector counts them at the export's freshness (#722).
- **A count, not a queue.** Nothing records `SagaResolved` yet (#715 defines it, the
  operator API of #717 will write it), and a `partially_committed` saga is ended and not
  resumed, so it counts until its record is deleted, for
  example by `cleanup_completed_sagas(older_than, statuses=[SagaStatus.PARTIALLY_COMMITTED])`
  once a person has dealt with it. `sagaz saga list --status <status>` and `sagaz
  choreography list --status partially_committed` list them, per tenant.

## The choreography tracker's listener queue (#740)

With `ChoreographyTracker(listener_dispatch="queued")`, the tracker's listeners run off
the observation path, through a bounded queue. Two counters, in process, without labels,
tell whether that queue holds the tracker up or loses announcements. Neither has an alert.

- `sagaz_choreography_listener_waits_total` (counter): observations that waited for
  room because more than `listener_queue_size` announcements were pending. A rising rate
  means the listeners are slower than the events and slow the bus consumer down.
- `sagaz_choreography_listener_discarded_total` (counter): announcements not made
  because `tracker.stop()` did not drain the queue within `listener_drain_timeout`. Each
  is also logged, with its hooks. It stays 0 while the tracker runs: a queued
  announcement is never dropped then.

## The choreography tracker's memory (#739)

A `ChoreographyTracker` drops an ended transaction from memory `retention_grace` seconds
after it ended, and earlier past `max_transactions`. One gauge, in process, without
labels, tells what the process's trackers hold. It has no alert.

- `sagaz_choreography_tracker_transactions` (gauge): the transactions the trackers of
  the process hold in memory, each as of its last observation: their statuses without a
  store, their folds of the log on the unified saga log, 0 with a saga storage. It is
  the sum over the live trackers of the process, so partitioned trackers in one process
  (`PartitionedTrackers`, #741) are all counted; a tracker that is garbage collected
  leaves the sum at the next update. Across processes, sum the series
  (`sum(sagaz_choreography_tracker_transactions)`). It stays near the transactions in
  progress plus those that ended within the grace, at most `max_transactions` per
  tracker once they have ended; growth past that means transactions that never end.

## A choreography handler that completes after its compensation (#676)

A participant whose handler completes after the participant compensated the transaction
undoes the action at once (see [Saga choreography](../library/choreography.md#a-handler-still-running-when-its-transaction-is-compensated)).
No new metric: the existing counter gains three `outcome` values. None has an alert.

- `sagaz_choreography_compensations_total{participant, outcome}` (counter), with
  `outcome="undone_late"`: actions undone after their handler completed late;
  `"failed_late"`: the same, whose compensation still raised after its retries (the
  transaction is reported `failed`); `"kept_late"`: pivot actions that completed after
  the compensation and stay done (the race of pivots, #571). A rising `undone_late` rate
  means handlers outlive their transactions' deadlines; any `failed_late` or `kept_late`
  needs a person, as a `failed` or `partially_committed` transaction does.

## Related documentation

- [Alerting guide](../operations/alerting.md)
- [Observability reference](../operations/observability.md)
- [Metrics compatibility](metrics-compatibility.md)
