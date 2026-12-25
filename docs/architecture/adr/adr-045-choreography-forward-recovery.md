# ADR-045: Forward recovery in a choreography

## Status

**Accepted** | Date: 2026-12-14 | Accepted: 2026-12-20 (delivered by #665) | Implemented: v2.7.0 (Choreography Protocol)

> **3.0.0 (2026-12):** the classic stores this ADR describes next to the unified log were
> removed (#700): the SQLite and PostgreSQL participant states and their `choreography_*`
> tables (section 4's "SQL participant states"), the tracker's `choreography` records in
> the saga storage, and the classic claim of an orchestrated decision. A durable
> participant keeps its stops, answers and suspended deadlines on the saga log
> (`ChoreographyEngine(bus, saga_log=...)`, `SagaLogParticipantState`), and a tracker keeps
> its statuses in memory or on the log (`ChoreographyTracker(bus, saga_log=...)`). The
> claim on a stop's answer (`answer_stop`) is a conditional write on the log, and of two
> operators of an orchestrated saga the log's version check lets one win. `sagaz migrate
> unify` copies 2.x stops and suspensions. Current guide:
> [Answering a stop](../../library/choreography/pivots.md#answer-a-stop).

Design of #665. Extends [ADR-023](adr-023-pivot-irreversible-steps.md) (pivots and
forward recovery) and [ADR-029](adr-029-saga-choreography.md) (choreography) with the
orchestrated model that #715 fixed in
[Forward recovery: resume and resolve](../../reference/saga-lifecycle.md#forward-recovery-resume-and-resolve).
#677 (a saga as a node) depends on it: a participant whose nested saga stops in
`forward_recovery` reports its transaction as `forward_recovery` through the stop notice
defined here.

Implemented so far: the participant state's stops and deadline suspension (section 4,
#904), the recovery handlers with the actions of section 2 (#905), the stop notice with the
`forward_recovery` status (#906), the requests, facts and refusals (#907), and the operator
API and CLI (#908). What the implementation settled:

- A payload leaves out a field that has no value (`nested_saga_id`, `replayed_as`).
- A resume that gives both `skip` and `data_update`, or `emit` without `skip`, is refused
  (`invalid_request`): one of the two would be ignored in silence.
- A participant whose stops were all answered before a resolution arrives refuses it once,
  on its last stop; one with no stop in the transaction says nothing.
- A resumed handler is after a pivot by construction: a completion seen meanwhile makes the
  participant forget the pivot notice, and a failure of the rerun still asks the recovery
  handler.
- The operator's process does not know the participant, so a resume may leave `participant`
  out: the one with the stop answers, and an id that no participant knows gets no answer.
- With `wait=`, a resolution returns the first `choreography.resolved`, not one per stop:
  the first ends the transaction, and the operator's process may have no tracker.
- An operator's process listens as an observer (`create_event_bus(observer=True)`), outside
  the services' consumer groups: in one, it would take their events.

The transitions are in the lifecycle contract
([Choreographed forward recovery](../../reference/saga-lifecycle.md#choreographed-forward-recovery)).

## Context

An orchestrated saga whose step fails after a completed pivot asks the step's
`@forward_recovery` handler (#570, `sagaz/core/decorators/_forward.py`). The handler
answers `RETRY`, `RETRY_WITH_ALTERNATE`, `SKIP`, `MANUAL_INTERVENTION` or
`COMPENSATE_PIVOT`. A saga that stops waits in `forward_recovery` for a person, who
resumes it (`SagaResumed`) or resolves it (`SagaResolved`). One operator wins, by the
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
  status the tracker writes with a version check. The classic tracker record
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
- **Checked at definition:** a recovery handler for an event type the participant does
  not handle, or two for one event type, is a `SagaDefinitionError`, as two handlers are.
- **A participant with a recovery handler and an in-memory state** gets the warning that
  a pivot gets today (`fragile()`): its stops do not survive a restart.

**The answer.** **Decision:** the recovery handler returns a `RecoveryAction`, the enum
of orchestration (`sagaz/core/execution/_pivot_types.py`, exported as
`sagaz.RecoveryAction`), bare for every action but one. `RETRY_WITH_ALTERNATE` is returned
as the tuple `(RecoveryAction.RETRY_WITH_ALTERNATE, {...})`, whose second item is the
`data` to merge over the event's (section 2).

- *Why the same enum:* both styles give each answer the same meaning, so a runbook, a
  guide and a reader of the metrics see one set of names.
- *Why a tuple for the alternate:* an orchestrated handler writes its alternative into
  the shared context before it answers. A choreography has no shared context: the event
  is immutable and the participant's state is not the handler's input. The data has to
  come back through the return value. A tuple needs no new public type; a value object
  (`Alternate(data)`) would type better but adds a second way to say the same answer.
- *Checked at run time:* a bare `RETRY_WITH_ALTERNATE`, a tuple with another action, or a
  tuple whose second item is not a mapping is an unusable answer (`invalid_answer`,
  section 2).

**Only after a pivot.** The recovery handler is asked only when the failed event descends
from a completed pivot. That is, when the participant has recorded a `choreography.pivoted`
notice of the transaction whose last lineage hop, `(pivot_event_id, pivot participant)`, is
in the failed event's `lineage`. Otherwise the failure asks for compensation, as today; that is
the orchestrated rule (`_after_completed_pivot`) read on the lineage. The pivot notice is
published before the pivot's result (`announce_pivot` runs before `emit` publishes). The
buses deliver one transaction's events in order, as does the unified log's relay (#920),
so the notice is normally recorded first. It may not be: a consumer can handle a
transaction's events concurrently, or a producer can lose the lineage, which
`lost_lineage` already counts. Then the failure compensates: the pivot is still kept,
and the transaction ends `partially_committed`.

**Recovery is not part of the protocol.** **Decision:** `Role` (#755) does not declare
recovery handlers: there is no `Role.recovers`.

- *Why:* a recovery handler is the participant's own policy for its own failure, like its
  retries and its timeouts, which `Role` leaves out too. No other participant acts
  differently because one may recover: what they need to know is where the points of no
  return are, and `Role.pivots` says that. Adding or removing a recovery handler changes
  no other participant's obligation, so it does not change the protocol's digest.
- The stop notice and the operator events are control events (section 3): a `Choreography`
  checks them as it checks `choreography.compensate`, without any `Role` declaring them.

### 2. The actions on a bus

There is no engine to decide for the transaction. Each action is carried out by the
participant whose handler failed, in the same delivery of the event, under its lease.

| Action | What the participant does | On the bus |
|---|---|---|
| `RETRY` | Runs its handler again on the same event, with a full retry budget, up to the recovery handler's `max_retries` | Nothing new until the handler emits |
| `(RETRY_WITH_ALTERNATE, data)` | Runs its handler again on a copy of the event whose `data` is the original's with the returned `data` merged over it (a shallow merge, as `context_update`). Same `event_id`, `lineage`, `deadline` and trace | Nothing new; the event in the log and the bus is not changed. The follow-on events are caused by the original event |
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
- **An unusable answer** stops, as orchestration does. An answer is unusable when the
  recovery handler raises or times out, returns something that is not an answer, returns
  `COMPENSATE_PIVOT`, or returns `RETRY` past `max_retries`. The stop notice's `reason` is
  `handler_error`, `invalid_answer`, `unsupported_answer` or `retries_exhausted`. Stopping undoes nothing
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
| `choreography.resume` | An operator (API or CLI) | Request: run the stopped handler of one stop again, or skip it |
| `choreography.resolve` | An operator | Request: end the transaction without running anything, answering every open stop |
| `choreography.resumed` | The stopped participant, once it won the claim | Fact: the stop was answered by a resume |
| `choreography.resolved` | Each stopped participant, once it won the claim on its stop | Fact: the stop was answered by the transaction's resolution |
| `choreography.recovery_refused` | The stopped participant | A request lost, or could not be carried out |

They join `CONTROL_EVENTS` (`sagaz/choreography/_protocol_checks.py`), so a
`Choreography` refuses them as business event types, and the dispatcher never refuses or
queues them for a tenant, as `_CONTROL`. Every participant of the transaction receives
them, as it receives `choreography.compensate`. Every event is caused by the one it
answers: the stop notice by the failed event, a request by the stop notice, a fact or a
refusal by the request.

**Payloads.** They carry the fields of `SagaStoppedForRecovery`, `SagaResumed` and
`SagaResolved`, named for a choreography, plus what routes them.

| Event | Fields |
|---|---|
| `choreography.stopped` | `participant`, `stop_id`, `failed_event_type`, `failed_event_id`, `error_type`, `error_message`, `reason` (`manual_intervention`, `retries_exhausted`, `handler_error`, `invalid_answer`, `unsupported_answer`), `attempts`, `pivots` (the recorded pivot notices it descends from: `participant`, `pivot_event_type`, `pivot_event_id`), `nested_saga_id` (#677, `null` otherwise) |
| `choreography.resume` | `participant`, `stop_id`, `resumed_by`, `note`, `data_update` (merged over the event's `data`, as `context_update`; `{}` for a plain retry), `skip` (bool), `emit` (with `skip`: the events to emit in the handler's place, each `{"event_type", "data"}`) |
| `choreography.resolve` | `resolution` (`completed`, `partially_committed`: `RESOLUTIONS`), `resolved_by`, `note`, `replayed_as` |
| `choreography.resumed` | `participant`, `stop_id`, `request_id`, `failed_event_type`, `resumed_by`, `note`, `data_update`, `skipped` (bool), `suspended_seconds` (how long the stop was open, on the participant's clock: section 5) |
| `choreography.resolved` | `participant`, `stop_id`, `request_id`, `resolution`, `resolved_by`, `note`, `replayed_as` |
| `choreography.recovery_refused` | `participant`, `stop_id`, `request_id`, `reason` (`already_answered`, `compensated`, `unknown_stop`, `invalid_request`) |

`stop_id` is the stop notice's `event_id`.

**A resume answers one stop; a resolution answers the transaction.** **Decision:** a
`choreography.resume` names one `stop_id` and answers that stop only. A
`choreography.resolve` names no stop: it is for the transaction, and every participant
with an open stop of the transaction claims each of its open stops with it and publishes
one `choreography.resolved` per stop.

- *Why a resume is per stop:* what a resume runs is one participant's handler on one
  event, with data a person chose for that failure. Two stops of parallel branches
  failed for their own reasons and are fixed separately. As #717 keys its claim "by the
  saga id and the stop it answers", the next stop of the same handler is a new one and
  can be resumed again.
- *Why a resolution is per transaction:* `SagaResolved` ends the saga, not a step. A
  person who settles the transaction settles all of it; a transaction resolved while a
  branch still waits would be ended and in `forward_recovery` at once.
- **While another stop stays open,** a resume leaves the transaction in
  `forward_recovery`: the status leaves it only when no stop is open (section 4).
- **A resume and a resolution racing** for the same stop: that stop's claim decides
  (section 4). When the resume wins one stop and the resolution the others, the
  resolution still ends the transaction. The resumed handler runs, and its results reach
  participants that ended the transaction, which treat them as after a completion (#816).
- **Two resolutions with different `resolution`s racing** can each win a different stop.
  The tracker then derives `partially_committed`: some work was declared left undone, and
  `completed` would hide it. The losing operator gets `already_answered` for each stop it
  lost.

**Resume.** The participant that won the claim publishes `choreography.resumed`, then:

- without `skip`, runs its handler again on the stored event, with `data_update` merged
  over its `data`, under the same `current_cause`. So its emits are caused by the original
  event, and its action is recorded (and compensable) as any other. The recovery handler
  applies again, with a full budget; the run may stop again, under a new `stop_id`;
- with `skip`, emits the request's `emit` events in the handler's place, caused by the
  original event, and records no action. An event type outside the handler's `emits=`,
  when it declared one, refuses the request (`invalid_request`) before anything runs.
  `skip` is allowed only for a stop (it is after a pivot by construction), so the
  orchestrated rule "only downstream of a completed pivot" holds.

**Resolve.** Each participant that won the claim on a stop publishes
`choreography.resolved`. Every participant that receives the fact ends its part of the
transaction as completed (`forget`). Nothing is compensated, and its records and the
owner's deadline are dropped. Later business events of the transaction are refused, as
after a completion (#816). The tracker ends the transaction in the `resolution`.

**The operator API** is the engine's: `ChoreographyEngine.resume(correlation_id, stop_id,
*, data_update=None, skip=False, emit=(), resumed_by, note="")` and
`ChoreographyEngine.resolve(correlation_id, *, resolution, resolved_by, note="",
replayed_as=None)`. Each publishes its request and, with `wait=` seconds, waits for the
fact or the refusal caused by it (for a resolution, one per stop the tracker knows open),
and raises `NotAwaitingRecoveryError` on a refusal. The CLI is `sagaz choreography resume`
and `sagaz choreography resolve`, next to `sagaz choreography list --status
forward_recovery`, which lists open stops from the tracker.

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
| **Participant state** (`ParticipantState`) | Per stop: tenant, participant, correlation id, `stop_id`, the failed event (its envelope, `Event.to_dict()`), `reason`, `attempts`, the error, when it stopped, and the answer: `null`, or the winning request's `event_id` and its kind (`resume`, `resolve`, `compensated`). New methods: `record_stop`, `stops(participant, correlation_id)` and `answer_stop(participant, stop_id, request_id, kind) -> bool`. A state without them keeps the default that refuses recovery handlers at registration, as `begin()` refuses an event-time deadline on a state without `deadline()`. The owner's deadline gains a suspension (section 5): `suspend_deadline` and `resume_deadline` |
| **The unified log** | The stop as a `saga_activity` row of the participant, written in the same `LogWrite` as the stop notice and its outbox message (as `record_action` and `emit` are). The answer is a conditional update of that row. The six events as log entries of the transaction, of kind `recovery` (below). The tracker's `TransactionStatusChanged` entries to and from `forward_recovery`, as for every other status |
| **The tracker** (`TransactionStatus`) | `stops` (each stop notice's fields) and `answers` (each fact's fields), keyed by `stop_id`, and whether a completion event was seen; the status derived from them. In the classic store, inside the `choreography` record's context, as `pivots` is; `_SAGA_STATUS` maps `forward_recovery` to `SagaStatus.FORWARD_RECOVERY` |

- **SQL participant states** (SQLite, PostgreSQL) gain a table for stops and a suspension
  column on the deadline: a schema change under the existing per-component migration.
  `prune` and `forget` leave an open stop alone: it is not finished.
- **The memory state** bounds stops by `max_tracked_transactions`, as tombstones.

**The log kind.** **Decision:** a new unified-log kind, `EventKind.RECOVERY`
(`recovery`), for the six events, rolled out as the `pivot` kind was (`PIVOT_NOTICE_KIND`
in `sagaz/core/storage/saga_log/_model.py`):

1. **v2.7.0** adds `EventKind.RECOVERY`, the PostgreSQL `CHECK` constraint migration and
   the read rule. Readers accept `recovery` and classify the six events by event type,
   whatever kind was written. Writers keep writing `business` (`RECOVERY_KIND =
   EventKind.BUSINESS`).
2. **v2.8.0** writes `recovery` (`RECOVERY_KIND = EventKind.RECOVERY`, #910). Its changelog
   says to upgrade every reader (trackers, analytics, CDC readers, visualization) to v2.7.0
   or later first.

- *Why not `business`:* the business counts (`CHOREOGRAPHY_PARTICIPANTS`,
  `CHOREOGRAPHY_HOP_LATENCY`) would count operator decisions as participant work; the
  read rule by event type covers the rows written during the transition only.
- *Why not `lifecycle`:* it is read today as an orchestrated saga's lifecycle event
  (ADR-033), so a choreographed stop would be taken for one.
- *Why two releases:* a reader older than the kind parses `EventKind(row["kind"])` and
  fails on an unknown value, as #720 found for `pivot`.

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
2. else a `choreography.resolved` answers a stop: its `resolution`, or
   `partially_committed` when the resolutions differ (section 3);
3. else a stop without an answer: `forward_recovery`;
4. else a completion event: `completed`; else `executing`.

So a resume fact moves `forward_recovery` back to `executing` when it answers the last
open stop, and the run may stop again (a new stop), complete, or fail and compensate. A
completion event seen while a stop was open leaves the transaction in
`forward_recovery` (section 5); once the stop is resumed, rule 4 makes it `completed`.
`forward_recovery` is not ended: `ENDED` does not change, `ended_at` stays `NULL`, and the
reports' choreographed `forward_recovery` column starts counting.

**The waiting gauge.** **Decision:** a choreographed transaction in `forward_recovery`
counts in `sagaz_saga_needs_attention`, as an orchestrated saga in `forward_recovery`
does. Once `_SAGA_STATUS` maps the status, the tracker's `choreography` record carries
`forward_recovery`. `saga_attention_summary()` already counts that record under the
saga name `choreography`, as it counts a choreographed `partially_committed` today. There
is no gauge of its own.

- *Why:* the gauge answers "how many transactions wait for a person", whichever style
  ran them. One series per status keeps the `SagaNeedsAttention` runbook and the
  dashboards working for both; a second gauge would need a second alert.

### 5. Interactions

**The late undo of #676.** A stopped handler recorded no action, so a compensation that
arrives while it is stopped undoes the participant's other actions only. The participant
then answers its open stops with `compensated` (`answer_stop`, kind `compensated`), so a
later resume is refused (`compensated`). The race goes the other way too: a resume that
won its claim before the compensation reruns the handler. When the rerun completes after
the compensation, `record_action` returns True, and the action is undone late (#676) or,
for a pivot, kept and reported (`kept_late`). Nothing new is needed for that race: the rerun is
an ordinary handler run.

**Deadlines (#449, #749, #817).** **Decision:** a stop suspends the transaction's
deadline. The owner of the deadline receives the stop notice, as every participant does,
and suspends its deadline (`suspend_deadline`, recording when, on its clock); its
`DeadlineWatcher` does not claim a suspended deadline. The deadline stays suspended while
any stop of the transaction is open. When the last open stop is resumed, the owner
resumes the deadline (`resume_deadline`) with the budget that remained at the suspension:
the due time moves later by how long it was suspended. A resolution ends the deadline,
as a completion does.

- *Why:* a deadline that kept running would compensate the transaction while it waits
  for a person, and the person who chose to wait (`MANUAL_INTERVENTION`) would find it
  undone around the stop. The deadline bounds how long the transaction runs, not how long
  a person takes.
- **A deadline that expired before the owner received the stop** has already published
  `choreography.compensate`. The compensation wins (section 4): the stopped participant
  answers its stop with `compensated`, and the transaction ends `partially_committed` (a
  pivot completed) or `failed`.
- **The shared deadline (#817).** The stored event carries its `SharedDeadline`. A rerun
  runs under that deadline moved later by `suspended_seconds`, the time the stop was open
  on the stopped participant's clock, which `choreography.resumed` carries. So the
  events the rerun emits carry the moved deadline, and the participants that receive
  them judge them against it. The owner moves its own deadline by the suspension on its
  own clock; the two differ by the bus's delivery delays, and the owner's is the one that
  compensates. Events of a parallel branch that did not stop keep the deadline they
  carry: that branch did not wait for a person.

**Lateness (#817).** Lateness is judged when an event is delivered. A resume is a control
event and is never judged late, and the rerun is not a new delivery, so the failed event
is not judged again. The events the rerun emits are new deliveries and are judged, against
the moved deadline they carry (above). A resume is no longer refused for a passed deadline:
a suspended deadline does not pass.

**A completion while a stop is open (#816).** **Decision:** the stop takes precedence. In
a choreography another branch can emit a completion event while one participant is
stopped. The tracker records the completion, and the transaction stays in
`forward_recovery` until the stop is answered. A resume of it then leaves
`forward_recovery` for `completed`, since the completion is recorded; a resolution ends
it in its `resolution`.

- *Why:* a person was asked to decide about the stopped handler; another branch
  finishing does not decide it. Ending the transaction `completed` would hide work that
  failed after a pivot and was neither done nor declared undone.
- **The participants** that see the completion do what they do today: they `forget` the
  transaction, keep a completion tombstone, and the owner's deadline ends (no deadline is
  left to suspend). The stopped participant keeps its open stops (`forget` leaves them),
  so it can still be resumed or resolved. A resumed handler's emits reach participants
  that saw the completion, which handle them as after a completion (#816):
  refused unless the engine has `act_after_completion=True`.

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
- **Recovery in `Role`** (section 1).
- **The Flink SQL and Iceberg summaries** of the new facts: they pass
  `TransactionStatusChanged` through, so the status is right. Mapping the notices
  themselves, for example to count resumes, is a follow-up, as for the orchestrated
  `SagaResumed`.

### Summary of the decisions settled in review

| Question | Decision | Section |
|---|---|---|
| How an alternate is spelled | `(RecoveryAction.RETRY_WITH_ALTERNATE, {...})`; every other action bare | 1 |
| Does a stop suspend the deadline | Yes; resumed with the remaining budget, ended by a resolution | 5 |
| A completion while a stop is open | The stop takes precedence; the completion is recorded | 5 |
| Several open stops | A resume per stop, a resolution per transaction | 3 |
| The log kind | `recovery`: read in v2.7.0, written from v2.8.0 | 4 |
| Does `Role` declare recovery | No: local policy, as retries and timeouts | 1 |
| The waiting gauge | Choreographed stops count in `sagaz_saga_needs_attention` | 4 |

## Consequences

### Positive

- Both styles give the same meaning to each answer and each operator decision, so a
  guide, a runbook, the reports and the waiting gauge read the same.
- The participant that owns the failed handler decides, and its state, already shared by
  its replicas, is the one claim: no coordinator, and no dependency on the tracker's
  storage.
- The requests and facts follow the existing control-event pattern, so tenancy,
  tracing, the outbox and the tracker's fold apply unchanged.
- A person who is asked to decide has the time to: the deadline waits with them.
- #677 gets the `forward_recovery` outcome it needs, with the nested saga's own resume.

### Negative

- Six new control events, a new participant-state table, a deadline suspension, a schema
  change of the SQL participant states and a new log kind with a two-release rollout.
- The operator API is asynchronous: a refusal comes back as an event, not as an
  exception of the write, unless the caller waits.
- A stop holds the failed event in the participant state until it is answered, and holds
  the deadline with it; a stop nobody answers is kept indefinitely and its transaction
  never times out. The waiting gauge and the listing are what show it.
- A resolution is per transaction but is claimed stop by stop, so two racing resolutions
  can split; the tracker reads that as `partially_committed`.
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
- **An `Alternate(data)` value object** as the answer. Rejected: a second public spelling
  of `RETRY_WITH_ALTERNATE`, for a type check the run-time check of the tuple gives too.
- **The alternate as a re-published event.** Rejected: it would be a new event, with a new
  id and lineage, that every other participant could handle; #715 says the event in the
  log is not changed.
- **Compensating on `COMPENSATE_PIVOT`** (handled as a plain failure). Rejected for a stop:
  it would undo what a person might want to keep, and the pivot would still stay.
- **A deadline that keeps running through a stop.** Rejected: it compensates around the
  person who was asked to decide.
- **A completion that answers the open stops.** Rejected: it would end a transaction whose
  failed work nobody decided about.
- **A resolution per stop.** Rejected: the transaction would be ended and waiting at once.
- **Writing the events as `business` or `lifecycle`.** Rejected (section 4).
- **`Role.recovers`.** Rejected: recovery is local policy (section 1).
- **A gauge of its own for choreographed stops.** Rejected: a second alert for the same
  question.

## References

- Issue #665 (this design), #677 (nested sagas), #675 (epic: resume and resolve),
  #715 (the orchestrated model), #716 and #717 (`resume_forward`), #720 and #721 (the
  pivot statuses and events), #676 (late undo), #749, #816 and #817 (deadlines and
  lateness), #755 (`Role.pivots`, `Role.compensates`).
- [Saga lifecycle after a pivot](../../reference/saga-lifecycle.md)
- [Saga choreography](../../library/choreography/index.md)
- [Pivots and forward recovery](../../library/orchestration/pivots-and-forward-recovery.md)
