# Sagaz Alerting Guide

This guide shows how to load the alert rules sagaz ships into Prometheus and
AlertManager, and what to do when each alert fires. Every alert's expression, duration and
severity are listed in [Alert rules](../reference/alerts.md).

sagaz ships two rule sets:

- `sagaz/deployment/resources/k8s/monitoring/alertmanager-rules.yml`: the general rules,
  for any Prometheus. [`docs/operations/alertmanager-rules.yml`](alertmanager-rules.yml)
  is a copy of its rule groups; a test keeps the two equal.
- `sagaz/deployment/resources/k8s/monitoring/alerts/postgres-alerts.yaml`: a ConfigMap
  for the Kubernetes deployment, with saga and outbox-worker rules (`saga-alerts.yaml`,
  `outbox-alerts.yaml`).

Each alert is defined in one of these files only, so deploying both never fires it twice.
`kubectl apply -k sagaz/deployment/resources/k8s/monitoring` deploys both:
`postgres-alerts.yaml` as the `prometheus-alerts` ConfigMap, and `alertmanager-rules.yml`
wrapped in the `sagaz-alert-rules` ConfigMap, under the key `sagaz-alerts.yml`. Mount
them in Prometheus and list them under `rule_files`.

Every rule queries a metric sagaz emits, or one of Prometheus, kube-state-metrics or
cAdvisor (`tests/unit/observability/test_alert_metrics.py`), and links a runbook below
(`tests/unit/observability/test_alert_rules.py`).

## Quick start

### 1. Copy the rules file

```bash
cp docs/operations/alertmanager-rules.yml /etc/prometheus/rules/sagaz.yml
```

### 2. Reference it from `prometheus.yml`

```yaml
rule_files:
  - "/etc/prometheus/rules/sagaz.yml"
```

### 3. Reload Prometheus

```bash
curl -X POST http://localhost:9090/-/reload
```

Prometheus now evaluates the sagaz alert expressions every minute.

Some alerts read gauges that only a background task sets. Start them, or those alerts
stay silent:

