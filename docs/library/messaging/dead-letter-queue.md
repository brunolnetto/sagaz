# Dead Letter Queue (DLQ) Pattern

## Overview

The Dead Letter Queue pattern handles messages that cannot be processed
successfully after multiple retry attempts.  Instead of losing these
messages, they are set aside for later analysis and reprocessing.

In sagaz the DLQ is on the **producer side**, in the outbox: an event the outbox
worker fails to publish `max_retries` times stays in the outbox storage with the status
`dead_letter`. It is not a broker topic, and nothing is published for it. A consumer
whose handler fails is a separate concern: with the [consumer inbox](consumer-inbox.md),
its message is redelivered by the broker.

## OutboxEvent DLQ fields

After an event is moved to the DLQ, two additional fields are populated
on the `OutboxEvent` dataclass:

| Field | Type | Description |
|-------|------|-------------|
| `dead_letter_at` | `datetime \| None` | UTC timestamp of when the event was dead-lettered |
| `dead_letter_reason` | `str \| None` | The last error message or `"max_retries_exceeded"` |

These fields are included in `to_dict()` / `from_dict()` so they round-trip
correctly through all storage backends.

## Prometheus metric

| Metric | Type | Description |
|--------|------|-------------|
| `sagaz_dlq_depth` | Gauge | Current number of events sitting in the DLQ |
| `sagaz_dlq_oldest_message_age_seconds` | Gauge | Seconds since the oldest DLQ event entered the queue (`dead_letter_at`, else `created_at`); 0 when empty |
| `sagaz_outbox_dead_letter_events_total` | Counter | Events moved to the DLQ (`worker_id`, `event_type`, `error_type`) |

