# Execution guarantees

What each supported configuration guarantees:

- which record is authoritative;
- what commits atomically;
- how events are delivered and deduplicated;
- what survives a crash;
- how tenants are isolated.

The [feature matrix](feature-matrix.md) says which capabilities each mode has. This page
says what you can rely on once they run.

Legend: ✅ guaranteed · ⚠️ conditional (the condition is stated) · ❌ not guaranteed ·
— does not apply. Every ✅ and ⚠️ cell cites a test that exercises the behavior.
`scripts/check_feature_matrix.py` fails if a cited test disappears, or if a ✅ or ⚠️
cell cites none. A script cannot tell whether the test proves the claim: a reviewer
checks that, as for the feature matrix.

## Supported configurations

Only these combinations are supported. Anything else is refused when it is configured,
or listed under [Where a guarantee is weaker](#where-a-guarantee-is-weaker). The services
each one needs, and the templates that run them, are in
[Deployment topologies](../infrastructure/topologies.md). The roles they combine are in
[Formations](../infrastructure/formations.md).

| Coordination | Engine | Layout | State and history stores | Transport |
|---|---|---|---|---|
| Orchestrated | `sagaz.Saga` | unified (the only layout since 3.0) | saga log: memory, SQLite, PostgreSQL, Redis | outbox brokers: the events a `Publication` selects, queued in the log write ([#687]); `OutboxSagaListener` is not atomic |
| Choreographed | `ChoreographyEngine` | in memory (no `saga_log`) | participant state in memory (the SQLite and PostgreSQL ones were removed in 3.0). Tracker statuses in process (3.0 removed its saga records) | choreography buses: in-memory `EventBus`, Redis Streams, Kafka, RabbitMQ |
| Choreographed | `ChoreographyEngine(saga_log=...)` | unified | saga log: memory, SQLite, PostgreSQL, Redis | the log's outbox, relayed to a choreography bus |

Brokers and buses are separate things. An **outbox broker** (`sagaz.core.outbox.brokers`:
memory, Redis Streams, Kafka, RabbitMQ) is what the outbox worker publishes to. A
**choreography bus** (`sagaz.choreography.buses`) is what participants subscribe to.
`EventBusBroker` connects the two for the unified layout.

Redis holds a saga log too (`redis://`, `rediss://` for TLS), with the contract of the
SQL stores. One write stores the transaction, its events, activities, deadlines and
outbox messages in one `MULTI`, or nothing. A write that lost a race to another client is
tried again (`tests/unit/core/test_saga_log_redis.py::TestConflicts::test_a_write_that_lost_a_race_is_tried_again`).
The server's persistence settings decide how much of an acknowledged write survives a
crash of the server. With AOF, `appendfsync always` loses nothing, and `everysec` loses
at most about a second.

## Authoritative state and projections

Each configuration has exactly one authoritative record of where a run is. Everything
else is derived from it, or is an optional history that may lag behind.

| Configuration | Authoritative | Derived (projections and histories) |
|---|---|---|
| Orchestrated, unified | the saga log: `saga_transaction`, `saga_activity` and `saga_log_event`, written together ✅ `tests/unit/core/test_unified_log_required_writes.py::TestDeclarativeUnified::test_a_failed_step_record_stops_and_compensates` | the event-sourcing view and its snapshots, the Fluss and Iceberg export, dashboards |
| Choreographed, without a saga log | each participant's state in its process's memory, lost with the process ✅ `tests/unit/test_choreography_state.py::TestAcrossProcesses::test_without_durable_state_a_restart_forgets` | the tracker's statuses in its memory, built from the events it observes; there is no global authority |
| Choreographed, unified | the saga log, for every participant ✅ `tests/unit/test_choreography_unified.py::TestAtomicity::test_a_failed_write_records_neither_state_nor_event` | the tracker, which derives a transaction's status from its log entries (incrementally, the same status as a full fold, #738 ✅ `tests/unit/test_choreography_incremental_fold.py::TestLogFold::test_the_incremental_fold_equals_the_full_fold`), and the export |
| Choreographed, a saga log per service | each participant's own saga log, for its state and outbox | the tracker's saga log (`records_events=True`, #630): the tracker records the events it observes and folds them as on a shared log, so its statuses survive a restart ✅ `tests/unit/test_choreography_tracker_own_log.py::TestRestart::test_a_new_tracker_on_the_same_file_goes_on` and equal an in-memory tracker's ✅ `tests/unit/test_choreography_tracker_own_log.py::TestParity::test_each_outcome`; it is a projection of the bus, not of the participants' logs |

Orchestration and choreography share the log's storage contract (one atomic `LogWrite`,
tenant scoping, per-transaction sequences, the outbox relay). They do not share a
coordination model: a coordinator invokes orchestrated steps, while choreographed
participants react to published events. Orchestrated lifecycle events are execution
history, not business messages; only the events a `Publication` selects go to a broker.
The [saga lifecycle](saga-lifecycle.md) reference defines the statuses each style records
after a pivot, which of them are ended, and the events that record them.

## Outcomes after a pivot

A saga that fails after a [pivot](../library/orchestration/pivots-and-forward-recovery.md) ends
`partially_committed` or stops in `forward_recovery`. The
[saga lifecycle](saga-lifecycle.md) reference defines the statuses, their events and
their transitions. This table says what holds for each.

| | `partially_committed` (ended) | `forward_recovery` (open: waits for a person) |
|---|---|---|
| Orchestrated, recorded | ✅ `SagaPartiallyCommitted`, once, where `SagaRolledBack` was; the log row gets `ended_at` and the context, on memory, SQLite `tests/unit/core/test_pivot_lifecycle_transitions.py::TestRecordedTransitions::test_the_row_and_the_projection_reach_its_status` and PostgreSQL `tests/integration/test_pivot_lifecycle_upgrade_postgresql.py::TestTransitions::test_every_orchestrated_transition` | ✅ `SagaStoppedForRecovery`, with no `CompensationStarted` before it; the log row keeps the context and no `ended_at` `tests/unit/core/test_pivot_lifecycle_recording.py::TestStoppedForRecovery::test_recorded_open_with_no_compensation_started` |
| Choreographed, recorded | ✅ the tracker's status, from the facts in any order, as a `TransactionStatusChanged` entry `tests/unit/test_choreography_lifecycle_transitions.py::TestTransitions::test_a_late_pivot_notice_moves_rolled_back_to_partially_committed`, on PostgreSQL too `tests/integration/test_pivot_lifecycle_upgrade_postgresql.py::TestTransitions::test_every_choreographed_transition` | ✅ the tracker's status, from the stop notice, as a `TransactionStatusChanged` entry with no `ended_at` `tests/unit/test_choreography_lifecycle_transitions.py::TestTransitions::test_the_facts_move_it_to_its_status`; on the unified log the stop and its notice are one write `tests/unit/test_choreography_stop_notice.py::TestOneWrite::test_concurrent_deliveries_keep_one_stop_and_one_notice` |
| Reports | ✅ counted under its own name; the embedded summary equals the Iceberg and Flink SQL ones `tests/unit/analytics/test_pivot_lifecycle_parity.py::TestAnUpgradedLog::test_every_engine_gives_the_same_summary`, through a real lakehouse in the release gate `tests/integration/test_lakehouse_e2e.py::test_the_pivot_outcomes_reach_the_parity_gate` | ✅ counted under its own name, and left out of `compensation_rate_pct` `tests/unit/analytics/test_pivot_outcomes_analytics.py::TestEmbedded::test_the_flow_summary_counts_each_outcome` |
| Resumed or resolved by a person | — ended | ✅ `resume_forward` continues the same run `tests/unit/core/test_operator_recovery_api.py::TestResumeForward::test_runs_the_pending_steps_with_the_context_given`, `resolve` ends it `completed` or `partially_committed` `tests/unit/core/test_operator_recovery_api.py::TestResolve::test_ends_the_saga_in_the_resolution`; a saga not in `forward_recovery` is refused `tests/unit/core/test_operator_recovery_api.py::TestResolve::test_refuses_a_saga_that_is_not_stopped`, and of two operators one wins, on the saga log `tests/unit/core/test_forward_resume_engine.py::TestOneOperatorWins::test_two_resumes_at_once_on_the_unified_log`, a resume against a resolution `tests/unit/core/test_operator_recovery_api.py::TestOneOperatorWins::test_a_resume_and_a_resolution_at_once`, and two processes at once, on SQLite and PostgreSQL `tests/unit/core/test_forward_resume_processes.py::TestConcurrentOperators::test_of_two_processes_resuming_at_once_exactly_one_wins`. Choreographed: the stopped participant runs its handler again `tests/unit/test_choreography_resume_resolve.py::TestResume::test_the_handler_runs_again_with_the_data_given` or ends the transaction `tests/unit/test_choreography_resume_resolve.py::TestResolve::test_it_ends_the_transaction_without_running_anything`, on the memory and SQLite states and the unified log; of concurrent answers one wins `tests/unit/test_choreography_resume_resolve.py::TestOneWins::test_concurrent_resumes_and_a_resolution`, across replicas on SQLite and PostgreSQL too `tests/unit/_choreography_restarts.py::ReplicaScenarios::test_of_two_requests_on_two_replicas_one_wins`; the stop survives a restart `tests/unit/_choreography_restarts.py::RestartScenarios::test_a_stop_survives_a_restart_and_is_resumed`, and a participant that died after the claim carries the request out when the broker delivers it again (at least once) `tests/unit/_choreography_restarts.py::RestartScenarios::test_a_process_that_dies_after_the_claim_runs_it_on_redelivery` |
| The deadline while it waits | — ended | ✅ choreographed: suspended, whatever process checks it, then resumed with the time that was left `tests/unit/test_choreography_resume_resolve.py::TestTheDeadline::test_it_resumes_with_the_budget_it_had`, across restarts on SQLite and PostgreSQL too `tests/unit/_choreography_restarts.py::RestartScenarios::test_the_deadline_stays_suspended_until_the_answer`. ⚠️ A deadline that expires before its owner receives the stop notice compensates, and the stop can no longer be resumed `tests/unit/test_choreography_resume_resolve.py::TestRefusals::test_a_compensated_transaction` |
| Rows written before #720 | ⚠️ read as written, never reclassified: `SagaRolledBack` / `rolled_back` `tests/unit/core/test_pivot_lifecycle_old_rows.py::TestOldStreams::test_an_old_stream_keeps_its_status`. A saga `migrate` copied from a classic record and an old stream is the one report that differs: the embedded summary says `partially_committed`, the lakehouse `rolled_back` `tests/unit/analytics/test_pivot_lifecycle_parity.py::TestMigratedRows::test_the_migrate_exception` | ⚠️ read as written: `SagaFailed` / `failed` `tests/unit/core/test_pivot_lifecycle_old_rows.py::TestOldStreams::test_an_old_stream_keeps_its_status`. Copied by `migrate` from a classic record: the embedded summary says `forward_recovery`, the lakehouse `failed` `tests/unit/analytics/test_pivot_lifecycle_parity.py::TestMigratedRows::test_the_migrate_exception` |
| The upgrade | ✅ the PostgreSQL `CHECK` takes the `pivot` kind without a scan, old rows read and new writers follow `tests/integration/test_pivot_lifecycle_upgrade_postgresql.py::TestUpgrade::test_old_rows_read_and_new_writers_follow`; a SQLite log file of 2.6.0 opens and takes the new rows `tests/unit/core/test_pivot_lifecycle_old_rows.py::TestASqliteFileFrom260::test_it_opens_reads_its_old_rows_and_takes_new_ones` | ✅ the same upgrade `tests/integration/test_pivot_lifecycle_upgrade_postgresql.py::TestUpgrade::test_old_rows_read_and_new_writers_follow` |

## What commits atomically

| Configuration | State with its history | State with the outbox event |
|---|---|---|
| Orchestrated, unified | ✅ one database transaction per transition; a failed write commits nothing and stops the saga `tests/unit/core/test_unified_log_required_writes.py::TestDeclarativeUnified::test_a_failed_step_record_stops_and_compensates` | ✅ the events a `Publication` selects are queued in the same transaction `tests/integration/test_orchestration_outbox_postgresql.py::TestAtomicity::test_a_failed_write_commits_neither_the_transition_nor_its_message` |
| Choreographed, in memory | — the participant state is the history, lost on exit | ❌ state and publication are separate: a crash between them loses one |
| Choreographed, unified | ✅ the activity and the event in one transaction `tests/unit/test_choreography_unified.py::TestAtomicity::test_a_failed_write_records_neither_state_nor_event` | ✅ the same transaction queues the event in the log's outbox `tests/unit/test_choreography_unified.py::TestAtomicity::test_a_failed_write_records_neither_state_nor_event` |

**Your own transaction and the outbox.** Atomicity needs the same connection, not the
same database:

| Producer | Atomic with your business write |
|---|---|
| `PostgreSQLOutboxStorage.insert(event, connection=conn)`, with `conn` in your transaction | ✅ both commit or both roll back `tests/integration/test_outbox_caller_transaction_postgresql.py::test_a_rolled_back_transaction_keeps_neither` |
| `PostgreSQLOutboxStorage.insert(event)`, without `connection=` | ❌ the storage takes its own pooled connection: the event survives a rollback of your transaction (`tests/integration/test_outbox_caller_transaction_postgresql.py::test_without_the_connection_the_event_outlives_a_rollback`) |
| `SQLiteOutboxStorage.insert(event, connection=...)` | — refused with an error, not silently separate (`tests/unit/core/outbox/test_outbox_tenancy.py::TestSQLiteOutboxRefusesACallersConnection::test_insert_refuses_a_connection`). For an atomic SQLite write, use the outbox shared with `SQLiteSagaLogStore` |
| Redis or in-memory outbox storage | ❌ no transaction to join. For an atomic Redis write, use the outbox of `RedisSagaLogStore`, written in the log's `MULTI` |

## Delivery and deduplication

Publication is **at least once** everywhere. Deduplication is local to a key and a
store. No configuration makes an effect outside the database happen exactly once:

- **Transport delivery:** an event can arrive more than once.
- **Deduplication:** a store remembers which keys it processed, and a redelivery of a
  remembered key is skipped.
- **Business effect:** a database write made in the same transaction as the
  deduplication record happens once. An HTTP call, an email or a message to another
  system cannot join that transaction and needs its own idempotency key or outbox.

| Path | Delivery | Retries and leases |
|---|---|---|
| Outbox worker → outbox broker | ✅ at least once: an event is marked sent only after the broker accepted it `tests/unit/core/outbox/test_outbox_worker.py::TestOutboxWorkerFailureHandling::test_handle_publish_failure_increments_retry` | ✅ workers claim exclusively (`FOR UPDATE SKIP LOCKED` on PostgreSQL) `tests/integration/test_integration_containers.py::TestPostgreSQLOutboxStorageIntegration::test_postgresql_concurrent_claim`; a claim older than `OUTBOX_CLAIM_TIMEOUT` (300 s) is released `tests/unit/core/outbox/test_outbox_worker.py::TestOutboxWorkerRecovery::test_recover_stuck_events`; after `OUTBOX_MAX_RETRIES` (10) failures the event goes to the dead letter queue `tests/unit/core/outbox/test_outbox_worker.py::TestOutboxWorkerFailureHandling::test_handle_publish_failure_moves_to_dead_letter` |
| Optimistic publish | ⚠️ at least once: published right after the commit, and the worker publishes any event the optimistic attempt did not mark sent `tests/unit/core/test_patterns.py::TestOptimisticPublisherUnit::test_optimistic_publisher_publish_failure` | the worker's |
| Unified orchestration (`Publication`) → outbox broker | ✅ at least once, from the log's outbox, through the same worker; a row the broker accepted but that was not marked sent goes out again with the same `event_id` `tests/integration/test_orchestration_outbox_postgresql.py::TestRelay::test_published_but_not_marked_sent_goes_out_again_with_the_same_id` | the worker's `tests/unit/core/test_orchestration_relay.py::TestRelay::test_a_failed_publication_is_retried_then_dead_lettered` |
| Unified choreography relay → bus | ✅ at least once, from the log's outbox `tests/unit/test_choreography_unified.py::TestPieces::test_the_relay_polls_in_the_background` | the worker's, with `max_retries` 100 by default |
| Kafka, Redis Streams, RabbitMQ bus → participant | ⚠️ at least once across a crash: the offset or acknowledgement is committed after the handlers return `tests/unit/test_kafka_bus.py::test_dispatch_handler_error_does_not_propagate`. A handler's exception is logged and the message is still acknowledged: retries and compensation are the engine's job, not the bus's. A message that cannot be deserialized is logged and skipped `tests/unit/test_kafka_bus.py::test_dispatch_malformed_value_is_skipped`. Redis Streams takes back an entry left pending once idle for `claim_min_idle_ms` (10 minutes; keep it above the delivery lease): a restart under the same consumer name `tests/integration/test_redis_streams_redelivery.py::test_a_restart_under_the_same_consumer_name_handles_what_was_left_pending` or another consumer of the group `tests/integration/test_redis_streams_redelivery.py::test_another_consumer_takes_entries_left_idle` handles it, a live consumer keeps its entries `tests/unit/test_redis_streams_redelivery.py::test_a_slow_live_consumer_keeps_its_entries`, and after `max_deliveries` (5) it is dead-lettered or logged, and acknowledged `tests/integration/test_redis_streams_redelivery.py::test_an_entry_over_max_deliveries_is_dead_lettered` ([choreography](choreography-options.md#redis-streams-redelivery)) | the engine's handler retries `tests/unit/test_choreography_retries.py::test_a_failing_handler_is_retried_three_times_by_default` |
| In-memory `EventBus` → participant | — process-local, nothing survives the process | — |

| Deduplication | Key and scope |
|---|---|
| A saga or choreographed transaction starts once | ✅ the saga id `tests/unit/core/test_saga_durability.py::TestSagaIdRunsOnce::test_a_second_run_is_refused_before_any_step`; the `correlation_id` `tests/unit/test_choreography_runs_once.py::test_a_second_begin_with_the_same_id_is_refused_before_publishing` |
| A step runs once across sagas | ✅ its `idempotency_key`, in the configured idempotency store `tests/unit/core/test_step_idempotency_keys.py::TestRunsOnce::test_a_second_saga_with_the_key_reuses_the_stored_result` |
| A choreographed participant handles an event once | ✅ `(tenant, participant, event_id)` in its state or the log's `saga_delivery` `tests/unit/core/test_saga_log.py::TestContract::test_deliveries_are_claimed_once_per_participant` |
| A choreographed participant does not act on a transaction that ended | ✅ `(tenant, participant, correlation_id)`: its state's end of the transaction, or its marker activity on the log. A business event after a compensation `tests/unit/test_choreography_compensation.py::TestLateEvents::test_a_business_event_after_compensation_is_not_acted_on` or a completion ([#816]) `tests/unit/test_choreography_after_completion.py::TestAfterCompletion::test_a_late_business_event_is_not_acted_on` is counted and its handler does not run, after a restart too `tests/unit/test_choreography_after_completion.py::TestAfterCompletion::test_it_still_holds_after_a_restart`. A redelivery is a duplicate first `tests/unit/test_choreography_after_completion.py::TestAfterCompletion::test_deduplication_comes_first`. ⚠️ An in-memory state is bounded by `max_tracked_transactions`: past it, the oldest transactions are forgotten `tests/unit/test_choreography_after_completion.py::TestLimits::test_the_tombstones_are_bounded_by_max_tracked_transactions` |
| A choreographed participant does not act on an event late for an event-time deadline | ✅ every participant judges it by the deadline the event carries ([#817]) `tests/unit/test_choreography_shared_deadlines.py::TestEveryParticipantJudges::test_a_late_event_is_refused_counted_and_observed`, whether `begin()`, the participant or the engine chose the policy ([#818]) `tests/unit/test_choreography_deadline_policy.py::TestPerTransaction::test_an_event_time_override_is_judged_by_every_participant`. A late completion leaves the participants' actions for the owner's compensation, and the transaction ends rolled back `tests/unit/test_choreography_lateness.py::TestEventTime::test_on_time_completion_arriving_beyond_the_lateness_compensates`; the compensation is published once across the owner's replicas `tests/unit/test_choreography_shared_deadlines.py::TestOwnerReplicas::test_the_compensation_is_published_once`. ⚠️ A participant holds a late completion's actions for `late_completion_hold` seconds, then forgets them `tests/unit/test_choreography_shared_deadlines.py::TestLateCompletion::test_with_no_compensation_it_settles_after_the_hold`; a processing-time deadline does not travel, and still races a completion |
| A choreographed handler that completes after its participant compensated is undone | ✅ ([#676]) the participant undoes the action at once and reports it in a second `choreography.compensated`, on every participant state `tests/unit/test_choreography_inflight.py::TestInFlightHandler::test_its_effect_is_undone_when_it_completes`, once per action: the check and the claim are one atomic step `tests/unit/test_choreography_inflight.py::TestLateUndoClaim::test_a_record_racing_the_compensation_is_undone_exactly_once`. A compensation that still raises is reported `failed` `tests/unit/test_choreography_inflight.py::TestInFlightHandler::test_a_compensation_that_fails_is_retried_reported_and_counted`. ⚠️ A pivot's action is kept, logged and counted `tests/unit/test_choreography_inflight.py::TestInFlightHandler::test_a_pivot_cannot_be_undone_it_is_logged_and_counted` |
| A consumer processes an event once | ✅ `(tenant, consumer, event_id)` in the saga log's `saga_delivery`. With `process_in_transaction` the handler's database writes commit with the claim `tests/integration/test_consumer_inbox_postgresql.py::test_a_failing_handler_rolls_back_its_row_and_the_claim`. See [the consumer inbox](../library/messaging/consumer-inbox.md) |

### Step idempotency keys

For a step declared with `@action(..., idempotency_key=...)`, a key runs once per tenant,
across sagas of any class:

| The key | What the step does |
|---|---|
| Is new | Runs, and stores its result with the key |
| Already completed | Does not run: the stored result goes into the context, and the saga goes on. If this saga fails later, the step is compensated |
| Is held by a run that did not finish the step | Fails with `StepInDoubtError`, without running |

See [one effect, one run](../library/first-saga-service.md#one-effect-one-run) for freeing a
key left in doubt.

## Crash recovery

| Situation | What happens |
|---|---|
| A step or handler fails | ✅ it is retried up to its limit `tests/unit/core/test_declarative_retries.py::test_a_step_is_attempted_max_retries_plus_one_times`, then the saga compensates; a compensation is retried too `tests/unit/core/test_orchestrated_bug_fixes.py::TestCompensationRetries::test_a_flaky_compensation_is_retried` |
| An orchestrated process dies while compensating | ✅ `resume_compensation(saga_id)` finishes from the stored state; compensations must be idempotent, because one may run again `tests/unit/core/test_statechart_phase3.py::TestResume::test_a_compensation_resumes_from_its_last_checkpoint` |
| Nobody resumes a saga whose process died | ✅ a `RecoveryWorker` takes it once its run lease expires, and resumes or compensates it; a live saga renews its lease and is never taken `tests/unit/core/test_recovery_worker.py::test_a_saga_whose_process_died_is_finished` |
| An orchestrated process dies during a step | ⚠️ the step is **in doubt**: its effect is unknown, so it is reported and never compensated automatically, with the step chart: it is stored as executing before its action runs `tests/unit/core/test_step_start_saved.py::TestWhatACrashLeaves::test_the_running_step_is_in_doubt`, and a parallel step that completed is still compensated `tests/unit/core/test_step_start_saved.py::TestWhatACrashLeaves::test_a_resumed_compensation_leaves_it_alone`. A step with an `idempotency_key` keeps the key in doubt until its effect is checked `tests/unit/core/test_step_idempotency_keys.py::TestInDoubt::test_a_cancelled_step_leaves_its_key_in_doubt` |
| An orchestrated process dies during a forward resume | ✅ after `SagaResumed`, `continue_resumed(saga_id)` goes on in a new process; a step that completed never runs again, before the first step `tests/unit/core/test_forward_resume_processes.py::TestCrashAfterTheDecision::test_before_the_first_step_a_restart_runs_each_pending_step_once` or later `tests/unit/core/test_forward_resume_processes.py::TestCrashDuringAStep::test_a_step_completed_before_the_crash_does_not_run_again`, across repeated crashes `tests/unit/core/test_forward_resume_processes.py::TestCrashDuringAStep::test_repeated_crashes_each_restart_goes_on`, and a second resume is refused `tests/unit/core/test_forward_resume_processes.py::TestCrashAfterTheDecision::test_a_second_resume_is_refused_and_runs_nothing`; on SQLite and PostgreSQL. A step whose key completed reuses its result `tests/unit/core/test_forward_resume_processes.py::TestIdempotencyKeysAcrossARestart::test_a_completed_key_reuses_its_result`. ⚠️ The step running at the crash runs again `tests/unit/core/test_forward_resume_processes.py::TestCrashDuringAStep::test_a_step_without_a_key_runs_again`, unless its `idempotency_key` fails it with `StepInDoubtError`, which its `@forward_recovery` handler decides on `tests/unit/core/test_forward_resume_processes.py::TestIdempotencyKeysAcrossARestart::test_a_key_in_doubt_goes_through_the_handler_and_stops_again`; keys live in `SagaConfig.storage` |
| A participant replica dies | ✅ any replica sharing the state store compensates what it did `tests/unit/test_choreography_state.py::TestAcrossProcesses::test_a_restarted_participant_compensates_earlier_actions`; a deadline claimed by a dead replica is retried after its lease `tests/unit/test_choreography_deadlines.py::TestReplicas::test_an_unfinished_claim_is_retried_after_the_lease`; an event-time deadline ([#749]) survives a restart `tests/unit/test_choreography_lateness.py::TestDurable::test_an_event_time_deadline_survives_a_restart`, a `begin(deadline_policy=...)` ([#818]) too `tests/unit/test_choreography_deadline_policy.py::TestDurable::test_a_restart_keeps_the_overrides_effect`, and an event-time deadline is claimed once `tests/unit/test_choreography_state.py::TestContract::test_event_time_deadlines_are_kept_and_claimed_once` |
| An orchestrated process dies after a transition, before any relay | ✅ with a `Publication`, the selected event's outbox row committed with the transition, so a worker started later publishes it `tests/integration/test_orchestration_outbox_postgresql.py::TestAtomicity::test_a_message_committed_with_its_transition_survives_a_crash`; with `OutboxSagaListener`, a crash between the transition and the listener's insert loses the message |
| A 2.x deployment upgraded to 3.0 | ✅ once `sagaz migrate unify` reported its check as passed, 3.0 finishes what the 2.x processes left: a `RecoveryWorker` compensates a run left executing `tests/unit/core/test_cutover_drill.py::TestTheDrill::test_a_recovery_worker_compensates_the_run_a_2x_process_left`, a stopped run is resumed or resolved `tests/unit/core/test_cutover_drill.py::TestTheDrill::test_the_stopped_runs_are_resumed_and_resolved`, and a participant compensates its 2.x actions `tests/unit/core/test_cutover_drill.py::TestTheDrill::test_a_3_0_participant_compensates_what_a_2x_participant_did`, a choreography stop left open is resumed with its deadline still suspended until then `tests/unit/core/test_unify_choreography.py::TestStops::test_3_0_resumes_the_open_stop_and_the_deadline_runs_again`, and an action 2.x already undid or returned is not undone again `tests/unit/core/test_unify_choreography.py::TestSettled::test_an_action_settled_under_2x_is_not_undone_again`; on PostgreSQL after an interrupted copy `tests/integration/test_cutover_drill_postgresql.py::test_backup_unify_interrupted_finish_with_3_0_restore_and_unify_again`. ⚠️ A 2.x process still writing after the copy is not followed `tests/unit/core/test_cutover_drill.py::TestMixedVersions::test_a_2x_update_to_a_copied_saga_is_not_carried_over`: the cutover stops the writers first ([Migrating to 3.0](../releases/migrating-to-3.0.md)) |
| The unified log cannot record a transition | ✅ the saga stops and compensates what ran; it never reports a success the log does not hold `tests/unit/core/test_unified_log_required_writes.py::TestDeclarativeUnified::test_a_failed_step_record_stops_and_compensates`. See [When a write fails](saga-log.md#when-a-write-fails) |

Process-local stores (memory, the in-memory `EventBus`, a tracker without storage)
lose everything with the process. SQLite survives a restart on the same host, but
replicas on other hosts cannot share it. Only PostgreSQL and Redis are shared between
hosts.

## Tenant isolation

| Backend | Mechanism | Enforced by |
|---|---|---|
| PostgreSQL | `tenant_id` column, row-level security on `app.tenant_id`, and explicit tenant filters | ✅ the database, for an ordinary role `tests/integration/test_saga_tenancy_postgresql.py::TestPostgreSQLSagaTenancy::test_row_level_security_enforces_isolation`. A superuser or a `BYPASSRLS` role bypasses RLS and keeps only the filters |
| Redis | keys under `sagaz:<tenant>:…` | ✅ the application `tests/unit/core/storage/backends/test_saga_tenancy_redis_unit.py::TestRedisSagaTenancyUnit::test_isolation_with_same_saga_id`; anyone with access to the Redis server can read every tenant's keys |
| SQLite | `tenant_id` column and filters | ✅ the application `tests/unit/core/storage/backends/test_saga_tenancy_sqlite.py::TestSQLiteSagaTenancy::test_isolation_with_same_saga_id` |
| In-memory | records partitioned by tenant | ✅ the application, in one process `tests/unit/core/storage/backends/test_saga_tenancy_memory.py::test_isolation_with_same_saga_id` |
| Outbox storage, every backend | events scoped to their tenant | ✅ `tests/unit/core/storage/backends/test_outbox_tenant_contract.py::TestReadsAreScoped::test_same_saga_id_is_isolated` |

Infrastructure that must see every tenant (the outbox worker, transfers, migrations,
analytics) runs in `system_scope()`. See [Multi-tenancy](../library/orchestration/multi-tenancy.md).

## Ordering

Events are ordered **within a transaction** by its sequence number, assigned when
they are written ✅ `tests/unit/core/test_saga_log.py::TestContract::test_sequences_are_per_transaction`.
Concurrent writers never share one ✅ `tests/integration/test_saga_log_postgresql.py::test_concurrent_writers_never_share_a_sequence`.
There is no order between transactions. Timestamps come from different machines' clocks
and are not a causal order: use the sequence, or `causation_id`. A deadline is measured
in processing time, unless a participant opts into event time. With event time, an event
concluded before the deadline still counts when it arrives within the allowed lateness ✅ `tests/unit/test_choreography_lateness.py::TestEventTime::test_on_time_completion_arriving_within_the_lateness_completes`
([time axes](time-axes.md#deadlines-and-allowed-lateness)). A publisher whose clock is
behind does not change a transaction's reported order ✅ `tests/unit/test_choreography_time_axes.py::TestClockSkew::test_a_publisher_clock_behind_keeps_the_causal_order`;
an event-time deadline trusts the publishers' clocks, so one ahead makes an on-time event
look late ⚠️ `tests/unit/test_choreography_time_axes.py::TestLatenessEndToEnd::test_a_publisher_clock_ahead_makes_an_on_time_event_look_late`
([clock skew](time-axes.md#clock-skew)).

One outbox worker, or one relay, publishes the events of a saga or choreographed
transaction in the order they were written, and different sagas concurrently
`tests/unit/core/outbox/test_worker_order.py::test_a_saga_in_order_and_sagas_concurrently`,
`tests/integration/test_outbox_order_postgresql.py::test_a_batch_is_claimed_and_published_in_the_order_written`.
An event that fails and will be retried holds the saga's later events of its batch
`tests/unit/core/outbox/test_worker_order.py::test_a_failed_event_holds_the_later_ones_of_its_saga`;
a dead-lettered one does not. ⚠️ Nothing orders two workers on one outbox, such as the
relays of several engines on one saga log: each claims events on its own, possibly of the
same transaction.

An orchestrated saga runs its steps in levels built from `depends_on`, and compensates
them in levels built from the same dependencies reversed. Within a level, steps start,
and their compensations start, in the order of `get_steps()`: the order of the
`add_step()` calls, or, for a class with decorated steps, the order the methods are
written in: a base class's steps first, an overridden step in its base's place, then the
subclass's new steps ✅ `tests/unit/core/test_decorated_source_order.py::test_an_override_keeps_its_position_and_a_new_step_comes_last`.
The order is the same in every process and every run, whatever
`PYTHONHASHSEED` is ✅ `tests/unit/core/execution/test_level_order.py::test_levels_do_not_depend_on_the_hash_seed`.
A compensation level follows that order, not the order in which the steps completed
✅ `tests/unit/core/execution/test_level_order.py::test_a_compensation_level_is_in_declaration_order_not_execution_order`.
⚠️ The steps of a level run concurrently: this is the order they start in, and the order of
what they write before their first `await`, not the order they finish in.

## Ordering per choreography bus

Within one transaction, the buses deliver events in the order they were published, under
these conditions:

| Bus | Ordering |
|---|---|
| Kafka | Per transaction. Events are keyed by correlation id, so a transaction's events share a partition. Events without one are keyed by type. |
| Redis Streams | Per stream: the whole topic is one ordered stream. |
| RabbitMQ | Delivered in queue order, but handled in that order only with one consumer per queue and `prefetch_count=1` (`SAGAZ_BUS_RABBITMQ_PREFETCH=1`). With the default prefetch of 100, up to 100 unacknowledged messages are handled concurrently, so a later event can finish before an earlier one. |
| In-memory | Nested and depth-first: an event published by a handler is delivered before the handler returns. |

There is no ordering between different transactions. Participants still handle a
`choreography.compensate` that overtakes a business event correctly (see
[Saga choreography](../library/choreography/failures.md#what-happens-when-a-handler-still-fails)).

## Where a guarantee is weaker

An optional setting or integration either keeps a guarantee, refuses the configuration,
or weakens it in a documented way:

| Setting or integration | Effect |
|---|---|
| `tolerate_persistence_errors=True` | weakens: a failed log write is logged and counted, and the saga goes on `tests/unit/core/test_unified_log_required_writes.py::TestDeclarativeUnified::test_tolerate_persistence_errors_keeps_going` |
| `OutboxSagaListener` | weaker: not atomic with the saga's state; it is not a durability boundary |
| `tolerate_persistence_errors=True` with a `Publication` | weakens: a transition the log could not record loses its message too, because both were in the failed write |
| A Redis saga log | keeps the log's atomicity; durability is the server's AOF setting `tests/integration/test_saga_log_redis.py::test_one_of_two_racing_status_changes_wins` |
| A caller's connection on the SQLite outbox | refused |
| A bus message that cannot be deserialized | weakens: logged and skipped, never retried |
| Fluss and Iceberg export | keeps: a projection of the log, not an authority; each event lands once per primary key |

## Observability

| Signal | Coverage |
|---|---|
| Logs | every component |
| Metrics | saga, outbox, inbox, DLQ and export metrics, with every metric an alert queries registered ✅ `tests/unit/observability/test_alert_metrics.py::test_every_queried_metric_is_registered`; stalled sagas (`sagaz_saga_stalled`, polled from storage) ✅ `tests/unit/observability/test_saga_stall.py::TestMonitor::test_a_poll_sets_both_gauges_per_name_and_status` and storage errors (`sagaz_storage_errors_total`) are in the [metrics reference](metrics.md) |
| Durable history | the unified saga log (the ADR-033 view reads it) |

## Keeping this current

Change this page in the pull request that changes a guarantee, and cite the test that
proves the new behavior. Issues expected to change it: [#544], [#569], [#628], [#632],
[#687].

[#544]: https://github.com/brunolnetto/sagaz/issues/544
[#569]: https://github.com/brunolnetto/sagaz/issues/569
[#628]: https://github.com/brunolnetto/sagaz/issues/628
[#632]: https://github.com/brunolnetto/sagaz/issues/632
[#676]: https://github.com/brunolnetto/sagaz/issues/676
[#687]: https://github.com/brunolnetto/sagaz/issues/687
[#749]: https://github.com/brunolnetto/sagaz/issues/749
[#816]: https://github.com/brunolnetto/sagaz/issues/816
[#817]: https://github.com/brunolnetto/sagaz/issues/817
[#818]: https://github.com/brunolnetto/sagaz/issues/818