- `SagaStuckExecution` and `SagaStuckInRunning` need a `SagaStallMonitor`. It reads a
  saga storage, which holds only records left by a 2.x deployment, not the saga log. So
  these alerts do not see sagas that record on the saga log: see
  [Stalled sagas](#stalled-sagas).
- `OutboxHighLag`, `DLQStaleMessages`, `DLQMessagesPresent` and, with Debezium,
  `CDCConnectorDown` need the outbox worker's health poll. It is on by default and runs
  every `OUTBOX_METRICS_INTERVAL` seconds (30). With Debezium, the worker also needs
  `SAGAZ_CDC_CONNECT_URL` (Helm: `outbox.cdc.debezium.connectUrl`).
- The outbox worker's metrics reach Prometheus only if its process serves them
  (`start_metrics_server`).

---

## Alerts reference

| Alert | File | Severity | Fires when | Runbook |
|---|---|---|---|---|
| `SagaHighFailureRate` | `alertmanager-rules.yml` | warning | over 5 % of sagas did not complete, for 5 min | [saga-failures](#saga-failures) |
| `SagaCriticalFailureRate` | `alertmanager-rules.yml` | critical | over 20 % of sagas did not complete, for 2 min | [saga-failures](#saga-failures) |
| `SagaHighRollbackRate` | `postgres-alerts.yaml` | warning | over 10 % of sagas rolled back, for 10 min | [saga-failures](#saga-failures) |
| `HighCompensationRate` | `alertmanager-rules.yml` | warning | compensations over 10 % of executions, for 10 min | [saga-failures](#saga-failures) |
| `SagaNeedsAttention` | `alertmanager-rules.yml` | warning | a saga ended `partially_committed` or `forward_recovery` in 15 min | [sagas-that-need-a-person](#sagas-that-need-a-person) |
| `CompensationFailure` | `alertmanager-rules.yml` | critical | a compensation failed in the last 5 min | [compensation-failures](#compensation-failures) |
| `CompensationFailures` | `postgres-alerts.yaml` | critical | compensations of a step keep failing, for 5 min | [compensation-failures](#compensation-failures) |
| `StepConsistentlyFailing` | `alertmanager-rules.yml` | warning | a step fails over 50 % of the time, for 10 min | [step-failures-and-latency](#step-failures-and-latency) |
| `SagaStepHighFailureRate` | `postgres-alerts.yaml` | warning | a step fails over 5 % of the time, for 5 min | [step-failures-and-latency](#step-failures-and-latency) |
| `StepLatencySLABreach` | `alertmanager-rules.yml` | warning | a step's p95 above 5 s, for 5 min | [step-failures-and-latency](#step-failures-and-latency) |
| `SagaHighLatency` | `postgres-alerts.yaml` | warning | a saga's p95 above 30 s, for 10 min | [step-failures-and-latency](#step-failures-and-latency) |
| `SagaStuckExecution` | `alertmanager-rules.yml` | warning | a saga has made no progress for 5 min | [stalled-sagas](#stalled-sagas) |
| `SagaStuckInRunning` | `postgres-alerts.yaml` | critical | a saga has made no progress for 1 h, for 10 min | [stalled-sagas](#stalled-sagas) |
| `SagaNoActivity` | `alertmanager-rules.yml` | warning | no saga started in 10 min, for 15 min | [stalled-sagas](#stalled-sagas) |
| `SagaHighActiveConcurrency` | `postgres-alerts.yaml` | warning | over 1000 sagas running, for 5 min | [saga-concurrency](#saga-concurrency) |
| `SagaStorageErrors` | `postgres-alerts.yaml` | warning | a storage operation fails over once a second, for 5 min | [storage-errors](#storage-errors) |
| `DatabasePoolExhausted` | `alertmanager-rules.yml` | critical | a database pool has no connection left, for 1 min | [database-pool-exhausted](#database-pool-exhausted) |
| `DLQMessagesPresent` | `alertmanager-rules.yml` | warning | the DLQ is not empty, for 5 min | [dead-letter-queue](#dead-letter-queue) |
| `DLQGrowingRapidly` | `alertmanager-rules.yml` | critical | over one event a second goes to the DLQ, for 5 min | [dead-letter-queue](#dead-letter-queue) |
| `DLQStaleMessages` | `alertmanager-rules.yml` | warning | an event has been in the DLQ for over a day | [dead-letter-queue](#dead-letter-queue) |
| `OutboxDeadLetterQueue` | `postgres-alerts.yaml` | critical | over 5 events went to the DLQ in 10 min | [dead-letter-queue](#dead-letter-queue) |
| `OutboxHighLag` | `alertmanager-rules.yml` | warning | the oldest pending event is over 60 s old, for 2 min | [outbox-backlog-and-lag](#outbox-backlog-and-lag) |
| `OutboxBacklogGrowing` | `alertmanager-rules.yml` | warning | over 1000 pending events, for 5 min | [outbox-backlog-and-lag](#outbox-backlog-and-lag) |
| `OutboxBacklogElevated` | `postgres-alerts.yaml` | warning | over 5000 pending events, for 10 min | [outbox-backlog-and-lag](#outbox-backlog-and-lag) |
| `OutboxBacklogCritical` | `postgres-alerts.yaml` | critical | over 10000 pending events, for 10 min | [outbox-backlog-and-lag](#outbox-backlog-and-lag) |
| `OutboxWorkerStalled` | `alertmanager-rules.yml` | critical | events pending and none published, for 5 min | [outbox-backlog-and-lag](#outbox-backlog-and-lag) |
| `OutboxWorkerIdle` | `postgres-alerts.yaml` | warning | events pending and none published, for 15 min | [outbox-backlog-and-lag](#outbox-backlog-and-lag) |
| `OutboxWorkerDown` | `postgres-alerts.yaml` | critical | no outbox worker is up, for 2 min | [outbox-workers](#outbox-workers) |
| `OutboxWorkerUnderReplicated` | `postgres-alerts.yaml` | warning | under 75 % of the desired workers up, for 5 min | [outbox-workers](#outbox-workers) |
| `OutboxWorkerHighCPU` | `postgres-alerts.yaml` | warning | a worker above 80 % of a CPU, for 10 min | [outbox-workers](#outbox-workers) |
| `OutboxWorkerHighMemory` | `postgres-alerts.yaml` | warning | a worker above 85 % of its memory limit, for 10 min | [outbox-workers](#outbox-workers) |
| `OutboxPublishFailureSpike` | `postgres-alerts.yaml` | critical | over 10 % of publishes fail, for 5 min | [outbox-publishing](#outbox-publishing) |
| `OutboxHighLatency` | `postgres-alerts.yaml` | warning | publish p95 above 1 s, for 10 min | [outbox-publishing](#outbox-publishing) |
| `OutboxHighRetryRate` | `postgres-alerts.yaml` | warning | retries over 20 % of publishes, for 10 min | [outbox-publishing](#outbox-publishing) |
| `OptimisticSendHighFailureRate` | `postgres-alerts.yaml` | warning | over 10 % of optimistic sends fail, for 10 min | [outbox-publishing](#outbox-publishing) |
| `CDCConnectorDown` | `alertmanager-rules.yml` | critical | a CDC source is not running, for 2 min | [cdc-connector-down](#cdc-connector-down) |
| `CDCReplicationLag` | `alertmanager-rules.yml` | warning | CDC p95 lag above 30 s, for 5 min | [cdc-connector-down](#cdc-connector-down) |
| `BrokerConnectionIssues` | `alertmanager-rules.yml` | warning | an outbox broker raised connection errors in 5 min | [broker-connection-issues](#broker-connection-issues) |

Every alert carries three annotations that AlertManager templating can use:

| Annotation | Description |
|------------|-------------|
| `summary` | One-line description shown in notification subjects |
| `description` | Full context for on-call engineers |
| `runbook_url` | Link to its runbook, a section of this page |

---

## Tuning thresholds

The thresholds in `alertmanager-rules.yml` are conservative defaults.
Edit the `expr` and `for` fields to match your SLOs:

```yaml
# Example: tighten compensation-rate threshold to 5 %
- alert: HighCompensationRate
  expr: |
    (
      sum(rate(sagaz_saga_compensations_total[5m]))
      /
      sum(rate(sagaz_saga_execution_total[5m]))
    ) > 0.05   # <-- change here
  for: 10m
```

---

## Runbooks

Each alert's `runbook_url` opens one of these sections.

### Saga failures

`SagaHighFailureRate`, `SagaCriticalFailureRate`, `SagaHighRollbackRate` and
`HighCompensationRate` count sagas that did not complete, in the `status` label of
`sagaz_saga_execution_total` (see [Sagas that need a person](#sagas-that-need-a-person)),
and the compensations they ran.

1. Find the sagas and steps that fail: `sum by (saga_name, status)
   (rate(sagaz_saga_execution_total{status!="completed"}[5m]))`, then
   `sagaz_saga_step_executions_total{status="failed"}` by `step_name`.
2. A rise right after a deployment points at the release; a rise in one step points at
   the service it calls. Check that service's health and the saga logs.
3. Rolled-back sagas undid their work: nothing is left inconsistent. Act on the cause,
   not on the sagas.

### Sagas that need a person

A saga that fails after a [pivot](../library/orchestration/pivots-and-forward-recovery.md) is not
rolled back: it ends `partially_committed` (what could be undone was) or
`forward_recovery` (it stopped without undoing anything). A saga whose handler is declared
`before_pivot=True` can stop in `forward_recovery` before any pivot too, waiting for a
corrected input. Nothing recovers these on its own, so `SagaNeedsAttention` fires as soon
as one happens.

`MetricsSagaListener` counts every saga under what happened to it, in the `status`
label of `sagaz_saga_execution_total`:

| `status` | The saga |
|---|---|
| `completed` | Completed |
| `rolled_back` | Failed, and everything it had done was undone |
| `partially_committed` | Failed after a pivot: what could be undone was |
| `forward_recovery` | Stopped for a person without undoing anything: after a pivot, or before one with `before_pivot=True` |
| `failed` | Failed, and a compensation failed too |

The shipped failure-rate alerts and the "Sagas Failed" panel query
`status!="completed"`. A rule on `status="failed"` sees only the sagas whose compensation
failed.

Attach the listener where the whole saga is seen:

```python
class OrderSaga(Saga):                       # an orchestrated saga
    listeners = [MetricsSagaListener()]

tracker = ChoreographyTracker(bus, listeners=[MetricsSagaListener()], ...)   # a choreography
```

For a choreography the `saga_name` label is `choreography`. The alert tells that it
happened and in which saga. When it fires:

1. List the sagas in the alert's `status`, with the step that failed and when they
   stopped:

   ```bash
   sagaz saga list --status partially_committed --saga-log-url postgresql://...
   sagaz saga list --status forward_recovery --saga-log-url postgresql://...
   sagaz choreography list --status partially_committed --saga-log-url postgresql://...
   ```

   Each lists one tenant (`--tenant`, default `default`) or every tenant
   (`--all-tenants`), a page at a time (`--limit`, `--offset`), and `--json` prints it
   for scripts. `sagaz saga show <id>` and `sagaz choreography status <id>` show one.
2. Decide with the owners of the steps whether to finish each saga forward or undo by
   hand, and record what you did:
   - Resume or resolve an orchestrated saga in `forward_recovery` with `sagaz saga resume`
     or `sagaz saga resolve`.
   - Undo one that stopped before any pivot with `sagaz saga compensate`. `sagaz saga list`
     shows `UNDOABLE` `yes` for it. See
     [Pivots and forward recovery](../library/orchestration/pivots-and-forward-recovery.md).
   - Answer a choreographed transaction as shown [below](#a-choreography-that-stopped).
3. A stopped saga stays in `forward_recovery` until it is resumed or resolved. The saga
   log keeps its record: see [Retention](saga-log-maintenance.md#retention).

The alert fires on what happened in the last 15 minutes. To see how many still wait, run
`sagaz saga list` as in step 1. The gauge `sagaz_saga_needs_attention{saga_name, status}`
counts only records in a saga storage, left by a 2.x deployment; it does not see sagas
on the saga log ([Stalled sagas](#stalled-sagas)).

#### A choreography that stopped

A participant failed after a pivot and waits for an answer. Nothing was compensated, and
the transaction's deadline is suspended: there is time to decide.

1. Find the transaction, then its open stops: the participant, the event its handler
   failed, the error and the stop id.

   ```bash
   sagaz choreography list --status forward_recovery --saga-log-url postgresql://...
   sagaz choreography status <id> --saga-log-url postgresql://...
   ```
2. Answer, with `SAGAZ_BUS` and the `SAGAZ_BUS_*` variables of the choreography's bus:

   | What you found | Answer |
   |---|---|
   | The cause is fixed, or other data works around it | `sagaz choreography resume <id> <stop-id> --by you [--data '{"carrier": "backup"}']` |
   | The work was done by hand | `sagaz choreography resume <id> <stop-id> --skip --emit order.shipped --by you` |
   | The rest was done outside, or by a replay | `sagaz choreography resolve <id> --resolution completed --by you` |
   | It stays undone | `sagaz choreography resolve <id> --resolution partially_committed --by you` |

   With `--skip`, emit what the handler would have emitted, or the participants after it
   wait for it. A resolution answers every open stop of the transaction.
3. Check the outcome: `resumed` says that the handler runs again, not that it succeeded.
   `sagaz choreography status <id>` says `completed`, `executing`, or `forward_recovery`
   again, with a new stop id.

If the command says:

- **`already_answered`**: someone else answered first. Look at the status.
- **`compensated`**: the transaction was compensated, for example by a deadline that
  expired before its owner heard of the stop. It can no longer be resumed.
- **no participant answered**: the participant is down, the bus, tenant or ids are not the
  right ones, or it was slow. The request stays on the bus, so look at the status before
  asking again. A second request for the same stop does no harm: one answer wins.

### Compensation failures

`CompensationFailure` and `CompensationFailures` fire when a compensation raised: the
saga could not undo a step, and it ends `failed`. The system may be inconsistent.

1. Find the saga and step from the alert's `saga_name` and `step_name` labels and the
   logs.
2. Undo the step by hand, or fix the cause and resume the compensation
   (`resume_compensation()`), which retries the steps not yet compensated.
3. Make the compensation idempotent and retryable if it is not.

### Step failures and latency

`StepConsistentlyFailing` and `SagaStepHighFailureRate` fire on the failure rate of one
step (`sagaz_saga_step_executions_total{status="failed"}`); `StepLatencySLABreach` on a
step's p95 duration and `SagaHighLatency` on a saga's
(`sagaz_saga_step_duration_seconds`, `sagaz_saga_execution_duration_seconds`).

1. The `saga_name` and `step_name` labels name the step. Check the service it calls:
   its errors, latency and saturation.
2. A slow step keeps sagas running longer, which raises `SagaHighActiveConcurrency`
   and the outbox backlog: look there too.
3. Set a timeout on the step if it has none, so a hanging call fails and compensates.

### Stalled sagas

A saga left `executing` or `compensating` by a crashed process stays in that status,
and no process's `sagaz_saga_active_count` counts it any more. `SagaStallMonitor` reads
a saga storage every 30 seconds and sets two gauges per saga name and status:

| Metric | Value |
|---|---|
| `sagaz_saga_max_idle_seconds` | Seconds since the least recently updated saga progressed (its `updated_at`) |
| `sagaz_saga_stalled` | Sagas with no progress for longer than `stall_after` (default 300 s) |

`SagaStuckExecution` (`alertmanager-rules.yml`, over 5 minutes) and `SagaStuckInRunning`
(`k8s/monitoring/alerts/postgres-alerts.yaml`, over an hour) fire on the first one.

!!! warning "The monitor does not read the saga log"
    The monitor polls only a saga storage (`SagaConfig.storage`, `saga_idle_summary`).
    A saga storage holds only records left by a 2.x deployment: sagas record their state
    on the [saga log](../library/state/unified-saga-log.md). So the monitor, and the
    `SagaStuckExecution`, `SagaStuckInRunning` and `sagaz_saga_needs_attention` signals
    built on it, do not see sagas on the saga log. List those with `sagaz saga list
    --status executing` or `--status compensating`.

Nothing sets the gauges until you start a monitor, in a process that owns the saga
storage and serves the metrics:

```python
from sagaz.observability.monitoring import SagaStallMonitor, start_metrics_server

start_metrics_server(port=8000)
async with SagaStallMonitor(storage, stall_after=300):   # or monitor.start() / await monitor.stop()
    await serve_forever()
```

The same poll sets `sagaz_saga_needs_attention{saga_name, status}`, the sagas
`partially_committed` or in `forward_recovery` ([Sagas that need a
person](#sagas-that-need-a-person)). Each poll is one indexed query per gauge family in
the system scope, so it covers every tenant. Several replicas running a monitor report
the same values: the rules aggregate with `max`. The memory, SQLite and PostgreSQL saga
storages support it; Redis does not. A choreography tracker keeps its statuses on the
saga log, which the monitor does not read. See
[Stalled sagas](../reference/metrics.md#stalled-sagas) for what is covered.

`SagaNoActivity` uses `sagaz_saga_started_total{saga_name}`, which `MetricsSagaListener`
(with a `PrometheusMetrics` backend) increments once per saga run, when it starts.
Resuming a compensation (`resume_compensation()`) is not a new start.

When `SagaStuckExecution` or `SagaStuckInRunning` fires:

1. The labels name the saga and its status. `sagaz_saga_stalled` says how many sagas
   are stuck. List them with
   `sagaz saga list --status executing --saga-log-url postgresql://...`, or
   `--status compensating`.
2. Check whether the process that ran them is alive. A crashed process leaves them in
   their status: resume them, or run their compensation (`resume_compensation()`).
3. If the process is alive, a step hangs: see its logs, and give the step a timeout.

When `SagaNoActivity` fires, no saga started for 15 minutes in any process: check that
the application that starts sagas runs and receives traffic.

### Saga concurrency

`SagaHighActiveConcurrency` fires when over 1000 sagas run at once
(`sagaz_saga_active_count`). Usually a slow step or downstream service keeps them
running: see [Step failures and latency](#step-failures-and-latency). Otherwise, the
load grew: scale the processes that run sagas.

### Storage errors

`SagaStorageErrors` fires when storage calls of one store, backend and operation fail
more than once a second, after the backend's own retries
(`sagaz_storage_errors_total`). A failed saga storage call fails the saga step that made
it.

1. The `kind` label says what failed:
   - `connection`, `timeout`: the database is down, unreachable or slow.
   - `capacity`: too many connections. See [Database pool exhausted](#database-pool-exhausted).
   - `transaction`, `concurrency`: conflicts, from retries or contention.
   - `serialization`: the store cannot encode or decode the data, usually a bug.
   - `other`.
2. Check the database's health, connections and disk, and the logs of the process.
3. `sum by (store, backend, operation, kind) (rate(sagaz_storage_errors_total[5m]))`
   shows where.

### Database pool exhausted

`DatabasePoolExhausted` fires when an asyncpg pool sagaz created has no connection left
(`sagaz_db_pool_available == 0` for a minute): the next acquire waits, and sagas and the
outbox slow down or time out.

1. The `pool` label names the component (`saga`, `outbox`, `snapshot`, `saga_log`,
   `shared`). `1 - sagaz_db_pool_available / sagaz_db_pool_max` plots its
   saturation.
2. Look for slow queries or long transactions holding connections (`pg_stat_activity`).
3. If the load is legitimate, raise the pool's maximum size, within the database's
   `max_connections`.

### Dead letter queue

- `DLQMessagesPresent` fires when the dead letter queue is not empty
  (`max(sagaz_dlq_depth) > 0`).
- `DLQGrowingRapidly` and `OutboxDeadLetterQueue` fire when events keep going there
  (`sagaz_outbox_dead_letter_events_total`).
- `DLQStaleMessages` fires when the oldest event has been there for over a day
  (`max(sagaz_dlq_oldest_message_age_seconds) > 86400`).

The outbox worker reads `sagaz_dlq_depth` and the age from storage every
`OUTBOX_METRICS_INTERVAL` seconds (30 by default). So they fall when events are
replayed or purged, and they survive a restart. Every replica reports the same value:
the rules take the `max`.

When one fires:

1. Run `sagaz dlq list` to inspect events in the DLQ.
2. Fix the root cause, for example broker connectivity or a schema mismatch.
3. Run `sagaz dlq replay --all` to re-queue the events.
4. Optionally run `sagaz dlq purge --older 7d` to remove stale entries.

See [Dead Letter Queue pattern](../library/messaging/dead-letter-queue.md) for
details.

### Outbox backlog and lag

Two measures of the same backlog:

- `OutboxHighLag` fires on its age: the oldest pending event is over 60 seconds old
  (`max(sagaz_outbox_lag_seconds) > 60`). The worker reads it from storage every
  `OUTBOX_METRICS_INTERVAL` seconds, so it grows while nothing is published, unlike
  `sagaz_cdc_lag_seconds`.
- `OutboxBacklogGrowing`, `OutboxBacklogElevated` and `OutboxBacklogCritical` fire on
  its size, `sagaz_outbox_pending_events_total` (over 1000, 5000 and 10000).
  `OutboxWorkerStalled` and `OutboxWorkerIdle` fire when events are pending and none is
  published.

When one fires:

1. Check that outbox workers run (`kubectl -n sagaz get pods -l app=outbox-worker`) and
   read their logs. If none runs, see [Outbox workers](#outbox-workers).
2. Check the broker: `BrokerConnectionIssues` and `OutboxPublishFailureSpike` say
   whether publishes fail ([Broker connection issues](#broker-connection-issues)).
3. If publishes succeed but cannot keep up, scale the workers (polling mode) or raise
   `OUTBOX_BATCH_SIZE`. In CDC mode, see [CDC connector down](#cdc-connector-down).

### Outbox workers

`OutboxWorkerDown` fires when no outbox worker is up, `OutboxWorkerUnderReplicated` when
fewer than 75 % of the desired replicas are, and `OutboxWorkerHighCPU` and
`OutboxWorkerHighMemory` when a worker is near its limits. Without workers, events
wait in the outbox: none is lost, but none reaches consumers.

1. `kubectl -n sagaz get pods -l app=outbox-worker`, then `kubectl describe` and the logs
   of the pods that do not run: crash loops, image pulls, scheduling, OOM kills.
2. Check the database and broker the workers need to start.
3. For CPU or memory, raise the limits or add replicas (polling mode).

### Outbox publishing

- `OutboxPublishFailureSpike` fires when over 10 % of publishes fail.
- `OutboxHighRetryRate` fires when retries exceed 20 % of publishes.
- `OutboxHighLatency` fires when the publish p95 is over a second.
- `OptimisticSendHighFailureRate` fires when over 10 % of optimistic sends fail. Those
  events fall back to the worker.

1. Check the broker's health and the network between the workers and the broker; see
   [Broker connection issues](#broker-connection-issues).
2. `sagaz_outbox_failed_events_total` by `event_type` shows whether one event type
   fails (a topic or schema problem) or all of them (the broker).
3. Events that exhaust `OUTBOX_MAX_RETRIES` go to the
   [dead letter queue](#dead-letter-queue).

### CDC connector down

`CDCConnectorDown` fires when a CDC source has not been running for 2 minutes
(`sagaz_cdc_connector_status == 0`); `CDCReplicationLag` when CDC's p95 lag is over 30
seconds. Events are still written to the outbox; the sweep
(`SAGAZ_CDC_SWEEP_INTERVAL`) publishes those CDC missed, more slowly.

- **Debezium** (`source="debezium"`): the worker polls Kafka Connect at
  `SAGAZ_CDC_CONNECT_URL`. Check the connector:
  `curl $SAGAZ_CDC_CONNECT_URL/connectors/<connector>/status`. A `FAILED` task has its
  trace there; fix the cause and restart it
  (`POST /connectors/<connector>/restart?includeTasks=true`). Kafka Connect being
  unreachable also reports 0.
- **pg_logical** (`source="pg_logical"`, `connector` is the slot): the worker lost the
  replication stream and reconnects. Check its logs, the slot in `pg_replication_slots`
  (is it `active`?) and the replication role's permissions. Watch the slot's retained
  WAL while it is down.

A worker that is down takes the gauge with it: [Outbox workers](#outbox-workers) covers
that case.

### Broker connection issues

`BrokerConnectionIssues` fires when an outbox broker raised connection errors in the
last 5 minutes (`sagaz_broker_connection_errors_total`). The `operation` label says
where: `connect`, `publish` (on a lost connection), `health_check`, or `declare`
(RabbitMQ `declare_queue` while not connected).

1. Check the broker (`broker` label: `kafka`, `rabbitmq`, `redis`, `memory`): is it up,
   reachable from the workers, and are the credentials and TLS settings valid?
2. Events that could not be published stay in the outbox and are retried; after
   `OUTBOX_MAX_RETRIES` attempts they go to the [dead letter queue](#dead-letter-queue).
3. When the broker is back, the counter stops growing and the alert resolves.

---

## AlertManager routing example

```yaml
# alertmanager.yml
route:
  group_by: [alertname, team]
  group_wait: 30s
  group_interval: 5m
  repeat_interval: 4h
  receiver: default

  routes:
    - match:
        team: platform
        severity: critical
      receiver: pagerduty-platform
    - match:
        team: platform
        severity: warning
      receiver: slack-platform

receivers:
  - name: default
    slack_configs:
      - api_url: "<YOUR_SLACK_WEBHOOK>"
        channel: "#alerts"

  - name: pagerduty-platform
    pagerduty_configs:
      - service_key: "<YOUR_PD_KEY>"

  - name: slack-platform
    slack_configs:
      - api_url: "<YOUR_SLACK_WEBHOOK>"
        channel: "#platform-alerts"

# Inhibition rules belong in AlertManager's configuration: Prometheus refuses them
# in a rules file.
inhibit_rules:
  # Step alerts are noise while sagas fail across the board.
  - source_matchers: [alertname="SagaCriticalFailureRate"]
    target_matchers: ['alertname=~"Step.*"']
  # A stalled outbox worker is the root cause of the DLQ alerts.
  - source_matchers: [alertname="OutboxWorkerStalled"]
    target_matchers: ['alertname=~"DLQ.*"']
  # A failed compensation is more severe than a high compensation rate.
  - source_matchers: [alertname="CompensationFailure"]
    target_matchers: [alertname="HighCompensationRate"]
```

---

## Former names

Up to 2.6.0, `docs/monitoring/alertmanager-rules.yml` had rules of its own, and two
different rules were named `OutboxHighLag`. If you copied the old file, or route on these
names, use the new ones:

| Former name | Now |
|---|---|
| `SagazCompensationRateHigh` | `HighCompensationRate` |
| `SagazSagaFailureRateHigh` | `SagaHighFailureRate`, `SagaCriticalFailureRate` |
| `SagazSagaNeedsAttention` | `SagaNeedsAttention` |
| `SagazExecutionLatencyHigh` | `StepLatencySLABreach`; `SagaHighLatency` in `postgres-alerts.yaml` |
| `SagazDLQDepthHigh` | `DLQMessagesPresent` |
| `SagazOutboxLagHigh` (a pending count) | `OutboxBacklogGrowing` |
| `OutboxHighLag` in `postgres-alerts.yaml` (a pending count) | `OutboxBacklogCritical`; `OutboxHighLag` is the age of the oldest pending event, in seconds |
| `OutboxElevatedLag` (a pending count) | `OutboxBacklogElevated` |

Before 2.6.0 every saga that did not complete had the `status` `failed`. A rule of your
own on `status="failed"` now sees only the sagas whose compensation failed. Change it to
`status!="completed"`, or keep it as a stricter signal.

---

## Related documentation

- [Dead Letter Queue pattern](../library/messaging/dead-letter-queue.md)
- [Outbox flow](../architecture/diagrams/outbox-flow.md)
- [Optimistic sending](../library/messaging/optimistic-sending.md)
- [Observability reference](observability.md)
- [Metrics reference](../reference/metrics.md#signals-contract): the metrics behind the
  stalled-saga, storage, pool, DLQ, outbox, CDC and broker alerts
- [AlertManager rules file](alertmanager-rules.yml)
