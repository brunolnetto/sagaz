# Choreography options

The options, defaults, limits and validation rules of the choreography engine, its
participants, the tracker and the buses. How to use them is in
[Saga choreography](../library/choreography/index.md). The shared protocol is in
[The protocol of a choreography](choreography-protocol.md), and the clocks in
[Time axes](time-axes.md).

## The event envelope

| Field | Set by | Meaning |
|---|---|---|
| `saga_id` / `correlation_id` | `begin()`, inherited by `emit()` | The business transaction |
| `tenant_id` | `begin()` (default: the current tenant scope), inherited | The tenant (ADR-020). Handlers run in that tenant's scope |
| `causation_id` | `emit()` | The `event_id` of the event being handled |
| `source` | `begin()` / `emit()` | The participant that published the event |
| `trace_context` | `begin()` / `emit()` / the engine's reports | The W3C trace context of the span that published the event. Empty without OpenTelemetry |
| `lineage` | `emit()` | The actions the event descends from: one `(event_id, participant)` per hop, the event handled and the participant that handled it. The last hop is `(causation_id, source)`. It tells which actions led to a [pivot](../library/choreography/pivots.md), and grows by one hop per step |
| `deadline` | `begin()` with an event-time `deadline_policy`, inherited | The transaction's event-time deadline: its owner, the deadline in event time and `allowed_lateness_until`. Every participant judges lateness with it ([Sharing the deadline](time-axes.md#sharing-the-deadline)). Absent otherwise |
| `choreography` | An engine with `choreography=` | The stamp `"<name>@<version>"` ([The stamp on events](choreography-protocol.md#the-stamp-on-events)) |
| `signature` | An engine with `signing=` | The Ed25519 signature ([Signed events](#signed-events)) |

`emit()` works only inside a handler, because it continues that handler's transaction.
`begin()` starts a transaction. Events published directly on the bus keep whatever
fields you set.

## Engine options

`ChoreographyEngine(bus, ...)`:

| Option | Default | Meaning |
|---|---|---|
| `choreography` | `None` | The shared `Choreography`. Without it the engine checks nothing, and no event completes a transaction |
| `saga_log` | `None` | A saga log store, or its URL (`postgresql://`, `sqlite://`, `redis://`). The engine closes a log it opened from a URL |
| `state` | in memory | A `ParticipantState` object, or `memory://` |
| `relay_interval` | `0.1` s | How often the relay publishes the log's outbox |
| `default_max_retries` | `3` | Retries of a handler or compensation that sets none |
| `default_timeout` | `60.0` s | Time limit of each attempt |
| `retry_backoff_base` | `0.01` s | First wait between a handler's attempts; the waits grow exponentially |
| `compensation_backoff_base` | `0.5` s | First wait between a compensation's attempts |
| `retry_max_delay` | `30` s | Longest wait between attempts |
| `delivery_lease` | computed | How long a delivery stays reserved: `(max_retries + 1) * timeout_seconds`, the backoffs and a minute. One hour for a handler without a timeout. With the default retries and timeout, about 5 minutes |
| `deadline_poll_interval` | `1.0` s | How often the engine checks deadlines |
| `deadline_lease` | `60.0` s | How long a replica claims an expired deadline before another may publish |
| `deadline_policy` | `None` | The `DeadlinePolicy` of participants that declare none ([precedence](time-axes.md#configuring-it)) |
| `late_completion_hold` | `300` s | How long a participant holds its actions after a late completion. `None` waits for the compensation |
| `shared_deadlines` | `True` | `False` ignores the deadline on events: only the owner judges lateness |
| `act_after_completion` | `False` | `True` runs handlers for business events that arrive after a completion event |
| `listeners` | none | Step and compensation listeners ([Tracing and listeners](../operations/choreography.md#tracing-and-listeners)) |
| `listener_timeout` | `5` s | Longest async listener call |
| `tenant_registry` | `SagaConfig.tenant_registry` | Checks each event's tenant ([Tenants](#tenants)) |
| `service` | `None` | The service the engine runs in, for the identity check and the map |
| `registry` | `None` | A manifest registry: the engine publishes its participants to the map |
| `instance` | host, pid and a random suffix | The instance name in the map |
| `signing` | `None` | A `Signing`: keys to sign with, and keys to trust |

## Handler options

`@on_event(event_type, ...)` and `on(event_type, handler, ...)`:

| Option | Meaning |
|---|---|
| `max_retries`, `timeout_seconds` | Override the engine's defaults for this handler |
| `retry` | A `RetryPolicy` ([below](#retry-policy)) |
| `emits` | The event types the handler may emit: a list or set, never a single string. Used by the diagram, the map and the protocol checks |
| `pivot` | `True` marks a point of no return |
| `compensation` (`on()` only) | The compensation function |
| `compensation_when` (`on()` only) | `"started"` compensates a handler that raised, too |
| `recover` (`on()` only) | The forward-recovery function, `(event, error, participant)` |
| `saga`, `context` (`on()` only) | Run an orchestrated saga as the handler; `context` maps the event to the saga's context (default: `event.data`) |

`@compensate(event_type, ...)` takes `max_retries`, `timeout_seconds`,
`retry_backoff_base`, `retry_max_delay` and `when="started"`.
`@forward_recovery(event_type, ...)` takes `max_retries` and `timeout_seconds`.
`@on_all(types, within=...)` and `on_all(types, handler, compensation)` take
`max_retries`, `timeout_seconds`, `retry` and `emits`; `within` is the join's window.

Participant attributes:

| Attribute | Default | Meaning |
|---|---|---|
| `name` | the class name | The participant's identity: its state and the lineage use it |
| `formerly` | none | Names the participant had before a rename: a list, never a single string |
| `deadline_policy` | `None` | The participant's `DeadlinePolicy` |
| `max_tracked_transactions` | `10_000` | Ended transactions the participant remembers in memory |

## Retry policy

A handler's `RetryPolicy` decides each retry:

- A `PermanentError`, an error of one of the policy's `permanent` types, or an error
  with `retryable = False` fails the handler at once. The transaction compensates.
- An error with a numeric `retry_after`, in seconds, sets the next wait, never above the
  cap.
- After `fast_retries` retries, each wait is `slow_interval` seconds.
- The policy's `max_retries`, `base` and `max_delay` take precedence over the handler's
  and the engine's settings.
- A delivery stays reserved long enough for every wait at the cap.
- A handler without a policy still honours permanent errors and `retry_after`.

Each retry is counted in
`sagaz_choreography_handler_retries_total{participant, event_type}`.

## Forward-recovery answers

The recovery handler of a [forward recovery](../library/choreography/pivots.md#recover-forward-after-a-pivot)
returns one of these:

| Answer | What happens |
|---|---|
| `RETRY` | The handler runs again with a full retry budget, at most `max_retries` times |
| `(RETRY_WITH_ALTERNATE, data)` | The same, on a copy of the event whose `data` has *data* merged over it. The event id stays the same, and nothing is republished. The action recorded, and later compensated, is the copy's |
| `SKIP` | The delivery ends. No action is recorded and no pivot announced. Only what the recovery handler emitted with `participant.emit(...)` follows. If it emitted nothing, the transaction stays `executing` |
| `MANUAL_INTERVENTION` | The participant stops: it records the stop in its state, publishes the stop notice and compensates nothing |

The participant also stops on any of these, as in orchestration:

- `COMPENSATE_PIVOT`;
- a bare `RETRY_WITH_ALTERNATE`, a malformed tuple or any other value;
- a recovery handler that raises or times out;
- `RETRY` past `max_retries`.

## Participant state

| What | In memory | On the saga log |
|---|---|---|
| Handled deliveries, for deduplication | The last 100,000 | Every delivery, until [`prune()`](#what-prune-deletes) |
| Ended transactions | The last `max_tracked_transactions` | Every transaction; `prune()` keeps them |
| Actions, joins, stops, deadlines | Lost on restart | Durable, shared by replicas |

A participant forgets a transaction's actions once it receives a completion event. The
in-memory limits are `InMemoryParticipantState(max_transactions=10_000,
max_deliveries=100_000)`.

## Redis Streams redelivery

A Redis stream keeps an entry that a consumer read and never acknowledged in the
consumer group's pending entries list. `RedisStreamsEventBus` takes such entries back.
It needs Redis 6.2 or later.

- **Claiming.** Every `claim_interval_ms`, and when it starts, the bus takes the group's
  entries idle for `claim_min_idle_ms` or more (`XPENDING ... IDLE`, then `XCLAIM`). It
  handles them again. That covers a process restarted under the same `consumer_name`,
  and a consumer that never comes back, such as a scaled-down replica.
- **Live handlers.** While it handles a batch, the bus resets the idle time of the
  entries it has not acknowledged yet, every `claim_interval_ms`. So another consumer
  never takes an entry from a slow but live handler, nor the rest of its batch.
- **Poison entries.** An entry delivered `max_deliveries` times without an
  acknowledgement is not delivered again. The bus copies it to `dead_letter_stream` when
  set, with `dead_letter_stream`, `dead_letter_id` and `dead_letter_deliveries` fields.
  It logs an error and acknowledges the entry.

| `RedisStreamsBusConfig` | Default | Environment variable |
|---|---|---|
| `claim_min_idle_ms` | `600000` (10 minutes) | `SAGAZ_BUS_REDIS_CLAIM_MIN_IDLE_MS` |
| `claim_interval_ms` | `30000`, below `claim_min_idle_ms` | `SAGAZ_BUS_REDIS_CLAIM_INTERVAL_MS` |
| `max_deliveries` | `5` | `SAGAZ_BUS_REDIS_MAX_DELIVERIES` |
| `dead_letter_stream` | `None`: logged only | `SAGAZ_BUS_REDIS_DEAD_LETTER_STREAM` |

Keep `claim_min_idle_ms` above the engine's [delivery lease](#engine-options):

- A redelivery that reaches the participant while the crashed delivery is still reserved
  is dropped as a duplicate. The bus then acknowledges it, so it is not delivered again.
- Without a durable participant state, the reservation dies with the process. A shorter
  `claim_min_idle_ms` then only brings the redelivery sooner.
- A redelivery of a delivery that finished is dropped: the process died between the
  handler and the acknowledgement. The handler runs once per participant.

## What `prune()` deletes

`SagaLogParticipantState.prune(older_than, participant=None)` deletes the deliveries that
finished before the cutoff, in the current tenant scope:

- It never deletes a reserved delivery, whose handler still runs.
- Without a participant, it covers every reader of the log in the tenant: participants,
  `begin()`'s correlation ids and a `ConsumerInbox` on the same log. A `begin()` retried
  past the cutoff starts the transaction again.
- It keeps the claim that ends a participant's part of a transaction once. So a later
  `choreography.compensate` never undoes the same actions twice.
- It deletes nothing else. Transactions, activities and events are the log's history,
  which `sagaz saga show` and the analytics read. Activities are actions, markers and
  stops.

## Transaction statuses

`ChoreographyTracker` gives each transaction one of these statuses:

| Status | Meaning |
|---|---|
| `executing` | Events seen, no failure, no completion event yet |
| `stalled` | Executing, but no event for `stall_after`. Reported only when the tracker has `stall_after` |
| `completed` | A completion event was seen |
| `compensating` | A participant failed, and not every participant that emitted events has reported compensation |
| `rolled_back` | Every participant that emitted events, other than the failed one, reported compensation |
| `partially_committed` | The same, after a pivot completed: what led to the pivot stays done |
| `forward_recovery` | A participant stopped after a pivot and waits for a person, even if another branch completed the transaction |
| `failed` | A compensation itself raised |

`stalled` is computed when it is read and never stored.
[Saga lifecycle](saga-lifecycle.md) defines how each status is recorded on the saga log.

## Tracker memory

`ChoreographyTracker(..., retention_grace=300, max_transactions=10_000)`:

- **Folding.** On the saga log, the tracker keeps, per transaction, the status folded so
  far and the last log entry it folded. It reads only from that entry on. If that entry
  is gone, or the transaction was recreated under the same id, it folds the transaction
  again from its first entry. A restart or a second tracker makes it slower once, never
  wrong. It keeps the 10,000 transactions it observed last this way.
- **Events kept in memory.** A status keeps the latest 100 events, and `event_count`,
  how many events it folded. It also keeps the events that decide when the transaction
  started and ended: uncaused events, compensation orders and reports, pivot notices and
  completion events. The facts behind the status are kept whole, so the status never
  depends on the cap. Once events were dropped, none is marked `cause_pending`.
- **Ended transactions.** An ended transaction leaves memory `retention_grace` seconds
  after the tracker saw it end, on its clock. While the tracker holds more than
  `max_transactions` transactions, the one that ended first leaves early.
- **Transactions that have not ended.** Without a store, they never leave memory, nor
  does one with an event being observed. On the log, the least recently observed fold
  also leaves past the bound, whatever its status, since the log still has it.

| The tracker | What leaves memory | A later event of a transaction that left |
|---|---|---|
| On the saga log (the participants', or its own with `records_events=True`) | The transaction's fold of the log | Folded again from the log, after it is recorded on the tracker's own log: the same status, the same announcements |
| In memory | The whole status: `status()` returns `None` | Not folded. Logged as a warning; the transaction keeps the status it ended with and is never announced again |

Without a store, the tracker remembers how each of the last 100,000 dropped transactions
ended. So a late event of one never starts a new transaction there: no second
`on_saga_start`, `on_saga_complete` or `on_saga_failed`. A correlation id is therefore
not reused for a new transaction there. On the log, `on_saga_start` is announced once per
transaction for the last 10,000 transactions announced, evicted or not.

`sagaz_choreography_tracker_transactions` is the number of transactions held, summed over
the trackers of the process ([metrics](metrics.md#the-choreography-trackers-memory)).

## Tenants

| Tenant | `begin()` | A delivered event |
|---|---|---|
| Not registered | Raises `TenantNotFoundError` | Not handled: the participant publishes `choreography.compensate` with the reason |
| Suspended | Raises `TenantSuspendedError` | Not handled, compensated the same way |
| Over `max_concurrent_sagas` | Raises `QuotaExceededError` | Waits for a slot |

Compensation events are never refused nor queued.

## The map

A manifest describes one participant on one instance:

- the choreography, the participant, its service and instance;
- the event types it handles and what each emits;
- its entry points, compensations, pivots and joins;
- the sagaz version and the definition version (`definition_version`,
  `definition_digest`);
- its public key, when the engine has `signing=`.

Where manifests live:

- `StorageManifestRegistry` keeps them as reserved records of a `SagaStorage` (memory,
  SQLite, PostgreSQL, Redis), under `__sagaz_choreography__:<name>`. They sit in the
  default tenant's partition, as the tenant registry's records do. Every process with
  the storage reads them.
- `InMemoryManifestRegistry` keeps them in one process.

`registry.manifests(name)` lists the live manifests, and `registry.prune(name)` deletes
the expired ones. `ttl` must be longer than `heartbeat`. A tracker with `registry=`
publishes each edge it saw as `participant: handled -> emitted`; an entry point has no
handled type.

### Drift kinds

`sagaz.choreography.map.DRIFT_KINDS`:

| Kind | Reported when |
|---|---|
| `unregistered_role` | A declared role that no instance registered |
| `undeclared_participant` | A registered participant that plays no role |
| `handler_differs`, `emission_differs` | Handlers or emissions differ from the role |
| `digest_mismatch` | One definition version with two digests: a defect |
| `version_differs`, `version_overlap` | Instances on another version than the declared one, or on several at once: a rollout |
| `undeclared_edge`, `unregistered_edge` | Observed edges that nobody declared, or from an unregistered participant |

## Signed events

- **What is signed.** Every field of the envelope but `trace_context` and `recorded_at`,
  the lineage and `source` included. The bytes are canonical JSON behind a domain prefix
  (`sagaz.choreography.signing.canonical_bytes`).
- **Where the signature travels.** In the envelope's `signature` field, on every bus.
  The schema registry's envelope has the field too, optional and null by default. An
  unsigned event's envelope is unchanged.
- **Who signs.** The engine, with the key of the event's `source`, right before the
  event reaches the bus or the outbox relay. It signs what a participant emits or
  begins. It also signs the control events it publishes for the participant: a
  compensation request or report, a pivot, a deadline's compensation.
- **When it verifies.** Before a delivery is claimed.

| Option | Values |
|---|---|
| `verify` | `"report"` (default): log, count and handle an event that fails. `"enforce"`: refuse it, neither handled nor claimed |
| `scope` | `"control"` (default): `choreography.compensate`, `.pivoted`, `.compensated` and `.participant`. `"all"`: every event |

Failures are counted in `sagaz_choreography_events_unverified_total` with a `reason`
([metrics](metrics.md)).

Signatures do not cover a participant that lies about its own lineage, nor
confidentiality: events are signed, not encrypted. An event whose business payload does
not round-trip through its schema fails verification, for example when a schema turns an
integer into a float.

## Invalid input

A mistake raises where it is written, with a message naming the parameter and the value.

**Participants** raise `SagaDefinitionError` for:

- an empty `name=`, or a single string as `formerly=`;
- in `on()`, `@on_event` and `@compensate`:
  - an empty event type;
  - a handler or compensation that is not callable;
  - a single string as `emits=`: write `emits=["stock.reserved"]`;
  - a negative or boolean `max_retries`;
  - a `timeout_seconds` that is not positive.

**Events** raise when they are made:

- an empty `event_type`: `ValueError`;
- `data` that is not a dict: `TypeError`;
- a `tenant_id` that is not a valid tenant id: `InvalidTenantIdError`, the rule every
  tenant id follows.

`begin()` refuses a `deadline` that is not a positive number of seconds or a
`timedelta`, before it claims the correlation id.

**Options** raise `ValueError` for:

- a `deadline_poll_interval`, `deadline_lease`, `relay_interval`, `default_timeout`,
  `delivery_lease` or `listener_timeout` that is not positive;
- a negative `default_max_retries`, `retry_backoff_base`, tracker `stall_after`,
  `listener_drain_timeout` or `retention_grace`;
- a tracker `listener_queue_size` or `max_transactions` that is not an integer above 0;
- a `listener_dispatch` other than `"inline"` and `"queued"`;
- an `InMemoryParticipantState` limit below 1;
- a `RedisStreamsBusConfig` with a negative `block_timeout_ms`, a `max_stream_length`,
  `read_count`, `claim_min_idle_ms`, `claim_interval_ms` or `max_deliveries` below 1, or
  a `claim_interval_ms` that is not below `claim_min_idle_ms`.

Zero is valid where it is not refused:

- `stall_after=0` reports anything still executing as stalled;
- a backoff of 0 retries at once;
- `retention_grace=0` drops an ended transaction at once;
- `block_timeout_ms=0` blocks until a message arrives.

## Compatibility

Participants of older releases, and custom states written for them, still meet a 3.x
engine:

- **Events without a lineage.** A producer older than 2.6.0, or an event built by hand
  without `caused_by`, carries no lineage. The actions before such an event are not
  recognised as ancestors of a pivot, so they are undone. A participant that receives
  an event with a cause and no lineage leading to it logs a warning, once per producer.
  It counts the event in `sagaz_choreography_events_without_lineage_total`. Watch that
  metric while you upgrade services one by one; it should stay at zero afterwards.
- **Events without a deadline.** A publisher older than 2.6.1, or one that relays through
  such a participant, drops the envelope's `deadline`. The owner then judges those events
  from its state ([Configuring it](time-axes.md#configuring-it)).
- **Events without a stamp.** An event from a producer without a blueprint, or an older
  one, has no `choreography` stamp and is handled as before.
- **Custom `ParticipantState`.**
  - One whose `record_action` returns `None` does not undo a handler that completes
    after its compensation.
  - One that does not implement `ended()` knows compensations only. Its participants
    keep acting on events after a completion.
  - One that does not implement `deadline()` and `claim_deadline()` cannot keep
    event-time deadlines: `begin()` refuses one.
  - One that does not implement `actions()` cannot keep joins: `register()` refuses a
    participant with a join.
- **Deadlines stored before event time existed** have no `event_due_at`, and read as
  processing time.
- **Deliveries on Redis.** `prune()` finds only the deliveries that a 3.x participant
  finished.
