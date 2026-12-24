# Metrics

Every Prometheus metric sagaz registers: its name, type, labels and meaning, the
semantics of the signals that alerts depend on, and the metrics each shipped Grafana
dashboard reads.

- How to expose and scrape them, and set up logging and tracing:
  [Observability](../operations/observability.md).
- The alerts built on them, with their thresholds and runbooks:
  [Alerting](../operations/alerting.md).
- The names before 2.6.0, emitted alongside until 3.0 and removed there (#690):
  [Metric renames in 2.6](../releases/metrics-renames-2.6.md).

All metrics require `prometheus-client` to be installed (`pip install prometheus-client`).

## Conventions

All names follow the `sagaz_*` convention: `_total` for counters, `_seconds` for
durations, no unit suffix for counts. A metric added after 2.6.0 has no pre-2.6.0 name.

**Where a value is computed** matters for the alert:

- *in process*: the code that sees the event updates the metric. Each process reports its
  own series; aggregate with `sum`.
- *from storage, on poll*: a background task in the process that owns the storage (the
  outbox worker, or a saga-metrics poller) reads an aggregate at a fixed interval
  (default 30 s) and sets a gauge. The poll is one indexed aggregate query, never a
  scan of all rows, and runs in the system scope, across tenants. Every replica that polls
  reports the same value; aggregate with `max`, never `sum`.
- *on scrape*: a custom collector reads in-memory state when Prometheus scrapes. No I/O.

No metric has a `tenant_id`, `saga_id`, `event_id` or `correlation_id` label: they are
unbounded. Per-tenant and per-instance detail stays in storage, the CLI and the logs.
`saga_name` and `event_type` are bounded by the code that defines them.

## Saga execution

Recorded by `MetricsSagaListener(metrics=PrometheusMetrics())`, in process. The stall
and attention gauges are set by `SagaStallMonitor`, from storage
([Stalled sagas](#stalled-sagas), [Sagas that wait for a person](#sagas-that-wait-for-a-person)).

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `sagaz_saga_execution_total` | Counter | `saga_name`, `status` | Saga executions by name and final status: `completed`, `rolled_back`, `partially_committed`, `forward_recovery`, or `failed` (a compensation failed too) |
| `sagaz_saga_compensations_total` | Counter | `saga_name` | Saga executions that ended `failed`, `rolled_back` or `partially_committed`, the runs that compensated |
| `sagaz_saga_execution_duration_seconds` | Histogram | `saga_name` | Saga execution duration |
| `sagaz_saga_step_duration_seconds` | Histogram | `saga_name`, `step_name` | Individual step execution durations |
| `sagaz_saga_active_count` | Gauge | `saga_name` | Sagas running in this process |
| `sagaz_saga_step_executions_total` | Counter | `saga_name`, `step_name`, `status` | Step outcomes: `succeeded`, or `failed` after its retries (since 2.6.0) |
| `sagaz_saga_compensation_failures_total` | Counter | `saga_name`, `step_name` | Compensations that still raised after their retries (since 2.6.0) |
| `sagaz_step_retries_total` | Counter | `saga_name`, `step_name` | Retries of a step: attempts after one that failed, counted by the engine whatever the listeners (since 2.9.0). A step that succeeds only after retries shows here before it fails. Not renamed by `prefix` |
| `sagaz_saga_started_total` | Counter | `saga_name` | Saga runs started, once per run; resuming a compensation is not a start |
| `sagaz_saga_max_idle_seconds` | Gauge | `saga_name`, `status` | Seconds since the least recently updated `executing` / `compensating` saga progressed |
| `sagaz_saga_stalled` | Gauge | `saga_name`, `status` | Active sagas with no progress for longer than `stall_after` (300 s) |
| `sagaz_saga_needs_attention` | Gauge | `saga_name`, `status` | Sagas `partially_committed` or in `forward_recovery`, waiting for a person |

`PrometheusMetrics(prefix=...)` replaces the `sagaz_saga` part of these names.

**Source:** `sagaz/observability/monitoring/prometheus.py` (`PrometheusMetrics`),
`sagaz/observability/monitoring/saga_stall.py` (`SagaStallMonitor`).

## Outbox worker

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `sagaz_outbox_batch_processed_total` | Counter | `worker_id` | Batches processed |
| `sagaz_outbox_published_events_total` | Counter | `worker_id`, `event_type` | Events successfully published to the broker |
| `sagaz_outbox_failed_events_total` | Counter | `worker_id`, `event_type` | Publish attempts that failed |
| `sagaz_outbox_dead_letter_events_total` | Counter | `worker_id`, `event_type`, `error_type` | Events moved to the dead letter queue (`error_type`: the event's recorded error type, `unknown` when none) |
| `sagaz_outbox_retry_attempts_total` | Counter | `worker_id` | Retry attempts (one per failed publish) |
| `sagaz_outbox_pending_events_total` | Gauge | none | Pending events in the outbox, read from storage |
| `sagaz_outbox_processing_events_total` | Gauge | `worker_id` | Events of the batch being processed |
| `sagaz_outbox_batch_size` | Gauge | `worker_id` | Size of the last claimed batch |
| `sagaz_outbox_publish_duration_seconds` | Histogram | `worker_id`, `event_type` | Time to publish an event to the broker |
| `sagaz_outbox_lag_seconds` | Gauge | none | Seconds since the oldest pending event was created (0 when none), from storage |
| `sagaz_dlq_depth` | Gauge | none | Events in the dead letter queue, from storage: falls on replay and purge, survives restarts |
| `sagaz_dlq_oldest_message_age_seconds` | Gauge | none | Seconds since the oldest DLQ event entered the queue (0 when empty), from storage |
| `sagaz_broker_connection_errors_total` | Counter | `broker`, `operation` | Outbox broker connection errors (`operation`: `connect`, `publish`, `health_check`, `declare`) |
| `sagaz_cdc_connector_status` | Gauge | `source`, `connector` | 1 while the CDC source runs, 0 otherwise |
| `sagaz_cdc_lag_seconds` | Histogram | `source` | Time from the commit of an outbox insert to the end of its processing |
| `sagaz_cdc_events_total` | Counter | `source` | Outbox events received from the CDC source and processed |
| `sagaz_cdc_errors_total` | Counter | `source`, `kind` | CDC errors (`kind`: `event`, an event's processing raised; `mark_sent`, marking it sent failed; `stream`, the source stream failed) |

The storage-derived gauges (`sagaz_outbox_lag_seconds`, `sagaz_dlq_depth`,
`sagaz_dlq_oldest_message_age_seconds`) are set every `OUTBOX_METRICS_INTERVAL`
seconds (30 by default) by every worker replica, which all report the same value:
aggregate them with `max`, never `sum`. See [Outbox backlog and DLQ](#outbox-backlog-and-dlq).
The CDC metrics are described in [Change data capture](../library/integrations/cdc.md#metrics).

**Source:** `sagaz/core/outbox/_worker_metrics.py`, `sagaz/core/outbox/_worker_health.py`,
`sagaz/core/outbox/_worker_cdc.py`, `sagaz/core/outbox/brokers/_metrics.py`.

## Optimistic publisher

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `sagaz_outbox_optimistic_send_attempts_total` | Counter | none | Optimistic send attempts |
| `sagaz_outbox_optimistic_send_success_total` | Counter | none | Successful optimistic sends |
| `sagaz_outbox_optimistic_send_failures_total` | Counter | `reason` | Failed optimistic sends, which fall back to polling (`reason`: `timeout`, or the exception's class name) |
| `sagaz_outbox_optimistic_send_latency_seconds` | Histogram | none | Latency of the optimistic send operation |

**Source:** `sagaz/core/outbox/optimistic_publisher.py`

## Consumer inbox

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `sagaz_inbox_processed_total` | Counter | `consumer_name`, `event_type` | Events processed |
| `sagaz_inbox_duplicates_total` | Counter | `consumer_name`, `event_type` | Duplicate events skipped |
| `sagaz_inbox_processing_duration_seconds` | Histogram | `consumer_name`, `event_type` | Time to process an event |

**Source:** `sagaz/core/outbox/consumer_inbox.py`. Since 3.0 the processing time is a
metric only: the 2.x `consumer_inbox.processing_duration_ms` column is gone with the table.

## Storage

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `sagaz_storage_errors_total` | Counter | `store`, `backend`, `operation`, `kind` | Storage calls that raised to their caller after the backend's retries; a miss is not counted |
| `sagaz_db_pool_available` | Gauge | `backend`, `pool` | Connections that can still be acquired from an asyncpg pool sagaz created (max size - in use); 0 means exhausted |
| `sagaz_db_pool_max` | Gauge | `backend`, `pool` | Maximum size of that pool |
| `sagaz_event_store_events_total` | Counter | `saga_name`, `event_type`, `outcome` | Saga events appended to the event store ([Event-sourced sagas](../library/state/event-sourcing.md#metrics)) |
| `sagaz_event_store_snapshots_total` | Counter | `saga_name`, `outcome` | Snapshots of saga projections written to the event store |

Label values and semantics: [Storage errors and pools](#storage-errors-and-pools).

**Source:** `sagaz/core/storage/_error_metrics.py`, `sagaz/core/storage/_pool_metrics.py`,
`sagaz/core/storage/event_store/recorder.py`.

## Choreography

Label values are in [Saga choreography](../library/choreography.md#metrics).

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `sagaz_choreography_events_total` | Counter | `participant`, `event_type`, `outcome` | Events delivered to participants, by outcome |
| `sagaz_choreography_handler_seconds` | Histogram | `participant`, `event_type` | Time spent in event handlers |
| `sagaz_choreography_handler_retries_total` | Counter | `participant`, `event_type` | Retries of a handler: attempts after one that failed (since 2.10.0). A handler that succeeds only after retries shows here before it fails |
| `sagaz_choreography_events_unverified_total` | Counter | `participant`, `event_type`, `reason` | Events that failed signature verification before a participant claimed them (since 2.12.0). `reason`: `unsigned`, `malformed`, `unknown_key`, `revoked_key`, `wrong_signer`, `bad_signature`. Counted with `verify="report"` (handled anyway) and `"enforce"` (refused) |
| `sagaz_choreography_compensations_total` | Counter | `participant`, `outcome` | Compensations run by participants, by outcome ([late handlers](#a-choreography-handler-that-completes-after-its-compensation)) |
| `sagaz_choreography_deadlines_expired_total` | Counter | `participant` | Transactions compensated because their deadline expired |
| `sagaz_choreography_events_without_lineage_total` | Counter | `participant`, `source` | Events delivered with a cause and no lineage leading to it (an older producer) |
| `sagaz_choreography_arrival_delay_seconds` | Histogram | `participant`, `event_type`, `outcome` | Event time to the participant's recording time, per delivery ([Time axes](time-axes.md)) |
| `sagaz_choreography_arrivals_skewed_total` | Counter | `participant`, `source` | Deliveries recorded before their event time: the publisher's clock is ahead |
| `sagaz_choreography_contract_violations_total` | Counter | `participant`, `event_type`, `violation` | Emissions refused because they differ from the participant's role ([Choreography protocol](choreography-protocol.md)) |
| `sagaz_choreography_version_mismatch_total` | Counter | `participant`, `source`, `major` | Events stamped with another major of the receiving participant's choreography |
| `sagaz_choreography_listener_waits_total` | Counter | none | Tracker observations that waited for room in the full listener queue ([below](#the-choreography-trackers-listener-queue)) |
| `sagaz_choreography_listener_discarded_total` | Counter | none | Tracker announcements discarded because `stop()` timed out draining the queue |
| `sagaz_listener_queue_waits_total` | Counter | `queue` | Listener calls that waited for room in a full listener queue (since 2.12.0): `queue` is `engine` (a `ChoreographyEngine(listener_dispatch="queued")`) or `saga` (`SagaConfig(listener_dispatch="queued")`) |
| `sagaz_listener_queue_discarded_total` | Counter | `queue` | Listener calls discarded because a queue's stop timed out draining it (since 2.12.0) |
| `sagaz_choreography_tracker_transactions` | Gauge | none | Transactions the trackers of the process hold in memory ([below](#the-choreography-trackers-memory)) |

## Multi-region

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `sagaz_cross_region_latency_seconds` | Histogram | `from_region`, `to_region`, `kind` | Round trip of a saga step run in another region |
| `sagaz_region_failover_total` | Counter | `from_region`, `to_region`, `reason` | Times a region's steps started running in another region |

Label values: [Multi-region](../library/orchestration/multi-region.md#metrics).

## Analytics exporter

The Iceberg collectors of the analytics exporter register `sagaz_flow_transactions`,
`sagaz_flow_compensation_rate_percent`, `sagaz_flow_duration_milliseconds`,
`sagaz_flow_report_age_seconds`, `sagaz_flow_report_errors_total`,
`sagaz_log_export_events_total`, `sagaz_log_export_errors_total` and
`sagaz_log_export_lag_seconds`. Their labels and meaning are in
[Fluss and Iceberg analytics](../operations/analytics.md#prometheus-and-grafana).

## Signals contract

Epic #637 added the signals that the shipped alert rules query. For each: its type,
labels, semantics, where it is computed, and the alert that reads it
([Alerting](../operations/alerting.md) has the thresholds and runbooks).

| Metric | Type | Labels (values) | Semantics | Computed | Alert |
|---|---|---|---|---|---|
| `sagaz_saga_max_idle_seconds` | gauge | `saga_name`; `status` (`executing`, `compensating`) | Seconds since the last recorded progress (`updated_at`) of the least recently updated saga in that status, per saga name. A series exists only while such a saga exists. | From storage, on poll | `SagaStuckExecution`, `SagaStuckInRunning` |
| `sagaz_saga_stalled` | gauge | `saga_name`; `status` (`executing`, `compensating`) | Number of sagas in that status with no recorded progress for longer than `stall_after` (default 300 s), the same rule as the choreography tracker's `stalled` status. | From storage, on poll | none (dashboards) |
| `sagaz_saga_needs_attention` | gauge | `saga_name`; `status` (`partially_committed`, `forward_recovery`) | Number of sagas in that status in the saga storage: they failed after a pivot and wait for a person ([Saga lifecycle](saga-lifecycle.md)). A series exists only while such a saga exists; a saga leaves it when its record leaves the storage. | From storage, on poll | none (dashboards; `SagaNeedsAttention` fires on `sagaz_saga_execution_total`) |
| `sagaz_saga_started_total` | counter | `saga_name` | Sagas started: incremented once per run, when the saga starts executing (`MetricsSagaListener.on_saga_start`, the same call that increments `sagaz_saga_active_count`). See [Stalled sagas](#stalled-sagas) for resumed runs. | In process | `SagaNoActivity` |
| `sagaz_storage_errors_total` | counter | `store` (`saga`, `outbox`, `snapshot`, `event_store`, `saga_log`); `backend` (`postgresql`, `sqlite`, `redis`, `memory`, `s3`, `filesystem`); `operation` (the storage method, e.g. `save`, `load`, `delete`, `list`, `update_step`, `claim`, `mark_sent`, `cleanup`); `kind` (`connection`, `timeout`, `serialization`, `transaction`, `concurrency`, `capacity`, `other`) | A storage call that raised to its caller, counted once per failed call after the backend's own retries. A miss (`NotFoundError`, or a `None` return) is not an error. | In process | `SagaStorageErrors` |
| `sagaz_db_pool_available` | gauge | `backend` (`postgresql`); `pool` (`saga`, `outbox`, `snapshot`, `event_store`, `saga_log`, `shared`) | Connections that can still be acquired: maximum pool size minus connections in use, so 0 means the next acquire waits. | On scrape | `DatabasePoolExhausted` |
| `sagaz_db_pool_max` | gauge | as above | The pool's maximum size, to plot saturation (`1 - available / max`). | On scrape | none (dashboards) |
| `sagaz_dlq_oldest_message_age_seconds` | gauge | none | Seconds since the oldest event still in the dead letter queue entered it (`dead_letter_at`, else `created_at`). 0 when the queue is empty. | From storage, on poll | `DLQStaleMessages` |
| `sagaz_outbox_lag_seconds` | gauge | none | Seconds since the oldest `pending` outbox event was created. 0 when nothing is pending. Unlike `sagaz_cdc_lag_seconds`, it grows while nothing is processed. | From storage, on poll | `OutboxHighLag` |
| `sagaz_cdc_connector_status` | gauge | `source` (`debezium`, `pg_logical`); `connector` (the configured connector or slot name) | 1 while the CDC source runs, 0 otherwise. Debezium: polls Kafka Connect's `GET /connectors/<name>/status` (`connector_status`, `is_running`); 0 when the connector or a task is not `RUNNING`, or Kafka Connect cannot be reached. `pg_logical`: 1 while the worker consumes the replication stream, 0 after it fails and until it reconnects. | Polled (Debezium) / in process (`pg_logical`) | `CDCConnectorDown` |
| `sagaz_broker_connection_errors_total` | counter | `broker` (`kafka`, `rabbitmq`, `redis`, `memory`); `operation` (`connect`, `publish`, `health_check`, `declare`) | Times an outbox broker raised `BrokerConnectionError`: a failed connect, a publish or health check on a lost connection, or a RabbitMQ `declare_queue` while not connected (`declare`). | In process | `BrokerConnectionIssues` |

The cardinality is bounded by the label values above: at most a few series per saga name
for the saga gauges, and a few dozen series in all for the others.

`tests/unit/observability/test_alert_metrics.py` checks that every metric of this table
is registered, and that every metric a shipped rule, a dashboard or a PromQL example of
the docs queries is registered by the library or owned by another exporter (Prometheus,
kube-state-metrics, cAdvisor).

### Stalled sagas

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
  PostgreSQL and SQLite read it from a partial index, `idx_sagas_active` on
  `(saga_name, status, updated_at) WHERE status IN ('executing', 'compensating')`,
  created idempotently with the schema. The memory storage computes it from its dicts.
  Redis cannot answer it with one indexed query (no index by `updated_at`), so the
  monitor refuses a Redis storage with a `TypeError`.
- **What is covered.** Orchestrated sagas whose state is in a saga storage, and
  choreographed transactions that a `ChoreographyTracker` keeps in one (saga name
  `choreography`, `updated_at` moved by every event), so there is no separate
  `sagaz_choreography_*` gauge. Not covered: a tracker that keeps its state in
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

### Storage errors and pools

- **Every backend counts the same way.** The storage interfaces (`SagaStorage`,
  `OutboxStorage`, `SnapshotStorage`, `SagaEventStore`, `SagaLogStore`, and the
  choreography `ParticipantState`) derive from `InstrumentedStorage`
  (`sagaz/core/storage/_error_metrics.py`). When a backend class is defined, it wraps
  each of its public `async` methods, inherited ones included, so a method added later
  is counted too. `operation` is the method name. `backend` comes from the backend's
  module name (`...backends.postgresql.saga` is `postgresql`); a store that only
  delegates to another one (`SagaLogEventStore`, `SagaLogParticipantState`,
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

### Outbox backlog and DLQ

- The outbox worker's health poll (`sagaz/core/outbox/_worker_health.py`) runs beside
  `OutboxWorker.start()`, in polling and CDC mode, every `OUTBOX_METRICS_INTERVAL`
  seconds (`OutboxConfig.metrics_poll_interval_seconds`, 30 by default, 0 off). It reads
  `OutboxStorage.get_backlog()` once, in the system scope: one aggregate query on
  PostgreSQL (`idx_outbox_pending`, and `idx_outbox_dead_letter`, added idempotently)
  and SQLite, the in-memory store, and Redis, whose dead letters are indexed in a sorted
  set (`{tp}:dlq:index`) since Redis has no index by status. A saga log's
  `log.outbox_storage()` is one of these backends. A custom backend that does not
  implement `get_backlog()` returns `None` and the gauges stay unset.
- `sagaz_dlq_depth` is a gauge without labels, set by the same poll: it falls on replay
  and purge and survives restarts. `DLQMessagesPresent` takes its `max`.

### CDC connector

`pg_logical` is set by the worker around the stream it consumes (`connector` is the
slot). Debezium is polled from Kafka Connect when the worker knows where it is
(`SAGAZ_CDC_CONNECT_URL`, connector `SAGAZ_CDC_CONNECTOR`, default `sagaz-outbox`);
without it there is no Debezium series. The Helm chart sets `OUTBOX_METRICS_INTERVAL`
(`outbox.metricsInterval`), and for Debezium `SAGAZ_CDC_CONNECT_URL` and
`SAGAZ_CDC_CONNECTOR` (`outbox.cdc.debezium.connectUrl`, `connector`).

### Broker connection errors

`sagaz_broker_connection_errors_total` is counted in the Kafka, RabbitMQ, Redis and
in-memory outbox brokers, where they raise `BrokerConnectionError` (connect, publish)
and where a health-check probe fails. The choreography buses are not counted.
RabbitMQ's `declare_queue`, which also raises `BrokerConnectionError` when the broker
is not connected, is counted as `operation="declare"`.

### Sagas that wait for a person

`SagaNeedsAttention` fires on the increase of `sagaz_saga_execution_total{status=~
"partially_committed|forward_recovery"}`: it says that one happened, not how many still
wait. `sagaz_saga_needs_attention{saga_name, status}` says how many are in the saga
storage now.

- **The poller** is the same `SagaStallMonitor`: each poll also calls the
  storage's `saga_attention_summary()`, in `system_scope()`, when the storage has it
  (memory, SQLite, PostgreSQL). A storage without it keeps the stalled-saga gauges only.
- **The query** is one `GROUP BY saga_name, status` with `COUNT(*)` over the
  `partially_committed` and `forward_recovery` sagas, leaving out sagaz's reserved
  records. PostgreSQL reads it from a partial index, `idx_sagas_waiting` on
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

### The choreography tracker's listener queue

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

### The choreography tracker's memory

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

### A choreography handler that completes after its compensation

A participant whose handler completes after the participant compensated the transaction
undoes the action at once (see [Saga choreography](../library/choreography.md#a-handler-still-running-when-its-transaction-is-compensated)).
The `sagaz_choreography_compensations_total` counter has three `outcome` values for it.
None has an alert.

- `sagaz_choreography_compensations_total{participant, outcome}` (counter), with
  `outcome="undone_late"`: actions undone after their handler completed late;
  `"failed_late"`: the same, whose compensation still raised after its retries (the
  transaction is reported `failed`); `"kept_late"`: pivot actions that completed after
  the compensation and stay done (the race of pivots, #571). A rising `undone_late` rate
  means handlers outlive their transactions' deadlines; any `failed_late` or `kept_late`
  needs a person, as a `failed` or `partially_committed` transaction does.

## Dashboards

The Grafana dashboards ship once, in `sagaz/deployment/resources/k8s/monitoring/dashboards/`
(`main-dashboard.json`, `outbox-dashboard.json`). Kubernetes loads them from a config map,
and every local preset with Grafana mounts them; `sagaz init` copies them to
`monitoring/grafana/dashboards` (#882).

### Main dashboard

| Panel | Metrics | Query |
|---|---|---|
| Sagas Completed | `sagaz_saga_execution_total` | `sum(sagaz_saga_execution_total{status="completed"})` |
| Sagas Failed | `sagaz_saga_execution_total` | `sum(sagaz_saga_execution_total{status!="completed"})` |
| Saga Success Rate | `sagaz_saga_execution_total` | `sum(sagaz_saga_execution_total{status="completed"}) / sum(sagaz_saga_execution_total)` |
| Compensations Executed | `sagaz_saga_compensations_total` | `sum(sagaz_saga_compensations_total)` |
| Saga Step Duration | `sagaz_saga_step_duration_seconds` | `histogram_quantile(0.50/0.95/0.99, rate(...[5m]))` |
| Outbox Pending Events | `sagaz_outbox_pending_events_total` | `sagaz_outbox_pending_events_total` |
| Outbox Event Throughput | `sagaz_outbox_published_events_total`, `sagaz_outbox_optimistic_send_success_total`, `sagaz_outbox_optimistic_send_failures_total` | `rate(...[5m])` |
| Optimistic Send Success Rate | `sagaz_outbox_optimistic_send_success_total`, `sagaz_outbox_optimistic_send_attempts_total` | `sum(success) / sum(attempts)` |
| Optimistic Send Latency (p95) | `sagaz_outbox_optimistic_send_latency_seconds` | `histogram_quantile(0.95, ...)` |
| Consumer Inbox Processing | `sagaz_inbox_processed_total`, `sagaz_inbox_duplicates_total` | `sum by (consumer_name) (rate(...[5m]))` |
| Consumer Processing Duration | `sagaz_inbox_processing_duration_seconds` | `histogram_quantile(0.50/0.95/0.99, ...)` |
| Events appended per saga (Kubernetes only) | `sagaz_event_store_events_total` | `sum by (saga_name) (rate(...{outcome="appended"}[5m]))` |
| Event store errors (Kubernetes only) | `sagaz_event_store_events_total`, `sagaz_event_store_snapshots_total` | `sum by (saga_name) (rate(...{outcome="error"}[5m]))` |

### Outbox dashboard

| Panel | Metrics | Query |
|---|---|---|
| Outbox Pending Events | `sagaz_outbox_pending_events_total`, `sagaz_outbox_processing_events_total` | Direct gauge values |
| Event Publish Rate | `sagaz_outbox_published_events_total`, `sagaz_outbox_failed_events_total` | `rate(...[5m])` |
| Publish Success Rate | `sagaz_outbox_published_events_total`, `sagaz_outbox_failed_events_total` | Ratio calculation |
| Dead Letter Queue | `sagaz_outbox_dead_letter_events_total` | `sum(sagaz_outbox_dead_letter_events_total)` |
| Worker Health | `up{job="outbox-worker"}` | `sum(...)` |
| Average Publish Latency | `sagaz_outbox_publish_duration_seconds` | `histogram_quantile(0.95, ...)` |
| Publish Latency Distribution | `sagaz_outbox_publish_duration_seconds` | p50/p95/p99 |
| Retry Rate | `sagaz_outbox_retry_attempts_total` | `sum by (worker_id) (rate(...[5m]))` |
| Pending, In Flight and Dead-Lettered Events | `sagaz_outbox_pending_events_total`, `sagaz_outbox_processing_events_total`, `sagaz_dlq_depth` | `max(...)`, `sum(...)`, `max(...)` |
| Optimistic Send Performance | `sagaz_outbox_optimistic_send_attempts_total`, `sagaz_outbox_optimistic_send_failures_total` | `rate(...[5m])` |
| Worker CPU Usage, Worker Memory Usage | `container_cpu_usage_seconds_total`, `container_memory_working_set_bytes` (cAdvisor) | per `outbox-worker` pod |
| Batch Processing Metrics | `sagaz_outbox_batch_processed_total`, `sagaz_outbox_batch_size` | rate and avg |
| CDC lag (commit → processed) | `sagaz_cdc_lag_seconds` | p50/p95/p99 by `source` |
| CDC throughput | `sagaz_cdc_events_total` | `sum(rate(...[1m])) by (source)` |
| CDC errors | `sagaz_cdc_errors_total` | `sum(rate(...[5m])) by (source, kind)` |

Every panel queries metrics and labels sagaz registers (or `up` and the cAdvisor
`container_*` series): `tests/unit/consistency/test_dashboard_queries.py` checks it.
`sagaz_outbox_events_by_state` and `sagaz_outbox_replay_loop_detected_total`, registered
but never recorded, were removed in #943 with the panel that read the first.

The lakehouse preset's `sagaz-flows.json` dashboard reads the analytics exporter's
metrics ([Fluss and Iceberg analytics](../operations/analytics.md#prometheus-and-grafana)).
