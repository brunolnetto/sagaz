# Schema registry

This guide shows how to publish events in **Avro** or **JSON Schema** through a schema
registry, instead of plain JSON. Do this when consumers in other languages need typed
contracts, validated on publish and checked as they evolve.

Any Confluent-compatible registry works: Confluent, Redpanda, or Apicurio in
compatibility mode. [ADR-014](../../architecture/adr/adr-014-schema-registry.md)
explains the design.

```bash
pip install 'sagaz[schema-registry]'
```

## Write the payload schemas

You write the schema of each event type's **payload**: the outbox event's `payload`, or a
choreography event's `data`. Sagaz wraps it in the envelope it publishes.

- **Outbox envelope:** `event_id`, `saga_id`, `aggregate_type`, `aggregate_id`,
  `event_type`, `tenant_id`, `payload` and `timestamp`.
- **Choreography envelope:** `event_type`, `data`, `event_id`, `saga_id`, `created_at`,
  `tenant_id`, `causation_id` and `source`, plus these optional, nullable fields:
    - `trace_context`: the W3C trace context of the publishing span;
    - `lineage`: the `[event_id, participant]` hops the event descends from;
    - `deadline`: the transaction's event-time deadline;
    - `choreography`: the publisher's protocol stamp, `<name>@<version>`;
    - `signature`: set by an engine with `signing=`, see
      [Sign events](../choreography/security.md#sign-events).

  The [event envelope reference](../../reference/choreography-options.md#the-event-envelope)
  describes each field. The engine's own events have schemas already: see
  [Control events](#control-events).

```python
ORDER_CREATED = {
    "type": "record",
    "name": "OrderCreated",
    "fields": [
        {"name": "order_id", "type": "string"},
        {"name": "amount", "type": "int"},
    ],
}
```

## Encode outbox messages

Every broker (Kafka, RabbitMQ, Redis) takes a serializer:

```python
from sagaz.core.outbox.brokers.factory import create_broker
from sagaz.integrations.schema_registry import SchemaRegistrySerializer

serializer = SchemaRegistrySerializer(
    "http://registry:8081",                      # or a client config dict
    payload_schemas={"order.created": ORDER_CREATED},
    format="avro",                               # or "json" for JSON Schema
)
broker = create_broker("kafka", bootstrap_servers="kafka:9092", serializer=serializer)
```

### Encode a selected lifecycle event {#a-selected-lifecycle-event}

An orchestrated saga's lifecycle events reach the outbox only when a
[`Publication`](../state/unified-saga-log.md#publishing-events-through-the-outbox)
selects them, under the public type it gives. `payload_schemas` is keyed by that type.

Without a `payload=` function, the payload is the identity payload: `saga_id`,
`saga_name`, `tenant_id`, `lifecycle_event`, `lifecycle_event_id` and `occurred_at`,
plus `error_type` for an event that has one. All are strings. For example, for a saga
stopped for forward recovery ([saga lifecycle](../../reference/saga-lifecycle.md)):

```python
from sagaz.core.outbox import Publication

publish = Publication({"SagaStoppedForRecovery": "order.needs_attention"})

NEEDS_ATTENTION = {
    "type": "record",
    "name": "OrderNeedsAttention",
    "fields": [
        {"name": name, "type": "string"}
        for name in (
            "saga_id", "saga_name", "tenant_id", "lifecycle_event",
            "lifecycle_event_id", "occurred_at", "error_type",
        )
    ],
}
serializer = SchemaRegistrySerializer(
    "http://registry:8081", payload_schemas={"order.needs_attention": NEEDS_ATTENTION}
)
```

## Encode choreography events on a bus

Every choreography bus takes a `serializer` in its config. It encodes the whole event,
`event.to_dict()`: data, ids, tenant and trace context. The bus decodes what it consumes
with the same serializer:

```python
from sagaz.choreography.buses.kafka import KafkaEventBus, KafkaEventBusConfig

serializer = SchemaRegistrySerializer(
    "http://registry:8081", {"order.created": ORDER_CREATED}, envelope="choreography"
)
bus = KafkaEventBus(KafkaEventBusConfig(serializer=serializer))
# or RabbitMQEventBus(RabbitMQEventBusConfig(serializer=serializer))
# or RedisStreamsEventBus(RedisStreamsBusConfig(serializer=serializer))
```

| Bus | Topic (for the subject) | Where the encoded event goes |
|---|---|---|
| Kafka | `topic` | The message value |
| RabbitMQ | `exchange_name` | The message body, with content type `application/octet-stream` |
| Redis Streams | `stream_name` | An `envelope` field, next to plain `event_type` and `saga_id` fields for inspection |

Without a serializer, each bus keeps its own format: JSON, or one Redis field per
attribute. A RabbitMQ or Redis Streams bus with a serializer still reads messages in
that format, so a bus can switch while messages are in flight. A Redis entry with an
`envelope` needs a serializer to be read: without one, it is logged and skipped.

## Know how the serializer behaves

- **Wire format:** Confluent's: a magic byte, the schema id, then the record.
  `deserialize()` also reads plain JSON, so a topic can carry both during a migration.
- **Subjects:** `<topic>-sagaz.<envelope>.<record name>`, for example
  `order.created-sagaz.outbox.order_created`. So one topic can carry several event
  types, and the choreography bus uses a single topic.
- **Registration:** schemas are registered on first use (`auto_register=True`). The
  registry enforces the subject's compatibility mode.
- **Event types without a schema:** publishing fails (`on_missing="error"`), so the
  outbox retries and finally dead-letters the message. The
  [control events](#control-events) on a choreography bus are the exception. With
  `on_missing="json"`, event types without a schema are published as plain JSON.
- **Mismatches:** a payload that does not match its schema fails on publish.

## Control events

The choreography engine publishes events of its own on the bus. sagaz fixes their
payload, so it ships their schemas. A serializer with `envelope="choreography"` knows
them, and you do not list them in `payload_schemas`. `on_missing="error"` then stays
strict for your business event types only.

| Event type | Published when | `data` fields |
|---|---|---|
| `choreography.compensate` | a handler fails, a deadline expires, or an event arrives late | `participant`; optional `reason`, `failed_event_type`, `failed_event_id`, `deadline`, `deadline_axis`, `allowed_lateness_until`, `late_event_id`, `late_event_type`, `event_time`, `recorded_at` |
| `choreography.compensated` | a participant has run its compensations | `participant`; optional lists `undone`, `failed`, `kept`; optional boolean `late` (true on the second report of an action that completed after its participant compensated) |
| `choreography.pivoted` | a pivot handler completed | `participant`; optional `pivot_event_type`, `pivot_event_id` |
| `choreography.participant` | an engine with `service=` starts | optional `engine`, `service`, list `names` |
| `choreography.stopped` | a participant stops for a person ([forward recovery](../choreography/pivots.md#recover-forward-after-a-pivot)) | `participant`; optional `stop_id`, `failed_event_type`, `failed_event_id`, `error_type`, `error_message`, `reason`, integer `attempts`, list of records `pivots` |
| `choreography.resume` | a person asks to resume a stop ([answering a stop](../choreography/pivots.md#answer-a-stop)) | optional `participant`, `stop_id`, `resumed_by`, `note`, object `data_update`, boolean `skip`, list of objects `emit` |
| `choreography.resolve` | a person asks to end a stopped transaction | `resolution`; optional `resolved_by`, `note`, `replayed_as` |
| `choreography.resumed` | the stopped participant resumes | `participant`; optional `stop_id`, `request_id`, `failed_event_type`, `resumed_by`, `note`, object `data_update`, boolean `skipped`, number `suspended_seconds` |
| `choreography.resolved` | the stopped participant carries out a resolution | `participant`; optional `stop_id`, `request_id`, `resolution`, `resolved_by`, `note`, `replayed_as` |
| `choreography.recovery_refused` | the participant refuses a request (the stop was answered, or the transaction compensated) | `participant`; optional `stop_id`, `request_id`, `reason` |

The fields are strings or lists of strings unless the table names another type.
Timestamps are ISO 8601 strings. One table,
`sagaz.integrations._control_schemas.CONTROL_FIELDS`, generates both the Avro and the
JSON Schema form. `control_payload_schema(event_type, format)` returns either one.

- **Names:** as for any event type. `choreography.compensate` is the record
  `choreography_compensate` in the namespace `sagaz.choreography`. Its subject is
  `<topic>-sagaz.choreography.choreography_compensate`. With the Kafka bus's default
  topic, that is `sagaz.choreography-sagaz.choreography.choreography_compensate`.
- **Registration:** on first use, as any other schema. With `auto_register=False`,
  register them ahead with the CLI, which needs no payload file for a control event:
  `sagaz schema register choreography.compensate --envelope choreography`.
- **Required fields:** only `participant`. `choreography.resolve` requires `resolution`,
  and `choreography.participant` and `choreography.resume` require nothing.
- **Compatibility:** BACKWARD, the same rule as the envelope. Every field that is not
  required is optional, with a default of null or an empty list. So a later sagaz adds
  fields as optional, and the registry accepts the new version.
- **Absent fields:** Avro decodes an absent optional field as null. The serializer
  leaves those out of a control event's `data`, so it reads back as it was sent.
- **Your own schema:** a control event type in `payload_schemas` takes precedence over
  sagaz's. The engine's payload then has to match it.
- **Outbox:** the outbox envelope has no control schemas, because the engine publishes
  control events on a choreography bus.

Tests cover the control events in both formats:

- the round trip of every control event the engine produces: a failure after a pivot,
  expired deadlines, a late event, a handler that completes after its participant
  compensated, and an announcement;
- every field the engine sends is in its type's schema, and every schema field is
  produced;
- every control event type of `sagaz.choreography.protocol.CONTROL_EVENTS` has a schema;
- an integration test publishes them through a Kafka bus on Redpanda with its registry.

## Use the command line

```bash
export SAGAZ_SCHEMA_REGISTRY_URL=http://registry:8081
sagaz schema envelope order.created --payload-schema order_created.avsc   # the full schema
sagaz schema check    order.created --payload-schema order_created.avsc   # compatible?
sagaz schema register order.created --payload-schema order_created.avsc
```

The options are `--format avro|json`, `--envelope outbox|choreography` and `--topic`.
`check` exits with status 1 when the schema is not compatible with the registered
versions, so it can gate CI.
