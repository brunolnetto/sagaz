# Observability signals: implementation history (#637)

How epic #637 added the metrics that the shipped alert rules queried but sagaz never
emitted. This is the record of the work; the normative description of each metric
(name, type, labels, semantics) is in the published
[metrics reference](https://github.com/brunolnetto/sagaz/blob/develop/docs/reference/metrics.md#signals-contract),
and the alerts, thresholds and runbooks are in the
[alerting guide](https://github.com/brunolnetto/sagaz/blob/develop/docs/operations/alerting.md).

#617 found alert rules that query metrics sagaz never emitted, so they could never fire.
Epic #637 adds the missing signals. The contract (#733) said, for each signal, whether
sagaz implements it or drops the rule, and the metric's name, type, meaning, labels and
alert; it is now the signals contract table of the metrics reference.

**Status: done.** Every signal is emitted (#734, #735, #736), and every alert that
needs one can fire (#737). #674 added one more, the count of sagas that wait for a
person (`sagaz_saga_needs_attention`).

`tests/unit/observability/test_alert_metrics.py` keeps the shipped rules honest. Every
metric a rule, a dashboard or a PromQL example of the docs queries must be registered by
the library or owned by another exporter (Prometheus, kube-state-metrics, cAdvisor).
While the epic ran, a list, `NOT_EMITTED_YET`, let a rule query a metric that was still to
come, if the contract named the issue adding it. The list emptied as the metrics landed,
and #737 removed it: a new alert now lands with its metric. The same test checks that
every metric of the contract table is registered, and `test_alert_rules.py` checks
that each alert of the [Alerts](#alerts) table below is shipped with its expression.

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
not exist. They came back in the pull request that added their metric (#734 and #735), with
the expressions below.

## Alerts

The alerts of the contract when #637 closed, with the issue that delivered each. The current
specification of every shipped alert is `docs/reference/alerts.md`, which `test_alert_rules.py`
checks against the rule files; this table is not kept up to date.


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
  `SagaStorageErrors`. **Done.** See the metrics reference's "Storage errors and pools"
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
  - `docs/monitoring/alertmanager-rules.yml` (now `docs/operations/alertmanager-rules.yml`) is a copy of the rule groups of
    `k8s/monitoring/alertmanager-rules.yml`, and a test fails while they differ. Its own
    `Sagaz*` rules duplicated shipped ones; the [alerting guide](https://github.com/brunolnetto/sagaz/blob/develop/docs/operations/alerting.md#former-names)
    maps the old names. The Kubernetes file loses its `inhibit_rules`, which Prometheus
    refuses in a rules file; they are in the guide's AlertManager example.
  - Every alert links a runbook section of [alerting.md](https://github.com/brunolnetto/sagaz/blob/develop/docs/operations/alerting.md#runbooks) that
    names it, and a test checks that the anchor exists.
  - The Helm chart sets `OUTBOX_METRICS_INTERVAL` (`outbox.metricsInterval`), and for
    Debezium `SAGAZ_CDC_CONNECT_URL` and `SAGAZ_CDC_CONNECTOR`
    (`outbox.cdc.debezium.connectUrl`, `connector`), so a chart-deployed worker can emit
    `sagaz_cdc_connector_status`.
