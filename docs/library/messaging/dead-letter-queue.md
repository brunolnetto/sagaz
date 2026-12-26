# Dead letter queue

This guide shows how to find, fix and replay the outbox events that could not be
published.

In sagaz the dead letter queue (DLQ) is on the **producer side**, in the outbox. The
outbox worker retries each event it fails to publish. After `max_retries` failed
attempts, the event stays in the outbox storage with the status `dead_letter`. The DLQ is
not a broker topic, and nothing is published for a dead-lettered event.

A consumer whose handler fails is a separate concern: the broker redelivers its message,
and the [consumer inbox](consumer-inbox.md) handles the redelivery.

```mermaid
graph TB
    Outbox["Outbox storage<br/>(pending events)"] --> Worker[Outbox Worker]
    Worker -->|publish| Broker["Broker<br/>(Kafka/RabbitMQ/Redis)"]
    Worker -->|"publish failed, attempts left"| Outbox
    Worker -->|"publish failed max_retries times"| DLQ["Outbox row<br/>status dead_letter"]
    DLQ --> Monitor["sagaz_dlq_* gauges<br/>(Alerts)"]
    DLQ -->|"sagaz dlq replay"| Outbox
```

## Set the retries before the DLQ

`OutboxConfig.max_retries` sets the failed attempts before an event is dead-lettered
(default 10):

```python
from sagaz.core.outbox import OutboxConfig, OutboxWorker

config = OutboxConfig(
    max_retries=5,               # attempts before DEAD_LETTER
    poll_interval_seconds=1.0,
    claim_timeout_seconds=300,   # a claimed event older than this is retried
)
worker = OutboxWorker(storage=outbox_storage, broker=broker, config=config)
```

`OutboxConfig.from_env()` reads the same settings from the environment, such as
`OUTBOX_MAX_RETRIES`. The [configuration reference](../../reference/configuration.md#worker)
lists them.

## Read why an event was dead-lettered

A dead-lettered `OutboxEvent` has two more fields:

| Field | Type | Meaning |
|-------|------|-------------|
| `dead_letter_at` | `datetime \| None` | When the event was dead-lettered, in UTC |
| `dead_letter_reason` | `str \| None` | The last error message, or `"max_retries_exceeded"` |

`to_dict()` and `from_dict()` include both, so they survive every storage backend.

Each failure also records `error_type`, `error_classification` and `error_fingerprint`
on the event. The classification says whether a retry could help. The fingerprint is
the same for messages that differ only in details such as a host or a port:

```python
from sagaz.core.outbox.error_classifier import classify_error, create_error_fingerprint

classify_error(ConnectionError("refused"))     # "TRANSIENT": worth retrying
classify_error(ValueError("bad payload"))      # "PERMANENT": will not succeed on retry
create_error_fingerprint("Connection refused to 10.0.0.5:5432")  # same for any host/port
```

The classification does not change the number of retries.

## Review and replay events in code

The outbox storage reads and re-queues dead-lettered events:

```python
dead = await outbox_storage.get_dead_letter_events(limit=100)
for event in dead:
    print(event.event_id, event.event_type, event.error_classification, event.dead_letter_reason)

# Once the cause is fixed, such as a broker ACL or a consumer bug:
await outbox_storage.requeue_dead_letter_event(dead[0].event_id)
```

Group the events by fingerprint to tell one broken dependency from scattered bad
payloads. One fingerprint on hundreds of events points to one cause. Re-queue a group
once its cause is fixed:

```python
from collections import Counter

dead = await outbox_storage.get_dead_letter_events(limit=1000)
by_cause = Counter((e.error_classification, e.error_fingerprint) for e in dead)
```

## Review, replay and purge events from the shell

The `sagaz dlq` commands open the outbox storage named by the first of these variables
that is set:

1. `SAGAZ_OUTBOX_URL`
2. `OUTBOX_URL`
3. `SAGAZ_STORAGE_URL`
4. `DATABASE_URL`

The URL is `postgresql://`, `sqlite://<path>` or `redis://`. With none set, the commands
open an empty in-memory outbox.

```bash
sagaz dlq list                              # the first 100 events, as a table
sagaz dlq list --limit 500 --format json

sagaz dlq replay --id <event-id>            # re-queue one event
sagaz dlq replay --all                      # re-queue every event in the DLQ

sagaz dlq purge --older 7d                  # delete events older than 7 days
sagaz dlq purge                             # delete every event in the DLQ
```

Purging is permanent, so both purge commands ask for confirmation. Dead-lettered events stay in the outbox storage until you replay
or purge them, so purge the ones you will not replay on a schedule.

## Monitor the DLQ

The outbox worker exposes three metrics: `sagaz_dlq_depth`,
`sagaz_dlq_oldest_message_age_seconds` and `sagaz_outbox_dead_letter_events_total`. The
[metrics reference](../../reference/metrics.md#outbox-worker) describes them.

The two gauges come from the storage, so they fall when you replay or purge events and
survive a restart. Every worker replica reports the same value: aggregate them with
`max`. Useful queries:

```promql
sum(rate(sagaz_outbox_dead_letter_events_total[5m]))           # events dead-lettered
max(sagaz_dlq_depth)                                           # events in the DLQ
max(sagaz_dlq_oldest_message_age_seconds)                      # age of the oldest
sum by (error_type) (sagaz_outbox_dead_letter_events_total)    # by error type
```

[The alert rules](../../operations/alertmanager-rules.yml) include three DLQ alerts:
`DLQMessagesPresent`, `DLQGrowingRapidly` and `DLQStaleMessages`. The
[DLQ runbook](../../operations/alerting.md#dead-letter-queue) says what to do when they
fire.
