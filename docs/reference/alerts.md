# Alert rules

The Prometheus alerts sagaz ships, as they are in the rule files under
[`sagaz/deployment/resources/k8s/monitoring/`](https://github.com/brunolnetto/sagaz/tree/develop/sagaz/deployment/resources/k8s/monitoring).
This table is the specification: a test fails when it and the rule files disagree on an alert,
its expression, its `for` duration or its severity.

What an alert means and what to do when it fires is in its runbook, in
[Alerting](../operations/alerting.md), which also shows how to load the rules. The metrics the
expressions query are in [Metrics](metrics.md). Thresholds are starting points: tune them to
your service levels.


## Core rules

`alertmanager-rules.yml`: the saga, step, compensation, DLQ, outbox, CDC and infrastructure alerts. `docs/operations/alertmanager-rules.yml` is the same rules as a plain Prometheus file.

| Alert | Expression | For | Severity | Runbook |
|---|---|---|---|---|
| `SagaHighFailureRate` | `( sum(rate(sagaz_saga_execution_total{status!="completed"}[5m])) / sum(rate(sagaz_saga_execution_total[5m])) ) > 0.05` | 5m | warning | [saga-failures](../operations/alerting.md#saga-failures) |
| `SagaNeedsAttention` | `sum by (saga_name, status) ( increase(sagaz_saga_execution_total{status=~"partially_committed\|forward_recovery"}[15m]) ) > 0` | 0m | warning | [sagas-that-need-a-person](../operations/alerting.md#sagas-that-need-a-person) |
| `SagaCriticalFailureRate` | `( sum(rate(sagaz_saga_execution_total{status!="completed"}[5m])) / sum(rate(sagaz_saga_execution_total[5m])) ) > 0.20` | 2m | critical | [saga-failures](../operations/alerting.md#saga-failures) |
| `SagaStuckExecution` | `max by (saga_name, status) (sagaz_saga_max_idle_seconds) > 300` | 1m | warning | [stalled-sagas](../operations/alerting.md#stalled-sagas) |
| `SagaNoActivity` | `sum(rate(sagaz_saga_started_total[10m])) == 0` | 15m | warning | [stalled-sagas](../operations/alerting.md#stalled-sagas) |
| `StepConsistentlyFailing` | `( sum by (saga_name, step_name) (rate(sagaz_saga_step_executions_total{status="failed"}[15m])) / sum by (saga_name, step_name) (rate(sagaz_saga_step_executions_total[15m])) ) > 0.50` | 10m | warning | [step-failures-and-latency](../operations/alerting.md#step-failures-and-latency) |
| `StepLatencySLABreach` | `histogram_quantile(0.95, sum by (saga_name, step_name, le) ( rate(sagaz_saga_step_duration_seconds_bucket[5m]) ) ) > 5` | 5m | warning | [step-failures-and-latency](../operations/alerting.md#step-failures-and-latency) |
| `HighCompensationRate` | `( sum(rate(sagaz_saga_compensations_total[5m])) / sum(rate(sagaz_saga_execution_total[5m])) ) > 0.10` | 10m | warning | [saga-failures](../operations/alerting.md#saga-failures) |
| `CompensationFailure` | `increase(sagaz_saga_compensation_failures_total[5m]) > 0` | 0m | critical | [compensation-failures](../operations/alerting.md#compensation-failures) |
| `DLQMessagesPresent` | `max(sagaz_dlq_depth) > 0` | 5m | warning | [dead-letter-queue](../operations/alerting.md#dead-letter-queue) |
| `DLQGrowingRapidly` | `rate(sagaz_outbox_dead_letter_events_total[5m]) > 1` | 5m | critical | [dead-letter-queue](../operations/alerting.md#dead-letter-queue) |
| `DLQStaleMessages` | `max(sagaz_dlq_oldest_message_age_seconds) > 86400` | 0m | warning | [dead-letter-queue](../operations/alerting.md#dead-letter-queue) |
| `OutboxBacklogGrowing` | `sagaz_outbox_pending_events_total > 1000` | 5m | warning | [outbox-backlog-and-lag](../operations/alerting.md#outbox-backlog-and-lag) |
| `OutboxWorkerStalled` | `rate(sagaz_outbox_published_events_total[5m]) == 0 and sagaz_outbox_pending_events_total > 0` | 5m | critical | [outbox-backlog-and-lag](../operations/alerting.md#outbox-backlog-and-lag) |
| `OutboxHighLag` | `max(sagaz_outbox_lag_seconds) > 60` | 2m | warning | [outbox-backlog-and-lag](../operations/alerting.md#outbox-backlog-and-lag) |
| `CDCConnectorDown` | `min by (source, connector) (sagaz_cdc_connector_status) == 0` | 2m | critical | [cdc-connector-down](../operations/alerting.md#cdc-connector-down) |
| `CDCReplicationLag` | `histogram_quantile(0.95, sum by (le, source) (rate(sagaz_cdc_lag_seconds_bucket[5m]))) > 30` | 5m | warning | [cdc-connector-down](../operations/alerting.md#cdc-connector-down) |
| `DatabasePoolExhausted` | `min by (backend, pool) (sagaz_db_pool_available) == 0` | 1m | critical | [database-pool-exhausted](../operations/alerting.md#database-pool-exhausted) |
| `BrokerConnectionIssues` | `sum by (broker) (increase(sagaz_broker_connection_errors_total[5m])) > 0` | 1m | warning | [broker-connection-issues](../operations/alerting.md#broker-connection-issues) |

## PostgreSQL deployment rules

`postgres-alerts.yaml`: the rules the PostgreSQL deployment adds: storage errors, long-stalled sagas, outbox and saga capacity.

| Alert | Expression | For | Severity | Runbook |
|---|---|---|---|---|
| `SagaStuckInRunning` | `max by (saga_name, status) (sagaz_saga_max_idle_seconds) > 3600` | 10m | critical | [stalled-sagas](../operations/alerting.md#stalled-sagas) |
| `CompensationFailures` | `sum(rate(sagaz_saga_compensation_failures_total[10m])) by (saga_name, step_name) > 0` | 5m | critical | [compensation-failures](../operations/alerting.md#compensation-failures) |
| `SagaHighLatency` | `histogram_quantile(0.95, sum(rate(sagaz_saga_execution_duration_seconds_bucket[5m])) by (le, saga_name) ) > 30` | 10m | warning | [step-failures-and-latency](../operations/alerting.md#step-failures-and-latency) |
| `SagaHighRollbackRate` | `(sum(rate(sagaz_saga_execution_total{status="rolled_back"}[10m])) / sum(rate(sagaz_saga_execution_total[10m]))) > 0.10` | 10m | warning | [saga-failures](../operations/alerting.md#saga-failures) |
| `SagaStepHighFailureRate` | `(sum(rate(sagaz_saga_step_executions_total{status="failed"}[5m])) by (saga_name, step_name) / sum(rate(sagaz_saga_step_executions_total[5m])) by (saga_name, step_name)) > 0.05` | 5m | warning | [step-failures-and-latency](../operations/alerting.md#step-failures-and-latency) |
| `SagaHighActiveConcurrency` | `sum(sagaz_saga_active_count) > 1000` | 5m | warning | [saga-concurrency](../operations/alerting.md#saga-concurrency) |
| `SagaStorageErrors` | `sum by (store, backend, operation) (rate(sagaz_storage_errors_total[5m])) > 1` | 5m | warning | [storage-errors](../operations/alerting.md#storage-errors) |
| `OutboxWorkerDown` | `sum(up{job="outbox-worker"}) == 0` | 2m | critical | [outbox-workers](../operations/alerting.md#outbox-workers) |
| `OutboxBacklogCritical` | `sagaz_outbox_pending_events_total > 10000` | 10m | critical | [outbox-backlog-and-lag](../operations/alerting.md#outbox-backlog-and-lag) |
| `OutboxDeadLetterQueue` | `increase(sagaz_outbox_dead_letter_events_total[10m]) > 5` | 1m | critical | [dead-letter-queue](../operations/alerting.md#dead-letter-queue) |
| `OutboxPublishFailureSpike` | `(rate(sagaz_outbox_failed_events_total[5m]) / (rate(sagaz_outbox_published_events_total[5m]) + rate(sagaz_outbox_failed_events_total[5m]))) > 0.10` | 5m | critical | [outbox-publishing](../operations/alerting.md#outbox-publishing) |
| `OutboxBacklogElevated` | `sagaz_outbox_pending_events_total > 5000` | 10m | warning | [outbox-backlog-and-lag](../operations/alerting.md#outbox-backlog-and-lag) |
| `OutboxHighLatency` | `histogram_quantile(0.95, rate(sagaz_outbox_publish_duration_seconds_bucket[5m]) ) > 1.0` | 10m | warning | [outbox-publishing](../operations/alerting.md#outbox-publishing) |
| `OutboxWorkerUnderReplicated` | `(sum(up{job="outbox-worker"}) / sum(kube_deployment_spec_replicas{deployment="outbox-worker"})) < 0.75` | 5m | warning | [outbox-workers](../operations/alerting.md#outbox-workers) |
| `OutboxHighRetryRate` | `sum(rate(sagaz_outbox_retry_attempts_total[5m])) / sum(rate(sagaz_outbox_published_events_total[5m])) > 0.20` | 10m | warning | [outbox-publishing](../operations/alerting.md#outbox-publishing) |
| `OutboxWorkerIdle` | `rate(sagaz_outbox_published_events_total[5m]) == 0 AND sagaz_outbox_pending_events_total > 0` | 15m | warning | [outbox-backlog-and-lag](../operations/alerting.md#outbox-backlog-and-lag) |
| `OptimisticSendHighFailureRate` | `(rate(sagaz_outbox_optimistic_send_failures_total[5m]) / rate(sagaz_outbox_optimistic_send_attempts_total[5m])) > 0.10` | 10m | warning | [outbox-publishing](../operations/alerting.md#outbox-publishing) |
| `OutboxWorkerHighCPU` | `rate(container_cpu_usage_seconds_total{pod=~"outbox-worker.*"}[5m]) > 0.8` | 10m | warning | [outbox-workers](../operations/alerting.md#outbox-workers) |
| `OutboxWorkerHighMemory` | `(container_memory_working_set_bytes{pod=~"outbox-worker.*"} / container_spec_memory_limit_bytes{pod=~"outbox-worker.*"}) > 0.85` | 10m | warning | [outbox-workers](../operations/alerting.md#outbox-workers) |
