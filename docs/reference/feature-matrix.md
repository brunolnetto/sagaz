# Feature × Saga Mode Matrix

Which capability each saga mode has: orchestrated (a coordinator runs the steps) or
choreographed (participants react to events). Each cell is backed by a test
(`scripts/check_feature_matrix.py` fails if a cited test disappears). Gaps link to their
issue. What each configuration guarantees once it runs (atomicity, delivery,
deduplication, recovery, tenant isolation) is in [Execution guarantees](execution-guarantees.md).

> **Audited**: 2026-12-23 | **Version**: v2.12.0 | **Revision**: `9f6c7ee05208b91d2d4668dda5af173c5080b81c`

The audit is a person's review of each cell against that revision of `develop`: the
claim, the code and the cited test. A script can check that the cited tests exist and
that this header names the released version; it cannot check that a claim is true. See
[Keeping this current](#keeping-this-current).

## Modes

| Mode | What | Definition styles |
|---|---|---|
| **Orchestrated** | `sagaz.Saga`: a coordinator runs the steps and compensates them | declarative (`@action`/`@compensate`) and imperative (`add_step()`): same engine, same behavior |
| **Choreographed** | `sagaz.choreography`: participants react to events, no coordinator | declarative (`@on_event`/`@compensate`) and imperative (`on()`): same engine, same behavior |

Legend: ✅ supported · ⚠️ partial · ❌ missing · — does not apply to the mode.

## Execution and reliability

| Feature | Orchestrated | Choreographed |
|---|---|---|
| Step / handler definition | ✅ `tests/unit/core/test_decorators.py::TestSaga::test_collect_compensations` | ✅ `tests/unit/test_choreography.py::TestChoreographyEngine::test_duplicate_event_type_is_a_definition_error` |
| Dependencies and parallel steps | ✅ steps without `depends_on` run in parallel `tests/unit/core/test_decorators.py::TestSaga::test_run_parallel_execution` | — the event topology is the graph |
| Waiting for several results (join) | ✅ a step with several `depends_on` `tests/unit/core/test_decorators.py::TestSaga::test_a_step_waits_for_all_its_dependencies` | ✅ `@on_all({...}, within=)` `tests/unit/test_choreography_joins.py::TestOnce::test_it_runs_once_all_arrived_in_any_order` |
| Parallel failure strategy | ✅ `WAIT_ALL`, `FAIL_FAST`, `FAIL_FAST_WITH_GRACE` `tests/unit/core/test_parallel_failure_strategies.py::TestStrategies::test_fail_fast_cancels_the_steps_still_running` | — |
| Step retries | ✅ `tests/unit/core/test_declarative_retries.py::test_a_step_is_attempted_max_retries_plus_one_times` | ✅ `tests/unit/test_choreography_retries.py::test_a_failing_handler_is_retried_three_times_by_default` |
| Step timeouts | ✅ `tests/unit/core/test_declarative_retries.py::test_a_timed_out_attempt_is_retried` | ✅ `tests/unit/test_choreography_retries.py::test_each_attempt_has_its_timeout` |
| Step retry policy (permanent errors, `retry_after`, slow phase) | ✅ `@action(retry=RetryPolicy(...))` `tests/unit/core/test_step_retry_policy.py::test_a_permanent_error_is_not_retried` | ✅ `@on_event(retry=RetryPolicy(...))` `tests/unit/test_choreography_retry_policy.py::TestHandlerPolicy::test_a_permanent_error_is_not_retried` |
| Compensation order | ✅ reverse dependency levels `tests/unit/core/test_decorators.py::TestSagaAdvanced::test_compensation_order_respected` | — each participant undoes its own actions, newest first `tests/unit/test_choreography_compensation.py::TestCompensation::test_compensation_runs_newest_first` |
| Compensation retries | ✅ `tests/unit/core/test_orchestrated_bug_fixes.py::TestCompensationRetries::test_a_flaky_compensation_is_retried` | ✅ `tests/unit/test_choreography_retries.py::test_a_flaky_compensation_is_retried` |
| Compensating a step that started (`when="started"`) | ✅ `tests/unit/core/test_compensate_started.py::test_a_step_that_raised_is_undone_first` | ✅ `@compensate(when="started")` `tests/unit/test_choreography_retry_policy.py::TestStarted::test_a_handler_that_raised_is_undone` |
| Pivot / taint | ✅ `@action(pivot=True)` `tests/unit/core/test_pivot.py::TestPivotSagaIntegration::test_pivot_step_taints_ancestors`, `add_step(pivot=True)` `tests/unit/core/test_imperative_pivots.py::TestAddStepPivot::test_a_failure_after_an_imperative_pivot_is_partially_committed`; pivots in parallel branches warn `tests/unit/core/test_imperative_pivots.py::TestParallelPivots::test_pivots_in_parallel_branches_warn_once_naming_both` | ✅ `tests/unit/test_choreography_pivot.py::TestAFailureAfterThePivot::test_what_led_to_the_pivot_is_kept_and_what_followed_is_undone` |
| Forward recovery (`@forward_recovery`) | ✅ `tests/unit/core/test_forward_recovery.py::TestRetry::test_retry_runs_the_step_again_until_it_succeeds`, `add_step(forward_recovery=)` `tests/unit/core/test_imperative_pivots.py::TestAddStepPivot::test_a_plain_function_recovers_forward` | ✅ `@forward_recovery` and `on(recover=)` after a pivot: retry `tests/unit/test_choreography_recovery_handlers.py::TestRetry::test_a_retry_that_succeeds_recovers`, alternate `tests/unit/test_choreography_recovery_handlers.py::TestRetryWithAlternate::test_the_data_is_merged_over_the_event`, skip `tests/unit/test_choreography_recovery_handlers.py::TestSkip::test_it_emits_only_what_the_recovery_handler_emits`, a stop recorded `tests/unit/test_choreography_recovery_handlers.py::TestStop::test_it_records_a_stop_and_compensates_nothing` and its notice published `tests/unit/test_choreography_stop_notice.py::TestTheNotice::test_what_it_says` |
| Waiting for a person before a pivot (`before_pivot=True`, `compensate_stopped`) | ✅ stop `tests/unit/core/test_recovery_before_pivot.py::TestStopping::test_with_it_the_handler_stops_the_saga_without_compensating`, compensate `tests/unit/core/test_recovery_before_pivot.py::TestCompensate::test_compensates_the_completed_steps` | ❌ a stop needs a completed pivot; `choreography.compensate` undoes a stopped transaction |
| Outcome `partially_committed` (ended; [saga lifecycle](saga-lifecycle.md)) | ✅ recorded as `SagaPartiallyCommitted`, an ended log row, on memory, SQLite `tests/unit/core/test_pivot_lifecycle_transitions.py::TestRecordedTransitions::test_the_row_and_the_projection_reach_its_status` and PostgreSQL `tests/integration/test_pivot_lifecycle_upgrade_postgresql.py::TestTransitions::test_every_orchestrated_transition` | ✅ derived by the tracker, recorded as a `TransactionStatusChanged` entry `tests/unit/test_choreography_lifecycle_transitions.py::TestTransitions::test_the_facts_move_it_to_its_status` |
| Outcome `forward_recovery` (open: waits for a person) | ✅ recorded as `SagaStoppedForRecovery`, with no `CompensationStarted`; the log row keeps its context and no end `tests/unit/core/test_pivot_lifecycle_recording.py::TestStoppedForRecovery::test_recorded_open_with_no_compensation_started` | ✅ derived by the tracker from the stop notice, before a completion `tests/unit/test_choreography_lifecycle_transitions.py::TestTransitions::test_the_facts_move_it_to_its_status`; the transaction's deadline is suspended `tests/unit/test_choreography_stop_notice.py::TestTheDeadline::test_a_stop_suspends_it` |
| Resume or resolve a stopped saga (`resume_forward`, `pending_steps`, `resolve`, `continue_resumed`, `sagaz saga resume / resolve`) | ✅ the same run resumes `tests/unit/core/test_operator_recovery_api.py::TestResumeForward::test_runs_the_pending_steps_with_the_context_given`, or is resolved without running a step `tests/unit/core/test_operator_recovery_api.py::TestResolve::test_ends_the_saga_in_the_resolution`; of two operators one wins `tests/unit/core/test_operator_recovery_api.py::TestOneOperatorWins::test_a_resume_and_a_resolution_at_once`; CLI `tests/unit/cli/test_cli_saga_recovery.py::test_resolve`; a resumed run killed mid-way goes on in a new process `tests/unit/core/test_forward_resume_processes.py::TestCrashAfterTheDecision::test_before_the_first_step_a_restart_runs_each_pending_step_once` | ✅ the stopped participant runs its handler again `tests/unit/test_choreography_resume_resolve.py::TestResume::test_the_handler_runs_again_with_the_data_given`, or ends the transaction `tests/unit/test_choreography_resume_resolve.py::TestResolve::test_it_ends_the_transaction_without_running_anything`; one answer wins `tests/unit/test_choreography_resume_resolve.py::TestOneWins::test_concurrent_resumes_and_a_resolution`; operator API `tests/unit/test_choreography_operator_api.py::TestResume::test_it_returns_the_fact_and_the_transaction_completes`; CLI `tests/unit/cli/test_cli_choreography_recovery.py::TestResume::test_the_handler_runs_again` |
| Failure contract | ✅ raises `SagaFailedError` `tests/unit/core/test_failure_contract.py::TestSagaFailedError::test_a_rolled_back_saga` | ⚠️ outcome only through the tracker `tests/unit/test_choreography_compensation.py::TestCompensation::test_a_failing_participant_triggers_compensation_of_the_others` |
| State persistence | ✅ every transition, in the saga log `tests/unit/core/test_unified_log_required_writes.py::TestDeclarativeUnified::test_a_failed_step_record_stops_and_compensates` | ✅ participant state `tests/unit/test_choreography_state.py::TestAcrossProcesses::test_a_restarted_participant_compensates_earlier_actions` |
| A saga id runs once | ✅ `tests/unit/core/test_saga_durability.py::TestSagaIdRunsOnce::test_a_second_run_is_refused_before_any_step` | ✅ a given `correlation_id` `tests/unit/test_choreography_runs_once.py::test_a_second_begin_with_the_same_id_is_refused_before_publishing` |
| Idempotency per step / delivery | ✅ `idempotency_key=` per step, across sagas `tests/unit/core/test_step_idempotency_keys.py::TestRunsOnce::test_a_second_saga_with_the_key_reuses_the_stored_result` | ✅ per `event_id` `tests/unit/test_choreography_compensation.py::TestIdempotency::test_redelivered_events_are_handled_once` |
| Whole-transaction deadline | ✅ `run(deadline=)` `tests/unit/core/test_saga_deadline.py::TestExpiry::test_past_the_deadline_the_saga_is_cancelled_compensated_and_fails` | ✅ processing time `tests/unit/test_choreography_deadlines.py::TestExpiry::test_an_expired_deadline_compensates_once`; event time with allowed lateness ([#749]) `tests/unit/test_choreography_lateness.py::TestEventTime::test_on_time_completion_arriving_within_the_lateness_completes` |
| Definition checks | ⚠️ cycles, unknown dependencies, duplicate steps; an inventory lists the invalid values still accepted ([#660]) `tests/unit/core/test_failure_contract.py::TestDefinitionErrors::test_a_cycle_shows_its_path`, `tests/unit/permissiveness/test_inventory.py` | ⚠️ duplicate handlers and names, mixed styles; the same inventory ([#660]) `tests/unit/test_choreography_imperative.py::test_two_handlers_for_one_event_type_are_a_definition_error` |
| Dry run / `sagaz validate` | ✅ `tests/unit/cli/test_dry_run.py::TestValidationMode::test_validate_detects_cycles` | ❌ |
| Compensation resume | ✅ `tests/unit/core/test_statechart_phase3.py::TestResume::test_a_compensation_resumes_from_its_last_checkpoint` | ✅ `tests/unit/test_choreography_state.py::TestAcrossProcesses::test_a_restarted_participant_compensates_earlier_actions` |
| StateChart | ✅ step chart with pivot/taint states `tests/unit/core/test_statechart_phase3.py::TestDeclarative::test_a_pivot_taints_its_ancestors` | — a status projection, not a chart |
| Snapshots, replay, time travel | ✅ `tests/unit/core/test_saga_snapshot_replay.py::TestRunFromSnapshot::test_completed_steps_are_adopted_and_the_rest_run` | ❌ |
| Versioning | ✅ `tests/unit/versioning/test_schema_and_persistence.py::TestSagaVersionedMixin::test_run_options_reach_saga_run` | ❌ |
| Sync (`def`) steps / handlers | ✅ `tests/unit/core/test_failure_contract.py::TestRunInputs::test_sync_steps_and_compensations_work` | ✅ `tests/unit/test_choreography_compensation.py::TestCompensation::test_sync_handlers_and_compensations_work` |
| Step hooks (`on_enter`, …) | ✅ `tests/unit/core/test_orchestrated_bug_fixes.py::TestOnExit::test_on_exit_runs_after_success_and_failure` | — a handler is the hook |

## Integration and operations

| Feature | Orchestrated | Choreographed |
|---|---|---|
| Event sourcing | ✅ every saga, on the saga log `tests/unit/core/test_event_sourcing.py::TestRemovedInThree::test_every_saga_records_on_the_saga_log`; a saga that fails after a pivot is recorded with its own event ([#673]) `tests/unit/core/test_pivot_lifecycle_projection.py::TestRecordedRuns::test_partially_committed_is_ended_with_what_stays_done` | — its history is the tracker or the log |
| Unified saga log | ✅ `tests/unit/core/test_unified_orchestration.py::TestDeclarative::test_completed` | ✅ `tests/unit/test_choreography_unified.py::TestFlows::test_a_completed_order` |
| A failed log write stops the saga | ✅ compensates what ran `tests/unit/core/test_unified_log_required_writes.py::TestDeclarativeUnified::test_a_failed_step_record_stops_and_compensates` | ✅ the handler fails `tests/unit/test_choreography_unified.py::TestAtomicity::test_a_failed_write_records_neither_state_nor_event` |
| Durable tracker statuses (a tracker service with a saga log of its own) | — the saga log is the record | ✅ `records_events=True`: the tracker records what it observes, the same statuses as in memory `tests/unit/test_choreography_tracker_own_log.py::TestParity::test_random_scenarios`, across a restart `tests/unit/test_choreography_tracker_own_log.py::TestRestart::test_a_new_tracker_on_the_same_file_goes_on`, each event once with two trackers `tests/unit/test_choreography_tracker_own_log.py::TestTwoTrackers::test_concurrent_trackers_write_each_event_once`, on PostgreSQL and Redis `tests/integration/test_choreography_tracker_own_log_backends.py` |
| Log export (Fluss, Iceberg, CDC) | ✅ `tests/unit/test_fluss_export.py::TestExport::test_every_event_once` | ✅ `tests/unit/analytics/test_unified_analytics.py::TestUnifiedSource::test_one_summary_for_both_coordination_styles` |
| Transactional outbox | ✅ unified layout: the events a `Publication` selects, atomic on the log `tests/unit/core/test_orchestration_publication.py::TestAtomicity::test_a_failed_write_commits_neither_the_transition_nor_its_message`; `OutboxSagaListener` is not atomic | ✅ atomic on the log `tests/unit/test_choreography_unified.py::TestAtomicity::test_a_failed_write_records_neither_state_nor_event` |
| Consumer inbox | ✅ deduplicates in the saga log's `saga_delivery` (memory, SQLite, PostgreSQL, Redis) `tests/unit/core/outbox/test_consumer_inbox_transactions.py::TestProcessIdempotent::test_a_failed_handler_is_retried_on_redelivery`; on PostgreSQL the claim commits with the handler's writes `tests/unit/core/outbox/test_consumer_inbox_transactions.py::TestProcessInTransaction::test_a_failed_handler_leaves_no_claim_and_runs_again` | ✅ same `ConsumerInbox` (consumer side, either mode) `tests/unit/core/outbox/test_consumer_inbox_transactions.py::TestProcessInTransaction::test_a_committed_event_is_a_duplicate` |
| Schema registry | ✅ outbox brokers `tests/unit/test_schema_registry.py::TestOutbox::test_a_broker_publishes_registry_encoded_envelopes` | ✅ Kafka, RabbitMQ and Redis Streams buses `tests/unit/test_bus_serializers.py::TestRedisStreams::test_with_a_serializer_one_field_holds_the_envelope` |
| Tenancy: scope | ✅ `tests/unit/core/tenant/test_tenant_execution.py::TestSagaRunAsTenant::test_steps_run_in_the_tenant_scope_and_context_names_it` | ✅ checked against the registry `tests/unit/test_choreography_tenancy.py::TestDeliveries::test_an_unknown_tenant_is_refused_and_compensated` |
| Tenancy: quotas, registry | ✅ `tests/unit/core/tenant/test_tenant_execution.py::TestQuotasDuringExecution::test_concurrent_sagas_beyond_the_quota_are_refused` | ✅ a delivery waits for a slot `tests/unit/test_choreography_tenancy.py::TestDeliveries::test_a_delivery_over_the_quota_waits_for_a_slot` |
| Multi-region steps | ✅ `tests/unit/core/test_regions.py::TestSagas::test_a_step_runs_in_its_region` | — a participant runs where it is deployed |
| Listeners (logging, metrics, custom) | ✅ `tests/unit/test_small_dx_fixes.py::test_extra_listeners_join_the_configured_ones` | ✅ steps per participant, sagas once per transaction (tracker) `tests/unit/test_choreography_observability.py::TestTransactionListeners::test_a_rolled_back_transaction_fails_once_with_the_reported_reason` |
| Prometheus metrics | ✅ `tests/unit/test_small_dx_fixes.py::test_two_prometheus_metrics_in_their_own_registries` | ✅ built in `tests/unit/test_choreography_compensation.py::TestCompensation::test_a_failing_participant_triggers_compensation_of_the_others`; arrival delay per hop ([#750]) `tests/unit/test_choreography_time_axes.py::TestArrivalDelayMetric::test_each_handled_delivery_observes_its_delay` |
| OpenTelemetry tracing | ✅ `tests/unit/core/test_orchestrated_bug_fixes.py::TestTracingStatus::test_failed_compensation_is_traced` | ✅ one trace per transaction `tests/unit/test_choreography_observability.py::TestTracing::test_a_transaction_is_one_trace` |
| Analytics pipeline | ✅ `tests/unit/analytics/test_log_pipeline.py`; `partially_committed` and `forward_recovery` counted, the embedded summary equal to the Iceberg and Flink SQL ones `tests/unit/analytics/test_pivot_lifecycle_parity.py::TestAnUpgradedLog::test_every_engine_gives_the_same_summary` | ✅ `tests/unit/analytics/test_choreography_analytics.py::TestPipeline::test_summary_per_flow`; `partially_committed` counted `tests/unit/analytics/test_pivot_outcomes_analytics.py::TestEmbedded::test_the_choreography_summary_counts_a_partial_commit` |
| Mermaid diagram | ✅ `tests/unit/core/test_mermaid.py` | ✅ from declared `emits=` `tests/unit/test_choreography_diagram.py::TestTheGraph::test_events_flow_through_the_participants_that_handle_and_emit_them` |
| Gradio monitor | ✅ `tests/unit/visualization/test_gradio_monitor.py` | ✅ causation graph `tests/unit/visualization/test_gradio_monitor.py` |
| `sagaz saga show` | ✅ `tests/unit/test_small_dx_fixes.py::test_saga_show` | — `sagaz choreography status` shows a transaction |
| `sagaz saga list`, `sagaz choreography list` (by status, per tenant) | ✅ saga log `tests/unit/cli/test_cli_saga_list.py::TestWaitingSagas::test_partially_committed_with_the_failed_step` | ✅ unified log `tests/unit/cli/test_cli_choreography_list.py::test_partially_committed_with_the_failed_participant` |
| `sagaz event-log` | ✅ `tests/unit/cli/test_cli_event_log.py::test_timeline` | ✅ `tests/unit/test_choreography_unified.py::test_event_log_reads_a_choreographed_transaction`; also `sagaz choreography status` |
| Triggers and web framework helpers | ✅ `tests/unit/core/triggers/test_triggers.py` | — `@on_event` and `begin()` are its triggers |
| Storage for its state | the saga log: memory, SQLite, PostgreSQL, Redis `tests/unit/core/test_saga_durability.py` | memory, or the saga log (SQLite, PostgreSQL, Redis); 3.0 refuses the SQLite and PostgreSQL participant states `tests/unit/test_choreography_state.py::TestFactory::test_a_classic_state_url_points_at_the_saga_log` |

## Saga log backends and the 3.0 migration

3.0 keeps a saga's state only in the saga log ([ADR-041](../architecture/adr/adr-041-unified-saga-log.md));
the classic layout is refused at configuration time
`tests/unit/core/test_unified_orchestration.py::TestSettings::test_layouts`.
`sagaz migrate unify` copies a 2.x database into the log; the
[3.0 migration guide](../releases/migrating-to-3.0.md) is the runbook.

| Backend | Saga log (one contract) | `sagaz migrate unify` from it |
|---|---|---|
| memory | ✅ `tests/unit/core/test_saga_log.py::TestContract::test_a_transaction_its_events_and_activities` (also SQLite, Redis on fakeredis, encrypted) | ✅ rows in memory, consumer inboxes per tenant `tests/unit/core/test_saga_log_migration.py::test_consumer_inbox_rows_keep_their_tenant` |
| SQLite | ✅ same contract; a 2.6.0 log file opens and takes new rows `tests/unit/core/test_pivot_lifecycle_old_rows.py::TestASqliteFileFrom260::test_it_opens_reads_its_old_rows_and_takes_new_ones` | ✅ every 2.x table, then 3.0 reads and finishes the runs (drill) `tests/unit/core/test_cutover_drill.py::TestTheDrill::test_a_recovery_worker_compensates_the_run_a_2x_process_left`; in batches `tests/unit/core/test_saga_log_migration_batches.py::test_one_row_per_batch_copies_what_the_default_does` |
| PostgreSQL | ✅ `tests/integration/test_saga_log_postgresql.py::test_concurrent_writers_never_share_a_sequence` (and the shared contract) | ✅ backup, an interrupted copy run again, 3.0 finishing the runs, restore and copy again `tests/integration/test_cutover_drill_postgresql.py::test_backup_unify_interrupted_finish_with_3_0_restore_and_unify_again` |
| Redis | ✅ `tests/integration/test_saga_log_redis.py::test_one_of_two_racing_status_changes_wins` | ✅ classic Redis records `tests/integration/test_saga_log_redis.py::test_unify_copies_classic_redis_sagas_into_the_log` |

| Migration property | Status |
|---|---|
| Running it again copies nothing twice | ✅ `tests/unit/core/test_saga_log_migration.py::test_unify_copies_every_old_table_once` |
| A run that stopped part way is finished by running it again | ✅ `tests/unit/core/test_saga_log_migration_batches.py::test_a_run_that_stopped_part_way_is_finished_by_running_it_again` |
| The check names what is missing; the command exits 1 | ✅ `tests/unit/core/test_saga_log_migration_batches.py::test_the_check_names_what_is_missing`, `tests/unit/core/test_saga_log_migration_batches.py::test_the_cli_exits_1_when_the_copy_is_incomplete` |
| History reads after the copy (`saga show/list`, projections, tracker status) | ✅ `tests/unit/core/test_cutover_drill.py::TestTheDrill::test_3_0_reads_the_history` |
| Runs a 2.x process left stopped or waiting are resumed, resolved or compensated by 3.0 | ✅ `tests/unit/core/test_cutover_drill.py::TestTheDrill::test_the_stopped_runs_are_resumed_and_resolved`, `tests/unit/core/test_cutover_drill.py::TestTheDrill::test_a_3_0_participant_compensates_what_a_2x_participant_did` |
| Restoring the backup and copying again gives the same log | ✅ `tests/unit/core/test_cutover_drill.py::TestTheDrill::test_restore_the_backup_and_migrate_again` |
| 2.x writes after the copy | ⚠️ a new saga is reported missing until `unify` runs again `tests/unit/core/test_cutover_drill.py::TestMixedVersions::test_a_saga_a_2x_process_starts_after_the_copy_is_missing_until_a_rerun`; a change to a copied saga is not carried over, and the check does not see it `tests/unit/core/test_cutover_drill.py::TestMixedVersions::test_a_2x_update_to_a_copied_saga_is_not_carried_over`. Stop the writers first |
| Choreography stops waiting for a person (`choreography_stops`), suspended deadlines | ✅ open and answered stops and the suspended deadline are copied `tests/unit/core/test_unify_choreography.py::TestStops::test_open_and_answered_stops_and_the_suspended_deadline_are_copied`; 3.0 resumes the open stop and the deadline runs again `tests/unit/core/test_unify_choreography.py::TestStops::test_3_0_resumes_the_open_stop_and_the_deadline_runs_again`; on PostgreSQL `tests/integration/test_cutover_drill_postgresql.py::test_stops_are_copied_and_resumed_by_3_0_and_a_rerun_keeps_the_answer` |
| Settled actions (`choreography_settled`) are not undone again | ✅ `tests/unit/core/test_unify_choreography.py::TestSettled::test_an_action_settled_under_2x_is_not_undone_again` |
| Running it again after 3.0 wrote keeps what 3.0 wrote | ✅ a deadline 3.0 ended is not put back `tests/unit/core/test_unify_choreography.py::TestARerunAfter3Wrote::test_a_deadline_3_0_ended_is_not_put_back`; a stop and deadline 3.0 resumed are kept `tests/unit/core/test_unify_choreography.py::TestARerunAfter3Wrote::test_a_stop_and_its_deadline_3_0_resumed_are_kept`; on PostgreSQL `tests/integration/test_cutover_drill_postgresql.py::test_backup_unify_interrupted_finish_with_3_0_restore_and_unify_again` |

## Classic engine (removed in 3.0)

`sagaz.core.saga.Saga` (`await add_step()`, `execute() -> SagaResult`), the imperative
engine that came before `sagaz.Saga`, was deprecated in 2.6.0 and is removed in 3.0, with
`SagaOrchestrator.execute_saga` ([#544]). `sagaz.Saga` has everything it had:
[Migrating from the classic Saga](../releases/migrating-from-the-classic-saga.md) maps one
to the other (`tests/unit/core/test_one_public_saga.py::test_the_classic_saga_package_is_gone`).

## Intrinsic to a mode, or a gap

Intrinsic (each mode keeps its own):

- **Choreography** dedups deliveries by `event_id` and watches a whole-transaction
  deadline, because nothing coordinates the transaction. It has no global compensation
  order: each participant undoes its own actions.
- **Orchestration** routes steps to regions and has step hooks: a participant already
  runs where it is deployed, and its handler is the hook.

Gaps, with their issue: see the ❌/⚠️ cells. v2.6.0 ("Mode Parity") closed the parity
gaps of the first audit but one, forward recovery for a choreography, which v2.7.0 closes.
The bugs the first audit found (#549–#559) were fixed in v2.4.0.

## Inconsistencies across modes

| Topic | Orchestrated | Choreographed | Issue |
|---|---|---|---|
| Step timeout default | `SagaConfig.default_timeout` (60 s) | `ChoreographyEngine(default_timeout=)` (60 s) | [#544] |
| Compensation signature | `undo(ctx)` | `undo(event)` | [#572] |
| `compensation_errors` | dict | — | [#572] |
| Status of an undone saga | `rolled_back` | `rolled_back` (`compensated` before 2.6.0, still read) | [#572] |
| Tenant entry point | `run(tenant=)` | `begin(tenant=)` (the pre-2.6.0 names are removed in 3.0) | [#572] |
| Metric prefixes | `sagaz_saga_*`, `sagaz_outbox_*`, `sagaz_inbox_*` (the pre-2.6.0 names are removed in 3.0) | `sagaz_choreography_*` | [#572] |

## Other axes

The mode is one axis; these also change what a feature guarantees:

- **Storage backend.** Every backend keeps the same saga log contract (above). A saga id
  runs once across processes only with a shared log (the default in-memory log is per
  process).
- **Broker × role** (outbox broker, choreography bus, region transport). Serializers and
  redelivery differ by broker.
- **Delivery semantics** per publish path (at most once, at least once, atomic).
- **Crash recovery point.** What survives a crash mid-step, mid-level or mid-compensation,
  and what resumes it.

## Keeping this current

Cite a test for every ✅ and ⚠️ cell. `python scripts/check_feature_matrix.py` fails
when a cited test file, class or function no longer exists, and runs in CI.

**After a release, or a change of what a mode can do,** refresh the audit:

1. Read each row you touched (after a release, every row) against the code: is the cell
   still true, and does the cited test still show it? Run the cited tests.
2. Update the header: the date, the released version (`project.version` in
   `pyproject.toml`) and the revision you read, as `git rev-parse HEAD` gives it.
3. Update the [roadmap](../releases/roadmap.md) and the [release plan](https://github.com/brunolnetto/sagaz/blob/develop/project/planning/release-plan.md)
   in the same pull request: the latest release, what is in development, what comes next.
4. Run `python scripts/check_release_docs.py`. It checks that the three documents name
   the same released version as `pyproject.toml` and that the header's revision is a full
   commit id. It does not check that a claim is true: that is step 1.

[#544]: https://github.com/brunolnetto/sagaz/issues/544
[#560]: https://github.com/brunolnetto/sagaz/issues/560
[#561]: https://github.com/brunolnetto/sagaz/issues/561
[#562]: https://github.com/brunolnetto/sagaz/issues/562
[#563]: https://github.com/brunolnetto/sagaz/issues/563
[#564]: https://github.com/brunolnetto/sagaz/issues/564
[#565]: https://github.com/brunolnetto/sagaz/issues/565
[#566]: https://github.com/brunolnetto/sagaz/issues/566
[#567]: https://github.com/brunolnetto/sagaz/issues/567
[#568]: https://github.com/brunolnetto/sagaz/issues/568
[#569]: https://github.com/brunolnetto/sagaz/issues/569
[#570]: https://github.com/brunolnetto/sagaz/issues/570
[#571]: https://github.com/brunolnetto/sagaz/issues/571
[#572]: https://github.com/brunolnetto/sagaz/issues/572
[#660]: https://github.com/brunolnetto/sagaz/issues/660
[#665]: https://github.com/brunolnetto/sagaz/issues/665
[#673]: https://github.com/brunolnetto/sagaz/issues/673
[#906]: https://github.com/brunolnetto/sagaz/issues/906
[#907]: https://github.com/brunolnetto/sagaz/issues/907
[#749]: https://github.com/brunolnetto/sagaz/issues/749
[#750]: https://github.com/brunolnetto/sagaz/issues/750