The two gauges are read from storage (`OutboxStorage.get_backlog()`) by the outbox
worker every `OUTBOX_METRICS_INTERVAL` seconds (30 by default), so they fall when
events are replayed or purged and survive a restart (#736). Every worker replica
reports the same value: aggregate with `max`.

## Architecture

```mermaid
graph TB
    Outbox["Outbox storage<br/>(pending events)"] --> Worker[Outbox Worker]
    Worker -->|publish| Broker["Broker<br/>(Kafka/RabbitMQ/Redis)"]
    Worker -->|"publish failed, attempts left"| Outbox
    Worker -->|"publish failed max_retries times"| DLQ["Outbox row<br/>status dead_letter"]
    DLQ --> Monitor["sagaz_dlq_* gauges<br/>(Alerts)"]
    DLQ -->|"sagaz dlq replay"| Outbox
```

## Configuration

### Retries before the DLQ

The outbox worker retries each event that fails to publish, and moves it to the dead
letter state after `OutboxConfig.max_retries` failed attempts (default 10):

```python
from sagaz.core.outbox import OutboxConfig, OutboxWorker

config = OutboxConfig(
    max_retries=5,               # attempts before DEAD_LETTER
    poll_interval_seconds=1.0,
    claim_timeout_seconds=300,   # a claimed event older than this is retried
)
worker = OutboxWorker(storage=outbox_storage, broker=broker, config=config)
```

The worker reads the same settings from the environment (`OUTBOX_MAX_RETRIES`, …)
with `OutboxConfig.from_env()`.

### What a dead-lettered event records

Each failure classifies the error and fingerprints its message, so the DLQ can be
grouped by cause:

```python
from sagaz.core.outbox.error_classifier import classify_error, create_error_fingerprint

classify_error(ConnectionError("refused"))     # "TRANSIENT": worth retrying
classify_error(ValueError("bad payload"))      # "PERMANENT": will not succeed on retry
create_error_fingerprint("Connection refused to 10.0.0.5:5432")  # same for any host/port
```

The classification is recorded on the event (`error_classification`,
`error_fingerprint`, `error_type`) alongside the DLQ fields above; it does not change
the number of retries.

## Handling DLQ Events

### Manual review

The outbox storage reads, re-queues and purges dead-lettered events:

```python
dead = await outbox_storage.get_dead_letter_events(limit=100)
for event in dead:
    print(event.event_id, event.event_type, event.error_classification, event.dead_letter_reason)

# Fixed the cause (a broker ACL, a consumer bug)? Put the event back in the queue:
await outbox_storage.requeue_dead_letter_event(dead[0].event_id)
```

The [recovery commands](#recovery-commands) below do the same from the shell.

### Grouping by cause

Group dead-lettered events by `error_fingerprint` to tell one broken dependency
(hundreds of events, one fingerprint) from scattered bad payloads, and re-queue a
group once its cause is fixed:

```python
from collections import Counter

dead = await outbox_storage.get_dead_letter_events(limit=1000)
by_cause = Counter((e.error_classification, e.error_fingerprint) for e in dead)
```

## Monitoring

### Prometheus Metrics

```promql
# Exposed by the outbox worker
sagaz_outbox_dead_letter_events_total{event_type="order.created", error_type="ConnectionError"}
sagaz_dlq_depth
sagaz_dlq_oldest_message_age_seconds
```

### Grafana Dashboard

```json
{
  "title": "DLQ Monitoring",
  "panels": [
    {
      "title": "DLQ Message Rate",
      "query": "sum(rate(sagaz_outbox_dead_letter_events_total[5m]))"
    },
    {
      "title": "DLQ Queue Depth",
      "query": "max(sagaz_dlq_depth)"
    },
    {
      "title": "Oldest DLQ Message Age",
      "query": "max(sagaz_dlq_oldest_message_age_seconds)"
    },
    {
      "title": "DLQ by Error Type",
      "query": "sum by (error_type) (sagaz_outbox_dead_letter_events_total)"
    }
  ]
}
```

## AlertManager Integration

See [AlertManager Rules](../../operations/alertmanager-rules.yml) for the DLQ alerts
(`DLQMessagesPresent`, `DLQGrowingRapidly`, `DLQStaleMessages`) and the
[DLQ runbook](../../operations/alerting.md#dead-letter-queue) for what to do when they fire.

## Best Practices

### 1. Classify Errors

```python
# Retryable (transient)
RETRYABLE = [
    "ConnectionError",
    "TimeoutError", 
    "TransientDatabaseError",
    "RateLimitExceeded",
]

# Non-retryable (permanent)
NON_RETRYABLE = [
    "ValidationError",
    "InvalidSchemaError",
    "AuthenticationError",
    "BusinessRuleViolation",
]
```

### 2. Set Appropriate Retention

Dead-lettered events stay in the outbox storage until they are replayed or purged.
Purge the ones you will not replay on a schedule:

```bash
sagaz dlq purge --older 7d
```

### 3. Monitor DLQ Depth

- Alert when DLQ has > 0 messages
- Alert when DLQ grows faster than processing
- Alert when messages older than 24 hours exist

### 4. Implement Backpressure

```python
# Pause main queue if DLQ is too deep
if dlq_depth > 1000:
    await pause_main_consumer()
    await notify_oncall("DLQ overflow - pausing consumers")
```

### 5. Document Recovery Procedures

For each error type, document:
1. Root cause identification
2. Fix procedure
3. Replay command
4. Verification steps

## Recovery Commands

The `sagaz dlq` command group provides full DLQ management once a
project's storage backend is configured.

### List DLQ events

```bash
# Show the first 100 DLQ events (table format)
sagaz dlq list

# Increase the limit or switch to JSON
sagaz dlq list --limit 500 --format json
```

### Replay (re-queue) events

```bash
# Re-queue a single event by ID
sagaz dlq replay --id <event-id>

# Re-queue every event currently in the DLQ
sagaz dlq replay --all
```

### Purge DLQ (permanent removal — use with caution)

```bash
# Remove events older than 7 days (interactive confirmation required)
sagaz dlq purge --older 7d

# Remove all DLQ events
sagaz dlq purge
```

## Related Documentation

- [AlertManager Rules](../../operations/alertmanager-rules.yml)
- [The transactional outbox](../quickstart.md#with-transactional-outbox)
- [Consumer inbox](consumer-inbox.md)
