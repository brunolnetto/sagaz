# ADR-045: Forward recovery in a choreography

## Status

**Proposed** | Date: 2026-12-14 | Target: v2.7.0 (Choreography Protocol)

Design of #665. Extends [ADR-023](adr-023-pivot-irreversible-steps.md) (pivots and
forward recovery) and [ADR-029](adr-029-saga-choreography.md) (choreography) with the
orchestrated model that #715 fixed in
[Forward recovery: resume and resolve](../../reference/saga-lifecycle.md#forward-recovery-resume-and-resolve).
#677 (a saga as a node) depends on it: a participant whose nested saga stops in
`forward_recovery` reports its transaction as `forward_recovery` through the stop notice
defined here.

Nothing here is implemented. The planned transitions are kept apart from the tested ones
in the lifecycle contract
([Choreographed forward recovery](../../reference/saga-lifecycle.md#choreographed-forward-recovery-planned))
until the implementation moves them.

## Context

An orchestrated saga whose step fails after a completed pivot asks the step's
`@forward_recovery` handler (#570, `sagaz/core/decorators/_forward.py`). The handler
answers `RETRY`, `RETRY_WITH_ALTERNATE`, `SKIP`, `MANUAL_INTERVENTION` or
`COMPENSATE_PIVOT`. A saga that stops waits in `forward_recovery` for a person, who
resumes it (`SagaResumed`) or resolves it (`SagaResolved`); one operator wins, by the
unified log's version-checked status change or a claim on the classic storage (#715).

A choreography has pivots (#571, `sagaz/choreography/_pivot.py`): a handler marked
`pivot=True` announces `choreography.pivoted` when it completes, every participant
records the notice, and a later `choreography.compensate` keeps the actions in the
notice's lineage. A compensated transaction with a pivot ends `partially_committed`.
But a handler that fails after a pivot can only ask for compensation
(`Dispatcher._publish_failure`). There is no "retry differently", "skip" or "wait for a
person", and no `forward_recovery` status for a choreographed transaction: the tracker's
`TransactionStatus._derive` never returns it, and the reports' choreographed
`forward_recovery` column is always 0.

What makes a choreography different from an orchestrated saga:

- **No engine sees the whole transaction.** A participant sees its own handler, its own
  state and the events it receives. The tracker only observes the bus; it is not
  consulted before anything runs, and there may be none, or one per partition.
- **No central row to compare and set.** The unified log has a transaction row whose
  status the tracker writes with a version check, but the classic tracker record
  (`save_saga_state`) is overwritten without one, and without a store there is only
  memory.
- **The state that a recovery needs lives with the participant**: its recorded actions,
  its tombstones, its deliveries, the pivot notices it recorded.

## Decision

### 1. Declaring a recovery handler

A participant declares a recovery handler per handled event type, next to the handler and
its compensation, as an orchestrated saga declares one per step:

```python
from sagaz import RecoveryAction
from sagaz.choreography import ChoreographedSaga, Event, compensate, forward_recovery, on_event


class Shipping(ChoreographedSaga):
    @on_event("payment.captured", emits=["order.shipped"])
    async def ship(self, event: Event) -> None:
        carrier = event.data.get("carrier", "primary")
        ...

    @forward_recovery("payment.captured", max_retries=3, timeout_seconds=30.0)
    async def ship_failed(self, event: Event, error: Exception):
        if isinstance(error, CarrierDown):
            return RecoveryAction.RETRY_WITH_ALTERNATE, {"carrier": "backup"}
        return RecoveryAction.MANUAL_INTERVENTION
```

Imperatively: `ChoreographedSaga(name="shipping").on("payment.captured", ship,
recover=ship_failed)`, with `recover(event, error, participant)`, as the handler is
`handler(event, participant)`.

- **`sagaz.choreography.forward_recovery(event_type, *, max_retries=3,
  timeout_seconds=30.0)`** has the defaults of the orchestrated decorator. It is a
  separate decorator, as `@compensate` is, so a handler declaration stays as it is.
- **It is asked once the handler's own retries ran out** (`max_retries` of `@on_event`),
  with the event and the last error. `RETRY` runs the handler again with a full
  retry budget, at most the recovery handler's `max_retries` times, as in
  `_recover_forward`.
- **The answer** is a `RecoveryAction`, or, for `RETRY_WITH_ALTERNATE` only, the pair
  `(RecoveryAction.RETRY_WITH_ALTERNATE, data)` (section 2).
- **Checked at definition:** a recovery handler for an event type the participant does
  not handle, or two for one event type, is a `SagaDefinitionError`, as two handlers are.
- **A participant with a recovery handler and an in-memory state** gets the warning that
  a pivot gets today (`fragile()`): its stops do not survive a restart.

**Only after a pivot.** The recovery handler is asked only when the failed event descends
from a completed pivot: when the participant has recorded a `choreography.pivoted` notice
of the transaction whose last lineage hop, `(pivot_event_id, pivot participant)`, is in the
failed event's `lineage`. Otherwise the failure asks for compensation, as today; that is
the orchestrated rule (`_after_completed_pivot`) read on the lineage. The pivot notice is
published before the pivot's result (`announce_pivot` runs before `emit` publishes), and
the buses deliver one transaction's events in order, so the notice is normally recorded
first. When it is not (a consumer that handles a transaction's events concurrently, or an
event whose producer lost the lineage, which `lost_lineage` already counts), the failure
compensates: the pivot is still kept, and the transaction ends `partially_committed`.

### 2. The actions on a bus

There is no engine to decide for the transaction. Each action is carried out by the
participant whose handler failed, in the same delivery of the event, under its lease.

| Action | What the participant does | On the bus |
|---|---|---|
| `RETRY` | Runs its handler again on the same event, with a full retry budget, up to the recovery handler's `max_retries` | Nothing new until the handler emits |
| `RETRY_WITH_ALTERNATE` | Runs its handler again on a copy of the event whose `data` is the original's with the recovery handler's `data` merged over it (a shallow merge, as `context_update`). Same `event_id`, `lineage`, `deadline` and trace | Nothing new; the event in the log and the bus is not changed. The follow-on events are caused by the original event |
| `SKIP` | Treats the event as handled: finishes the delivery, records no action (nothing to compensate) and announces no pivot | Only what the recovery handler emitted with `self.emit(...)`, caused by the failed event. If it emitted nothing, the chain stops there and the transaction stays `executing` (the tracker's `stall_after` reports it) |
| `MANUAL_INTERVENTION` | Publishes no `choreography.compensate`. Records the stop (section 4) and publishes the stop notice | `choreography.stopped`; the tracker moves the transaction to `forward_recovery` |
| `COMPENSATE_PIVOT` | Not supported: handled as an unusable answer (below) | As `MANUAL_INTERVENTION`, with `reason = "unsupported_answer"` |

- **Who retries:** the participant, in process. The lease of a delivery with a recovery
  handler covers its retries: `RetryDefaults.lease` times `max_retries + 1` of the
  recovery handler, plus the recovery handler's timeouts. Recovery retries are not
  persisted: a crash during them leaves the delivery's reservation to expire, and the
  redelivery starts again with a full budget, as a redelivery of any handler does today.
- **Where the alternate comes from:** from the recovery handler's answer, as data. As in
  orchestration (#715, "the alternative is data, not code"), the handler chooses its
  alternative from what it is given: here `event.data`, since a choreography has no
  context. The alternate is not published and not persisted; a resume (section 3) gives
  its own.
- **What `SKIP` emits:** what the recovery handler emits, nothing else. The emitted
  events are ordinary business events: their `emits=` check and their lineage are those of
  the failed handler. The skipped event's action is not recorded, so a later compensation
  of the transaction does not undo it.
- **An unusable answer** (the recovery handler raises or times out, returns something
  that is not an answer, returns `COMPENSATE_PIVOT`, or `RETRY` past `max_retries`) stops,
  as orchestration does: the stop notice's `reason` is `handler_error`,
  `invalid_answer`, `unsupported_answer` or `retries_exhausted`. Stopping undoes nothing
  that a person may want kept.
- **The metrics:** `sagaz_choreography_events_total{outcome}` gains `recovered` (a retry
  succeeded), `skipped` and `stopped`.

### 3. Operators: resume and resolve

A person answers a stop with a **request**, a control event that any process with a bus
publishes. The stopped participant decides whether the request wins, carries it out and
publishes the **fact**. The tracker folds facts only, so a request that loses never moves
the status. This is how compensation already works: `choreography.compensate` asks, and
`choreography.compensated` reports.

| Event | Published by | Means |
|---|---|---|
| `choreography.stopped` | The stopped participant | A handler stopped for forward recovery (the stop notice) |
| `choreography.resume` | An operator (API or CLI) | Request: run the stopped handler again, or skip it |
| `choreography.resolve` | An operator | Request: end the transaction without running anything |
| `choreography.resumed` | The stopped participant, once it won the claim | Fact: the stop was answered by a resume |
| `choreography.resolved` | The stopped participant, once it won the claim | Fact: the stop was answered by a resolution |
| `choreography.recovery_refused` | The stopped participant | A request lost, or could not be carried out |

They join `CONTROL_EVENTS` (`sagaz/choreography/_protocol_checks.py`), so a
`Choreography` refuses them as business event types, and the dispatcher never refuses or
queues them for a tenant, as `_CONTROL`. Every event is caused by the one it answers:
the stop notice by the failed event, a request by the stop notice, a fact or a refusal by
the request.

**Payloads.** They carry the fields of `SagaStoppedForRecovery`, `SagaResumed` and
`SagaResolved`, named for a choreography, plus what routes them.

| Event | Fields |
|---|---|
| `choreography.stopped` | `participant`, `stop_id`, `failed_event_type`, `failed_event_id`, `error_type`, `error_message`, `reason` (`manual_intervention`, `retries_exhausted`, `handler_error`, `invalid_answer`, `unsupported_answer`), `attempts`, `pivots` (the recorded pivot notices it descends from: `participant`, `pivot_event_type`, `pivot_event_id`), `nested_saga_id` (#677, `null` otherwise) |
| `choreography.resume` | `participant`, `stop_id`, `resumed_by`, `note`, `data_update` (merged over the event's `data`, as `context_update`; `{}` for a plain retry), `skip` (bool), `emit` (with `skip`: the events to emit in the handler's place, each `{"event_type", "data"}`) |
| `choreography.resolve` | `stop_id` (or `null`: every open stop of the transaction), `resolution` (`completed`, `partially_committed`: `RESOLUTIONS`), `resolved_by`, `note`, `replayed_as` |
| `choreography.resumed` | `participant`, `stop_id`, `request_id`, `failed_event_type`, `resumed_by`, `note`, `data_update`, `skipped` (bool) |
| `choreography.resolved` | `participant`, `stop_id`, `request_id`, `resolution`, `resolved_by`, `note`, `replayed_as` |
| `choreography.recovery_refused` | `participant`, `stop_id`, `request_id`, `reason` (`already_answered`, `compensated`, `completed`, `deadline_passed`, `unknown_stop`, `invalid_request`) |

`stop_id` is the stop notice's `event_id`. A request names it, so an answer is to one
stop: the next stop of the same handler is a new one and can be answered again, as #717
keys its claim "by the saga id and the stop it answers".

**Resume.** The participant that won the claim publishes `choreography.resumed`, then:

- without `skip`, runs its handler again on the stored event, with `data_update` merged
  over its `data`, under the same `current_cause`, so its emits are caused by the original
  event and its action is recorded (and compensable) as any other. The recovery handler
  applies again, with a full budget; the run may stop again, under a new `stop_id`;
- with `skip`, emits the request's `emit` events in the handler's place, caused by the
  original event, and records no action. An event type outside the handler's `emits=`,
  when it declared one, refuses the request (`invalid_request`) before anything runs.
  `skip` is allowed only for a stop (it is after a pivot by construction), so the
  orchestrated rule "only downstream of a completed pivot" holds.

**Resolve.** The participant that won the claim publishes `choreography.resolved`. Every
participant that receives the fact ends its part of the transaction as completed
(`forget`): nothing is compensated, its records and the owner's deadline are dropped, and
later business events of the transaction are refused, as after a completion (#816). The
tracker ends the transaction in the `resolution`.

**The operator API** is the engine's: `ChoreographyEngine.resume(correlation_id, stop_id,
*, data_update=None, skip=False, emit=(), resumed_by, note="")` and
`ChoreographyEngine.resolve(correlation_id, *, resolution, resolved_by, note="",
replayed_as=None, stop_id=None)`. Each publishes its request and, with `wait=` seconds,
waits for the fact or the refusal caused by it, and raises `NotAwaitingRecoveryError` on a
refusal. The CLI is `sagaz choreography resume` and `sagaz choreography resolve`, next to
`sagaz choreography list --status forward_recovery`, which lists open stops from the
tracker.

**Idempotency across redelivery.**

- **The failed event.** Its delivery is finished once the stop is recorded and the notice
  published, so a later copy is a duplicate. A crash between the two leaves the
  reservation to expire; the redelivery finds the stop recorded for the event and
  publishes the notice again under the same `stop_id`, without running the handler. On
  the unified log the record and the notice are one write.
- **A request** is a control delivery like `choreography.compensate`: claimed with a
  lease, finished when carried out. The claim on the stop records the request's
  `event_id` as the winner, so the redelivery of the *winning* request after a crash
  wins again and carries it out again; any other request is refused.
- **The rerun handler** runs at least once, as every handler does: a crash during it
  reruns it on redelivery of the request. It gets the same `event_id` as the first run, so
  a handler that keeps its own idempotency key by event id must release it when it
  raises, or the rerun is taken for a duplicate.
- **The facts** are folded once per `stop_id` by the tracker, so a fact published twice
  changes nothing.

### 4. Durability and concurrency

| Where | What is persisted |
|---|---|
| **Participant state** (`ParticipantState`) | Per stop: tenant, participant, correlation id, `stop_id`, the failed event (its envelope, `Event.to_dict()`), `reason`, `attempts`, the error, when it stopped, and the answer: `null`, or the winning request's `event_id` and its kind (`resume`, `resolve`, `compensated`). New methods: `record_stop`, `stops(participant, correlation_id)` and `answer_stop(participant, stop_id, request_id, kind) -> bool`. A state without them keeps the default that refuses recovery handlers at registration, as `begin()` refuses an event-time deadline on a state without `deadline()` |
| **The unified log** | The stop as a `saga_activity` row of the participant, written in the same `LogWrite` as the stop notice and its outbox message (as `record_action` and `emit` are). The answer is a conditional update of that row. The six events as log entries of the transaction. The tracker's `TransactionStatusChanged` entries to and from `forward_recovery`, as for every other status |
| **The tracker** (`TransactionStatus`) | `stops` (each stop notice's fields) and `answers` (each fact's fields), keyed by `stop_id`; the status derived from them. In the classic store, inside the `choreography` record's context, as `pivots` is; `_SAGA_STATUS` maps `forward_recovery` to `SagaStatus.FORWARD_RECOVERY` |

- **SQL participant states** (SQLite, PostgreSQL) gain a table for stops: a schema change
  under the existing per-component migration. `prune` leaves an open stop alone: it is
  not finished.
- **The memory state** bounds stops by `max_tracked_transactions`, as tombstones.

**One operator wins, without a central row.** The authority is the stopped participant's
state, which is the one place that holds the stop. `answer_stop` is one atomic
compare-and-set on the stop's answer: it succeeds when the answer is empty, or already
names the same request (its redelivery), and fails otherwise. Every replica of the
participant shares the state, so two replicas that receive two requests let exactly one
win. The loser publishes `choreography.recovery_refused` (`already_answered`) and runs
nothing. Nothing runs before the claim is won, and a decision is not queued: the loser
reads the new status and decides again. This replaces the earlier wording of the contract
("by the tracker's record version"): the classic tracker record has no version, and the
tracker is not on the path of a request.

**What the tracker derives,** whatever order the facts arrive in. In order of precedence:

1. a `choreography.compensate` was seen: the compensation statuses, as today;
2. else a `choreography.resolved` answers a stop: its `resolution`;
3. else a stop without an answer: `forward_recovery`;
4. else a completion event: `completed`; else `executing`.

So a resume fact moves `forward_recovery` back to `executing`, and the run may stop again
(a new stop), complete, or fail and compensate. `forward_recovery` is not ended: `ENDED`
does not change, `ended_at` stays `NULL`, and the reports' choreographed
`forward_recovery` column starts counting.

### 5. Interactions

**The late undo of #676.** A stopped handler recorded no action, so a compensation that
arrives while it is stopped undoes the participant's other actions only. The participant
then answers its open stops with `compensated` (`answer_stop`, kind `compensated`), so a
later resume is refused (`compensated`). The race goes the other way too: a resume that
won its claim before the compensation reruns the handler; when it completes after the
compensation, `record_action` returns True and the action is undone late (#676), or, for a
pivot, kept and reported (`kept_late`). Nothing new is needed for that race: the rerun is
an ordinary handler run.

**Deadlines (#449, #749).** A stop does not suspend the transaction's deadline: the owner's
`DeadlineWatcher` does not know of it. When the deadline expires, the owner publishes
`choreography.compensate`; the transaction leaves `forward_recovery` for `compensating`
and ends `partially_committed` (a pivot completed) or `failed`. Whether a stop should
suspend the deadline is open (question 2).

**Lateness (#817).** Lateness is judged when an event is delivered. A resume is a control
event and is never judged late; the rerun is not a new delivery, so the failed event is
not judged again. But the events the rerun emits are new, with `created_at` at the
resume: with an event-time deadline that has passed, every participant judges them late
and the owner compensates. So the participant refuses a resume (`deadline_passed`) when
the stored event carries a `SharedDeadline` that has passed on its clock, instead of
running a handler whose result will be refused.

**After a completion (#816).** A participant that saw the transaction complete has a
completion tombstone; it refuses a resume (`completed`) unless the engine has
`act_after_completion=True`. Completion while a stop is open is question 3.

**Nested sagas (#677).** A participant whose nested saga stops in `forward_recovery`
records a stop with `nested_saga_id` and publishes the stop notice, with the
`SagaStoppedForRecovery` fields of the nested run. A resume of that stop calls
`resume_forward(nested_saga_id, context=data_update, skip=...)` (#716, #717) instead of
rerunning the handler; a resolve calls the nested saga's resolution. The claim, the facts
and the tracker are the same.

### 6. Out of scope

- **`COMPENSATE_PIVOT`.** Participants forget what a pivot committed (#571): undoing a
  pivot needs every participant to undo the pivot's ancestors, a global protocol this ADR
  does not design. The answer is refused at run time as an unusable answer (section 2).
- **Resuming a `partially_committed` transaction.** It is ended, as in orchestration
  ([why](../../reference/saga-lifecycle.md#a-partially-committed-saga-is-not-resumed)).
- **Recovery before a pivot.** A failure before a pivot compensates, as today.
- **A coordinator.** No engine, tracker or log row decides for the participants.
- **Persisting recovery retries** across a crash (section 2).
- **The Flink SQL and Iceberg summaries** of the new facts: they pass
  `TransactionStatusChanged` through, so the status is right; mapping the notices
  themselves (for example to count resumes) is a follow-up, as for the orchestrated
  `SagaResumed`.

## Consequences

### Positive

- Both styles give the same meaning to each answer and each operator decision, so a
  guide, a runbook and the reports read the same.
- The participant that owns the failed handler decides, and its state, already shared by
  its replicas, is the one claim: no coordinator, and no dependency on the tracker's
  storage.
- The requests and facts follow the existing control-event pattern, so tenancy,
  tracing, the outbox and the tracker's fold apply unchanged.
- #677 gets the `forward_recovery` outcome it needs, with the nested saga's own resume.

### Negative

- Six new control events, a new participant-state table and a schema change of the
  SQL participant states.
- The operator API is asynchronous: a refusal comes back as an event, not as an
  exception of the write, unless the caller waits.
- A stop holds the failed event in the participant state until it is answered; a stop
  nobody answers is kept indefinitely.
- `SKIP` without an emit stops the chain silently, as the contract of #715 says; only
  the tracker's stall detection shows it.

## Alternatives considered

- **The tracker or the unified log row decides who wins** (the wording of #715 for a
  choreography). Rejected: the classic tracker record has no version, a deployment may run
  no tracker or several, and the tracker would become a coordinator on the path of every
  answer.
- **A recovery argument on `@on_event` (`recover=`).** Kept for the imperative
  `on(..., recover=)`, where everything is passed at once; a separate decorator keeps the
  declarative style symmetric with `@compensate` and with the orchestrated
  `@forward_recovery`.
- **The alternate as a re-published event.** Rejected: it would be a new event, with a new
  id and lineage, that every other participant could handle; #715 says the event in the
  log is not changed.
- **Compensating on `COMPENSATE_PIVOT`** (handled as a plain failure). Rejected for a stop:
  it would undo what a person might want to keep, and the pivot would still stay.

## Open questions

1. **The answer's spelling for an alternate.** The pair `(RETRY_WITH_ALTERNATE, data)` is
   proposed; a small value object (`Alternate(data)`) would type better. Either is a
   public API.
2. **Should a stop suspend the deadline?** Today it does not (section 5). Suspending needs
   the owner to learn of the stop (it receives the notice) and a state operation to pause
   and restart a deadline; not suspending means a person must answer before it expires.
3. **A completion event while a stop is open.** In a choreography another branch can emit
   a completion event while one participant is stopped. The precedence proposed above
   keeps the transaction in `forward_recovery`, but participants that see the completion
   `forget` the transaction and drop the owner's deadline. Whether completion should
   answer the stop, or the stop should hold back the completion, is not settled.
4. **Several open stops in one transaction** (parallel branches). Claims are per stop. A
   `resolve` without a `stop_id` answers every open stop, but each stopped participant
   claims its own, so one stop may be resumed while another is resolved. Whether a
   resolution needs every open stop, and what the tracker reports meanwhile, is open.
5. **The log kind of the new events.** `EventKind` has no kind for them. Writing
   `business` pollutes the business counts (`CHOREOGRAPHY_PARTICIPANTS`); a new kind needs
   the PostgreSQL `CHECK` migration and the two-release writer switch of the `pivot` kind;
   `lifecycle` needs no migration but is read today as an orchestrated lifecycle event.
6. **Does `Role` declare recovery** (`Role.recovers`, #755)? Retries and timeouts are
   local policy and stay out of the protocol; a stop changes what other participants and
   the tracker see, so it may be protocol.
7. **The waiting gauge.** `sagaz_saga_needs_attention` counts the saga storage's records
   and leaves the tracker's `choreography` records out. Whether choreographed stops join
   it, or get a gauge of their own, is not settled.

## References

- Issue #665 (this design), #677 (nested sagas), #675 (epic: resume and resolve),
  #715 (the orchestrated model), #716 and #717 (`resume_forward`), #720 and #721 (the
  pivot statuses and events), #676 (late undo), #749, #816 and #817 (deadlines and
  lateness), #755 (`Role.pivots`, `Role.compensates`).
- [Saga lifecycle after a pivot](../../reference/saga-lifecycle.md)
- [Saga choreography](../../patterns/choreography.md)
- [Pivots and forward recovery](../../guides/pivots-and-forward-recovery.md)
