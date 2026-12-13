# Sagaz Alerting Guide

This guide explains how to load the Sagaz AlertManager rules template and
integrate it with your Prometheus / AlertManager / Grafana stack.

## Quick start

### 1. Copy the rules file

```bash
cp docs/monitoring/alertmanager-rules.yml /etc/prometheus/rules/sagaz.yml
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

Prometheus will now evaluate the Sagaz alert expressions every minute.

---

## Alerts reference

All alert names follow the `Sagaz<Condition>` convention.

| Alert | Severity | Threshold | Window |
|-------|----------|-----------|--------|
| `SagazCompensationRateHigh` | warning | > 5 % of executions | 5 min |
| `SagazSagaFailureRateHigh` | critical | > 1 % failure rate | 15 min |
| `SagazSagaNeedsAttention` | warning | any saga ended `partially_committed` or `forward_recovery` in 15 min | at once |
| `SagazExecutionLatencyHigh` | warning | p99 > 5 s | 5 min |
| `SagazDLQDepthHigh` | warning | DLQ depth > 100 (`max(sagaz_dlq_depth)`) | 2 min |
| `SagazOutboxLagHigh` | warning | pending events > 500 | 10 min |

Every alert carries three annotations that AlertManager templating can use:

| Annotation | Description |
|------------|-------------|
| `summary` | One-line description shown in notification subjects |
| `description` | Full context for on-call engineers |
| `runbook_url` | Link to the operational runbook |

---

## Tuning thresholds

The thresholds in `alertmanager-rules.yml` are conservative defaults.
Edit the `expr` and `for` fields to match your SLOs:

```yaml
# Example: tighten compensation-rate threshold to 2 %
- alert: SagazCompensationRateHigh
  expr: |
    (
      rate(sagaz_saga_compensations_total[5m])
      /
      rate(sagaz_saga_execution_total[5m])
    ) > 0.02   # <-- change here
  for: 5m
```

---

## Sagas that need a person

A saga that fails after a [pivot](../guides/pivots-and-forward-recovery.md) is not
rolled back: it ends `partially_committed` (what could be undone was) or
`forward_recovery` (it stopped without undoing anything). Nothing recovers it on its
own, so `SagazSagaNeedsAttention` fires as soon as one happens.

`MetricsSagaListener` counts every saga under what happened to it, in the `status`
label of `sagaz_saga_execution_total`:

| `status` | The saga |
|---|---|
| `completed` | Completed |
| `rolled_back` | Failed, and everything it had done was undone |
| `partially_committed` | Failed after a pivot: what could be undone was |
| `forward_recovery` | Stopped after a pivot without undoing anything |
| `failed` | Failed, and a compensation failed too |

Before 2.6.0 every saga that did not complete was `failed`. The shipped failure-rate
alerts and the "Sagas Failed" panel now query `status!="completed"`, which is what
they meant. If you have rules of your own on `status="failed"`, they now see only the
sagas whose compensation failed: change them the same way, or keep them as a stricter
signal.

Attach the listener where the whole saga is seen:

```python
class OrderSaga(Saga):                       # an orchestrated saga
    listeners = [MetricsSagaListener()]

tracker = ChoreographyTracker(bus, listeners=[MetricsSagaListener()], ...)   # a choreography
```

For a choreography the `saga_name` label is `choreography`. The alert tells that it
happened and in which saga; finding the transactions is still a query on your storage
([#662](https://github.com/brunolnetto/sagaz/issues/662)).

---

## DLQ alerts

The `SagazDLQDepthHigh` alert fires when the `sagaz_dlq_depth` gauge exceeds 100.
The outbox worker reads the gauge from storage every `OUTBOX_METRICS_INTERVAL`
seconds (30 by default), so it falls when events are replayed or purged and
survives a restart (#736); before, it was only incremented in process. Every
replica reports the same value: the rule takes the `max`.

`DLQStaleMessages` (Kubernetes rules) fires when the oldest event has been in the
queue for more than a day: `max(sagaz_dlq_oldest_message_age_seconds) > 86400`.

When this alert fires:

1. Run `sagaz dlq list` to inspect events in the DLQ.
2. Fix the root cause (e.g. broker connectivity, schema mismatch).
3. Run `sagaz dlq replay --all` to re-queue the events.
4. Optionally run `sagaz dlq purge --older 7d` to remove stale entries.

See [Dead Letter Queue pattern](../patterns/dead-letter-queue.md) for
full details.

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
```

---

## Related documentation

- [Dead Letter Queue pattern](../patterns/dead-letter-queue.md)
- [Outbox pattern](../patterns/optimistic-sending.md)
- [Observability reference](OBSERVABILITY_REFERENCE.md)
- [Observability signals contract](observability-signals.md): the metrics the remaining
  alerts need, and the issue that adds each
- [AlertManager rules file](alertmanager-rules.yml)
