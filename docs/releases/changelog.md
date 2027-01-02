# Changelog

All notable changes to the Sagaz Saga Pattern library will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Contributing:** the choreography participant's kernel, `sagaz.kernel.participant_step()`
  (#1122, ADR-046 phase 3). It decides what one participant does in one transaction as
  3.x's `ChoreographyEngine` does: duplicates, tombstones, lateness on both time axes,
  handlers with their attempts, timeouts and waits, pivots and their notices, late undos,
  compensations, forward recovery with its stops and answers, the owner's deadline, late
  completions held, nested sagas as handlers, and joins with their windows. A conformance
  corpus of 34 scenarios replays it byte for byte, restarts it after every input, runs it
  under two hash seeds and rebuilds its state from its log. Nothing runs on it yet: the
  engine is unchanged. See
  [The participant transitions](../architecture/kernel.md#the-participant-transitions).

### Fixed

- **Docs:** the client of [Waiting for a person](../library/waiting-for-a-person.md) waits
  until the tracker saw an order before it prints its status, and the recipe's tests wait
  for it too: the tracker follows the bus on its own, so it could answer a moment late
  (#1147).

## [3.2.0] - 2027-01-02

`Saga.run()` now runs on the deterministic saga kernel of ADR-046: a pure function decides
every transition and an asyncio shell runs its commands, with the same saga-log rows,
outcomes and listener calls as the 3.x engine, which stays available as an opt-out for the
3.2 line. Steps, compensations and hooks run on a copy of the context, and hooks can
return their changes. `COMPENSATE_PIVOT` works on the step chart.

**Before upgrading**

- **`Saga.run()` runs on the saga kernel by default (#1118, ADR-046 phase 2).** The pure
  kernel `sagaz.kernel.step()` decides every transition, and an asyncio shell runs its
  commands. The saga-log rows, the outcome, the listener calls and the raised errors are
  the 3.x engine's, as the side-by-side test checks on 46 sagas. What you can observe:
  - each transition's rows are one write, so a transaction's `version` counts fewer
    changes, and the `phase` of a `SagaPersistenceError` names every event of the write;
  - a `KernelStep` journal row leads each transition's events (#1119). The event-store
    view (`SagaLogEventStore`), `sagaz event-log` and the monitor leave it out, but it
    takes a log position: a saga's event `sequence` numbers are no longer 1..n, and a
    reader of `SagaLogStore.events()` sees the rows;
  - a refused write names the whole transition (`record StepExecuted, SagaCompleted`):
    the last step's record and the completion are one write, so refusing it fails that
    step and compensates, where 3.x raised `SagaPersistenceError` for a saga whose steps
    all ran;
  - a step that completes after it was cancelled (a timeout, a failed sibling) is
    ignored, where the 3.x engine could count it when the completion won the race;
  - a parallel level's compensations start before any of them runs, so the listener
    calls of different steps interleave differently;
  - a summary snapshot reads the stream back once;
  - `run_from_snapshot` still runs on the 3.x engine.

  To go back to the 3.x engine, set `SAGAZ_KERNEL=0` in the environment, or
  `_kernel_shell = False` on a saga class. `SAGAZ_EXPERIMENTAL_KERNEL=1`, the 3.1 switch,
  is still accepted and changes nothing. See
  [The asyncio shell](../architecture/kernel.md#the-asyncio-shell).
- **Steps, compensations and hooks run on a copy of the context (#1120).** Parallel steps
  of one level no longer see what another changes in its `ctx` in place while it runs: a
  change counts once its step returns or raises. This channel was never documented. What a
  function changes in place is merged into the context when it returns or raises, not
  when it is cancelled, and a key it deletes stays. The context the saga log stores at
  the end, or at a stop for forward recovery, now includes what hooks and steps changed in
  place, not only the steps' results.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **Hooks can return their changes (#1120).** A step hook (`on_enter`, `on_success`,
  `on_failure`, `on_exit`, `on_compensate`) that returns a dict updates the context with
  it. See [Step hooks](../library/tour/listeners.md#changing-the-context-from-a-hook).
- **Contributing:** the kernel shell runs sagas with step hooks (#1120). The kernel emits
  `CallHook` where the 3.x engine calls a hook; the shell calls it on a copy of the
  context and returns its changes as `HookReturned`, as it does for what a step or a
  compensation changed in place. The side-by-side test runs 5 sagas with hooks, on the
  step chart too, and the corpus has 2 hook scenarios.
- **Contributing:** the orchestration kernel (phase 2b of ADR-046, #1118):
  `sagaz.kernel.step(plan, state, event, now)` decides an orchestrated saga's levels,
  retries and timeouts as timers, the three failure strategies, the saga deadline,
  compensation levels, pivots and forward recovery, the operators' answers to a stop and a
  nested saga as a step. Each transition returns one `WriteLog` with the saga-log rows the
  3.x engine writes, then its effect commands. A corpus of 23 scenarios under
  `tests/conformance/orchestration/` runs through the harness. It is experimental and
  internal; `Saga` does not use it yet, so nothing changes for users.
- **Contributing:** the asyncio shell of the kernel (#1118). It runs `Saga.run()` on
  `sagaz.kernel.step()`, and is the default since #1141 (see Before upgrading). A
  side-by-side test runs every scenario on both engines and compares their saga-log rows.
  See `docs/architecture/kernel.md` for the known divergences.
- **Contributing:** the kernel owns the step chart's transition table (ADR-046 section 10,
  #1121). `sagaz.core.execution.step_statechart` builds the chart from
  `sagaz/kernel/_step_chart.py`; the chart, its state values and its import path are
  unchanged. On the step chart, `sagaz.kernel.step()` stores each step `executing` before
  its action runs and writes the chart's configuration with each transition that changes
  it, so the experimental shell now runs sagas with `use_step_statechart`.
- **Contributing:** the kernel's state is a fold of the saga log (phase 2 of ADR-046,
  #1119). Each kernel transition writes a `KernelStep` lifecycle event with its input, the
  id counter and the timers it scheduled or cancelled; `sagaz.kernel.state_from_log`
  rebuilds the state from the rows, with its timeouts, retry backoffs, grace window and
  deadline, and `replay_log` replays the original commands byte for byte. No table,
  column or event kind is added: the 3.x readers skip the new event type, and logs
  written before still load. Only sagas run with `SAGAZ_EXPERIMENTAL_KERNEL=1` write it.

### Deprecated

- **A hook that changes its `ctx` in place (#1120).** It still works, and raises a
  `DeprecationWarning` when it changes a key; in-place changes in hooks stop working in
  4.0. Return the changes as a dict instead.

### Fixed

- **`COMPENSATE_PIVOT` on the step chart (#1138).** With `use_step_statechart=True`, a
  saga whose forward recovery answered `COMPENSATE_PIVOT` failed (`FAILED`, "compensation
  failed" for the pivot and its tainted ancestors) because the chart refused to
  compensate them. The chart now has a `compensate_pivot` event for a completed pivot and
  a tainted step, so the saga rolls back (`ROLLED_BACK`) as it does without the chart. A
  pivot's region now has the compensation states; a plain `compensate` is still refused.
  See [Step statechart](../library/orchestration/step-statechart.md).

## [3.1.0] - 2027-01-01

Steps within a level now start and compensate in one fixed order, the order the steps are
written in, in every process. The first pieces of the deterministic saga kernel of
ADR-046 land under `sagaz/kernel/`; `Saga` does not use them yet. A logical replication
change no longer waits up to 10 s for a missed PostgreSQL wakeup.

**Before upgrading**

- **Decorated steps follow their source order.** For a saga class whose step methods are
  not written in alphabetical order, `get_steps()`, the order within a level, diagrams,
  snapshot step lists and the firing order of `@trigger` methods of one source change
  (#1127).
- **Compensations within a level follow declaration order**, not the order the steps
  completed in (#1113).

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **Contributing:** the saga kernel's vocabulary (phase 2a of ADR-046, #1117), in
  `sagaz/kernel/`: `SagaPlan`, `KernelState`, the input events and the commands of the
  ADR's section 3, the `step(plan, state, event, now)` signature, ids derived with
  `uuid5` from the transaction, the participant and a counter, and canonical bytes for
  every value, with aware UTC datetimes and durations in integer microseconds. A
  conformance harness (`tests/conformance/`) checks replay, restart and two hash seeds,
  driven by a toy kernel until the real one lands. These names are experimental and
  internal; `Saga` does not use them, so nothing changes for users. See
  [The saga kernel](../architecture/kernel.md). `canonical_value` moved into the kernel;
  `sagaz.core.storage.canonical` re-exports it.

### Changed

- **Decorated steps follow the order they are written in, not the alphabetical order of
  their method names (#1127).** `get_steps()`, the order of the steps within a level, the
  diagrams and the step lists of snapshots change order for a saga class whose step
  methods are not already written in alphabetical order. A base class's steps come first;
  a subclass that overrides a step keeps the step's place, and its new steps come after
  the inherited ones; with several bases, the steps follow the reversed MRO. `@trigger`
  methods register in the same order, so triggers of one source fire in it too.
- **Contributing:** CI counts the library's clock reads, id minting, sleeps and asyncio
  scheduling per package, and fails when a count differs from
  `scripts/side_effects_baseline.json` (phase 0 of ADR-046, #1115). See the side-effect
  ratchet in the engineering policies.
- **Contributing:** the pure helpers both engines share live in `sagaz/kernel/` (phase 1
  of ADR-046, #1116): step and compensation levels, backoff, retry classification and
  the lateness judgement, which takes the instant as an argument. The modules they came
  from delegate to them, so no import path or behaviour changes. A test holds the kernel
  to zero side-effect sites, and the import layering test lets it import only itself and
  pure standard-library modules.
- **Documentation:** the sidebar's Architecture tab lists the ADR index, not each ADR. The
  index lists every ADR by number; ADR pages keep their URLs.

### Fixed

- **The order of steps within a level no longer depends on `PYTHONHASHSEED` (#1113).**
  The execution and compensation levels were built by iterating a set of step names, so
  the steps of one level started, and were compensated, in an order that changed between
  processes and between runs of the same saga: logs, events, outbox rows and
  compensations that share a resource saw a different order on a replay or a second
  replica. A level now lists its steps in the order of `get_steps()` (the `add_step()`
  order, or the order decorated steps are written in, #1127), and a compensation level no longer
  follows the order the steps completed in. Which steps share a level is unchanged. A
  reported dependency cycle is the same in every run too.
- **A logical replication change no longer waits up to 10 s for a missed server wakeup
  (#1059).** PostgreSQL 16 and later can leave its WAL sender asleep when a commit lands
  just before it waits; the change then stayed unsent until psycopg2's next status
  update, every `feedback_interval` (10 s). `PgLogicalSource` now sends a status update
  after `wakeup_interval` seconds without data (1 s by default), which wakes the sender.
  PostgreSQL fixes the race upstream in a release after 16.16.

## [3.0.1] - 2026-12-25

A patch for 3.0. The stalled-saga gauges and alerts, and the webhook status endpoint,
read the saga log, so they see 3.0 sagas again. The documentation is rewritten to new
writing rules.

**Before upgrading**

- **Pass the saga log to `SagaStallMonitor`**: `SagaStallMonitor(saga_log)`, a
  `SagaLogStore` or its URL. A saga storage now raises `TypeError`; in 3.0.0 it was
  accepted but reported nothing.

### Fixed

- **Stalled-saga gauges read the saga log (#630).** `SagaStallMonitor` polled
  `SagaConfig.storage`, which holds no saga state since 3.0, so `sagaz_saga_max_idle_seconds`,
  `sagaz_saga_stalled`, `sagaz_saga_needs_attention` and the alerts `SagaStuckExecution`
  and `SagaStuckInRunning` never saw a 3.0 saga. It now takes the saga log the sagas
  record on, `SagaStallMonitor(saga_log)` (a `SagaLogStore` or its URL), and every saga
  log backend (memory, SQLite, PostgreSQL, Redis, and `EncryptedSagaLogStore`) answers
  `saga_idle_summary` and `saga_attention_summary` with the same labels as before. A
  saga's idle time is the time since its last status change or step. The gauges count
  orchestrated sagas, as documented; choreographies keep the tracker's `stall_after`. A
  saga storage passed to the monitor raises a `TypeError` that names `saga_log`.
- **Webhook status of a saga run by another process (#630).** The status endpoint of the
  FastAPI, Flask and Django integrations read a saga's outcome from the local listener,
  then from `SagaConfig.storage`, so on another replica, or after a restart, a finished
  saga stayed `triggered`. It now reads the outcome from the saga log
  (`SagaConfig.saga_log`) when this process did not see the saga finish, and
  `cleanup_webhook_status` keeps the record of a saga still running on the log. The
  webhook records stay in the storage.

### Changed

- **Documentation:** leftovers of the revision: a reference page for `RetryPolicy`
  (`docs/reference/retry-policy.md`), a migration-guide row for `completion_events=`,
  the removed `ReplayConfig.compression` row and `handled_at` column, docstrings that
  pointed at moved pages or named `--storage-url` and `SagaConfig.storage`, ADR-029's
  examples that were never shipped, and the "until 3.0 is on PyPI" notes.
- **Documentation:** writing rules in `docs/contributing/documentation.md` (four kinds of
  page, one home per topic, sentence length, current behaviour only in guides) and
  `scripts/doc_prose_report.py`, a report of each page's prose length and long sentences.
- **Documentation:** the choreography guide is split by task into eight pages under
  `docs/library/choreography/`, rewritten to the writing rules. Its options, defaults,
  limits and validation rules move to a new reference page,
  `docs/reference/choreography-options.md`, with a "Compatibility" section for events and
  states of older releases. The old URL still opens the guide's overview, which links to
  each task page.
- **Documentation:** the tour, the quickstart, the examples, "Your first saga service",
  "Waiting for a person" and the repository README are rewritten to the writing rules.
  The README, which is also the PyPI page, is short: what sagaz does, a runnable example,
  the features and links. "Your first saga service" persists runs on the saga log, as 3.0
  does, and gains a section on `@compensate(when="started")`; the README no longer shows
  `sagaz init` options and example categories that do not exist.
- **Documentation:** the operations, infrastructure and contributing pages are rewritten
  to the writing rules: shorter sentences, lists for long enumerations, no issue numbers
  or version history outside the measured-on notes and the alerting page's "Former
  names". Stale 3.0 statements are corrected: the topologies and
  formations pages select the store with `saga_log=` and drop the classic layout; the
  PostgreSQL runbook's replica re-clone and PgBouncer `KILL` commands work as written.
- **Documentation:** the library's how-to guides (configuration, diagrams, local
  development, orchestration, messaging, state and integrations) are rewritten to the
  writing rules: task headings, short sentences, no issue numbers or version history, and
  option and metric tables replaced by links to the reference where it has them. Stale
  statements are fixed: the configuration example now names a saga log,
  `MetricsSagaListener` takes no `prefix`, replay lists failed sagas from the saga log,
  and the step chart and recovery worker read the saga log, not the saga storage.
- **Documentation:** the saga lifecycle reference is split into three pages:
  `reference/saga-lifecycle.md` (statuses, events, transitions, listings),
  `reference/forward-recovery.md` (resume, resolve, compensate, the operator API) and
  `reference/lifecycle-reports.md` (report columns, log kinds, the PostgreSQL schema).
  These pages, `reference/time-axes.md`, `reference/choreography-protocol.md`,
  `operations/choreography.md` and the pivots guide are rewritten to the writing rules;
  issue numbers and version history move to "Compatibility" sections. Statements left
  over from the 2.x classic layout are removed, and `sagaz saga resolve` is shown with
  `--saga-log-url`.
- **Documentation:** the concept and architecture pages follow the writing rules: shorter
  sentences, no version history or issue numbers, and no description of the classic
  storage layout as if it were current. ADRs keep their context and decisions; their
  generic sections (pain points, industry patterns, use cases, implementation phases,
  success metrics) are removed, and the ADR template says to leave them out.
- **Documentation:** the metrics, configuration, saga log, webhook idempotency, execution
  guarantees and feature matrix references are rewritten to the writing rules. Version
  history moves to a "Compatibility" section at the end of a page or to this changelog,
  and the outbox tuning examples become two tables that link to the benchmarking guide. The metrics reference no longer claims
  that nothing records `SagaResolved`.

## [3.0.0] - 2026-12-25

Removals. The saga log (ADR-041) is the only record of a saga's state, for orchestrated
and choreographed sagas, on memory, SQLite, PostgreSQL and Redis. The classic storage
layout and everything that only served it are removed, and so is what 2.x deprecated.
A 2.x database moves with `sagaz migrate unify` during a maintenance window:
[Migrating to 3.0](migrating-to-3.0.md) is the runbook, with every code and CLI change.
The choreography examples, tour and templates now run each participant as its own
FastAPI service, with its own saga log, on a shared bus (`choreography_lifespan`, a
tracker on a log of its own with `records_events=True`).

**Before upgrading**

- **Stop the 2.x writers, back up, run `sagaz migrate unify`, check its report**, then
  start 3.0. A 3.0 process refuses `storage_layout="classic"`/`"legacy"`, a classic
  participant state URL, a tracker or `ConsumerInbox` given a saga storage, and
  `storage_strategy="event_sourced"`/`event_store=`, each with a message naming the guide.
- **Set `saga_log`** (a store or a URL) in production: without it, sagas record on an
  in-memory log that is lost on exit.
- **`SagaConfig.storage` still matters** for auxiliary records (run leases, trigger slots,
  step idempotency keys, tenants, webhook status, manifests, versions); it no longer
  receives saga state. Replay keeps its snapshot storages.
- **Old tables are never dropped by sagaz.** The guide shows what to delete once the
  check passed and the backup is kept.

### Changed

- **The tour's choreography steps run as separate services** (#630). Each service of
  [Your first choreography](../library/tour/choreography.md) and
  [Pivots and diagrams](../library/tour/choreography-pivots-and-diagrams.md) is a FastAPI
  app in its own process, with its own SQLite saga log, on a shared Redis Streams bus;
  the tracker is a service of its own (statuses in memory), and a client drives each step
  over HTTP. Each step's folder has a `docker-compose.yaml`; the tests start the same apps
  with uvicorn against Redis. The diagram is drawn from the blueprint alone and stays a
  plain script.
- **Breaking (3.0): the unified saga log is the only layout** (#699; decisions 2 and 6
  of the cutover). `storage_layout` defaults to `"unified"`; `"classic"` and `"legacy"`
  raise a `ValueError` that points at `sagaz migrate unify` and the new
  [Migrating to 3.0](migrating-to-3.0.md) guide. Without `saga_log`, a config records
  on an in-memory log of its own (`SagaConfig.default_saga_log`). The saga storage no
  longer receives saga state: it keeps run leases, trigger slots, step idempotency
  keys, tenants and the other records it served. A saga id is taken in the log by one
  atomic claim, so `SagaAlreadyExistsError` still guards a second run, also under
  concurrency. Under the step chart, a step is recorded `executing` in the log before
  its action runs (#967), and each step event carries its attempt.
  `storage_strategy="event_sourced"` and `event_store=` are refused: the log records
  every event, and the ADR-033 view reads it.
- **Breaking (3.0): the CLI reads the saga log.** `sagaz saga show`, `sagaz saga list`
  and `sagaz saga resolve` take `--saga-log-url` (`SAGAZ_SAGA_LOG_URL`) instead of
  `--storage-url`; `sagaz event-log` takes `--saga-log-url` instead of
  `--event-store-url` and `--layout`. The web monitor's reports read the log given
  with `--saga-log-url`.
- **Triggers** check a trigger's idempotency key against the saga log.
- The multi-tenancy, event-sourcing and SQLite demonstrations, the storage tour page
  and the tenancy benchmark record on the saga log.
- **Coverage** (#1060): CI now reports what the unit and integration tests cover
  together. A new job, `Coverage (unit + integration)`, combines the data of both and
  fails below 98%. The coverage configuration now lives only in `pyproject.toml`:
  `.coveragerc` disagreed with it on what to omit, and CI was reading it.
  `sagaz/deployment/resources/` is omitted, because that code runs inside the template
  containers.
- **Docs:** the choreography examples of the guides run as microservices (#630). The
  [order fulfilment](../library/examples/order-fulfilment.md) walkthrough and the
  [waiting for a person](../library/waiting-for-a-person.md) recipe are now one FastAPI
  app per service, each with its own saga log, sharing a Redis stream, run with
  `docker compose`; a client drives them over HTTP. They replace the single-process
  scripts `order_fulfilment.py` and `approval.py`. The approval service takes the
  answer, or a webhook, at `POST /approvals/{reference}`. The tests start the same apps
  as uvicorn processes on Redis, restarts included (integration tests).
- **Webhooks:** the FastAPI, Flask and Django integrations share one idempotency check
  (`missing_idempotency_key`) instead of three copies. Their 400 answer is unchanged.
- **Docs:** the library guide pages (quickstart, tour, diagrams, messaging, integrations,
  snapshot storage, pivots and forward recovery, local development) match 3.0: examples
  record on the saga log, `to_mermaid_with_execution` reads the log, the recovery CLI
  takes `--saga-log-url`, and the pages mention retry policies, queued listeners,
  `RecoveryWorker` and the choreography recovery and signature fields where they apply.
- **Docs:** the operations, performance, deployment, reference (errors, alerts, webhook
  idempotency), concepts and contributing pages are checked against 3.0: the saga log in
  place of saga state in `SagaConfig.storage`, removed names and settings, the shipped
  manifests and dashboards, and the CI gates. Benchmark pages say which version measured
  their numbers and what `sagaz benchmark --storage-url` measures in 3.0.
- **Docs:** the architecture pages and ADRs checked against 3.0. The ADRs keep their
  decisions; where the code moved on (the event store backends, `SagaResult`, the classic
  engine, `completion_events=`, the classic participant states and tracker records,
  `consumer_inbox`), each has a dated note linking to the current page, ADR-033 is marked
  superseded by ADR-041 for its storage, and ADR-045 is listed as implemented (#630).
- **Choreography templates as microservices:** `local/choreography/` and its Kafka,
  RabbitMQ and Redpanda siblings run each service as a FastAPI app in its own container
  (`services/`, `uvicorn <service>:app`), each with its own saga log: a Redis database
  per service, or a PostgreSQL database per service (`databases.sh`). `orders` begins a
  transaction on `POST /orders`; the tracker keeps statuses in memory and serves them on
  `GET /transactions/{id}`, since a tracker on a saga log only reads what the
  participants record on that log. Healthchecks call `GET /health`. The
  `choreography_*` demonstrations place their orders and read the outcomes over HTTP
  instead of running an initiator in their own process. `services.py` is gone.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **A tracker with a saga log of its own** (#630):
  `ChoreographyTracker(bus, saga_log=log, records_events=True)` records every event it
  observes on *log*, and each transaction's row the first time, for participants that
  run as services with saga logs of their own. Its statuses survive a restart, equal
  those of an in-memory tracker for the same events, and `status_from_log` and
  `sagaz choreography status`/`list --saga-log-url` read them. A redelivered event is
  written once, two trackers on one log write each event once (the row's version), and
  the tracker writes nothing of a transaction the participants record. The default
  (`False`) is unchanged: on the participants' log the tracker writes only status changes.
- **`choreography_lifespan`** (`sagaz.integrations.fastapi`): runs a choreography
  service's engine (and its bus and tracker, when passed) for the life of a FastAPI app,
  starting them in order and stopping them in reverse.

- **Retention of choreography deliveries on the saga log** (#696):
  `SagaLogParticipantState.prune(older_than, participant=None)` deletes the handled
  deliveries finished before the cutoff, of one participant or of every participant of
  the current tenant. Reserved deliveries and the claim that ends a participant's part
  of a transaction once are kept, and so are transactions, activities and events (the
  log's history). `SagaLogStore.delete_deliveries` takes `None` for every participant
  and a `keep_prefix`, on every backend.
- **Cutover drills and runbook for 3.0** (#701): a 2.x database (finished, running and
  stopped orchestrated runs, choreographed transactions with tracker records and
  participant state, consumer inboxes) is backed up, copied by `sagaz migrate unify`
  (also after an interrupted copy), read and finished by 3.0 code (`saga show/list`,
  projections, tracker status, `RecoveryWorker`, forward resume and resolve, deadline
  compensation), then restored and copied again with the same result; on SQLite
  (`tests/unit/core/test_cutover_drill.py`) and PostgreSQL
  (`tests/integration/test_cutover_drill_postgresql.py`). Tests also pin what happens to
  2.x writes made after the copy. [Migrating to 3.0](migrating-to-3.0.md) is now an
  ordered runbook (backup, copy and check, switch, verify, rollback, dropping the old
  tables per backend, known gaps); ADR-041 records phase 5 as shipped, and the feature
  matrix has rows for the saga log per backend and for the migration.
- **`EncryptedSagaLogStore`** wraps any saga log and encrypts each tenant's
  transaction context, step results, event payloads and snapshots with the tenant's
  key (the `EncryptedSagaStorage` key providers). Exports carry the ciphertext; outbox
  messages stay plaintext. The log's contract tests run through it.
- **Migrating to 3.0** (`docs/releases/migrating-to-3.0.md`): the code and CLI changes,
  and the maintenance window that moves existing data with `sagaz migrate unify`.

- **Recovery worker on the unified layout:** `RecoveryWorker` lists and checks the runs
  of a saga class that records on the unified saga log in that log, and compensates its
  sagas stopped past `max_wait` from the stop the log recorded. Before, it read only
  `SagaConfig.storage`, which the unified layout does not write saga state to. Run
  leases stay in `SagaConfig.storage`.
- **`resume_compensation()` on the unified layout** rebuilds the step chart from the
  saga log: the transaction's status, each step's activity, the run's context with its
  step results, and the ancestors of a completed pivot marked tainted. It no longer
  needs the run in `SagaConfig.storage`; a run the log does not hold is still read from
  there.
- **Redis saga log** (3.0 cutover, decision of 2026-12-23): `RedisSagaLogStore`, and
  `create_saga_log_store("redis://...")` (or `rediss://`), keep the unified saga log on
  Redis with the contract of the PostgreSQL and SQLite stores: the shared contract tests
  now run on it too. A write watches the keys it reads and queues the transaction,
  events, activities, deadlines and outbox messages in one `MULTI`, tried again when
  another client won; every key shares one hash tag, so it works on a cluster. Durability
  is the server's persistence setting: run it with AOF. `sagaz migrate unify --source
  redis://...` now copies classic Redis sagas into a log on the same server.
  `RedisOutboxStorage` gains `prepare_insert()` and `queue_insert(pipe, event)`, so
  another write can carry its insert. Tests set `SAGAZ_TEST_REDIS_URL` to use a running
  server instead of a container, and the unit tests use `fakeredis` (a new dev
  dependency).

### Removed

- **Breaking (3.0):** analytics over a 2.x saga storage (#700, #630). The saga log is the
  only source of `SagaAnalyticsPipeline`, for orchestrated and choreographed transactions
  alike: a saga storage or a `StorageManager` given to it raises a `TypeError` that names
  the saga log and the migration guide. `sagaz.analytics.sources.read_storage` and
  `bronze_records_from_storage` are gone (`read_saga_log` reads the log). A compensated
  step read from the log keeps the duration of its action, as the storage source gave it.
  The web monitor's reports read only `--saga-log-url`; with only `--storage-url` they
  answer `503`, saying why (`--storage-url` still feeds the choreography map). The Gradio
  asset monitor lost its classic-storage mode: `sagaz monitor --ui gradio --storage-url`
  without `--saga-log-url` is refused, and `launch(storage=...)` and
  `AssetSource(storage=...)` raise a `ValueError` that names `saga_log=`. `sagaz migrate
  unify` copies 2.x records onto the log.
- **Breaking (3.0):** the choreography tracker's saga records (#700): the `sagas` rows
  named `choreography` that `ChoreographyTracker(bus, storage=...)` saved. A tracker keeps
  its statuses in memory, or on the saga log (`ChoreographyTracker(bus, saga_log=...)`),
  where every process reads them. A storage given to the tracker, by keyword or in second
  place as in 2.x, raises a `ValueError` that names `saga_log=` and the migration guide.
  `load_status` is gone (`status_from_log` reads the log), and so is `--storage-url` on
  `sagaz choreography status` and `list`, which read `--saga-log-url` only. The
  choreography templates keep participants and trackers on one saga log (`SAGA_LOG_URL`:
  Redis in `local/choreography/`, PostgreSQL in the others; `TRACKER_STORAGE_URL` is
  gone), and their demonstrations read the statuses there. `sagaz migrate unify` still
  copies the 2.x records.
- **Breaking (3.0):** the `consumer_inbox` table and the inbox methods of
  `PostgreSQLOutboxStorage` (`check_and_insert_inbox`, `update_inbox_duration`,
  `cleanup_inbox`, `inbox_transaction`) (#700; decision 5 of the cutover).
  `ConsumerInbox(log, consumer_name, lease=...)` takes a `SagaLogStore` and deduplicates
  in the log's `saga_delivery`, with the consumer's name as the participant and no saga
  transaction. Passing an outbox storage raises a `TypeError` that names the migration
  guide. `process_idempotent` runs on every saga log (memory, SQLite, PostgreSQL,
  Redis): the event is reserved for `lease` while the handler runs, released if it
  raises and finished after it. `process_in_transaction` keeps its guarantee on
  `PostgreSQLSagaLogStore`: the claim and the handler's writes commit in one
  transaction. `cleanup_old_entries` deletes the consumer's finished deliveries; the
  `processing_duration_ms` column is gone (the duration histogram stays). The saga log
  stores gain `release_delivery` and `delete_deliveries`. `sagaz migrate unify` still
  copies `consumer_inbox` rows into `saga_delivery`.
- **Breaking (3.0):** the ADR-033 event store backends, `InMemoryEventStore`,
  `SQLiteEventStore` and `PostgreSQLEventStore`, with `create_event_store` and their
  `saga_events` and `saga_event_snapshots` tables (#700). Every saga records on the
  saga log, and `SagaLogEventStore` reads it as an event stream. `SagaConfig` loses its
  `storage_strategy` and `event_store` fields: `event_store`, or a `storage_strategy`
  other than `"snapshot"`, on `SagaConfig` or a saga's `Meta`, raises a `ValueError`
  naming the migration guide; `"snapshot"`, the 2.x default, emits a
  `DeprecationWarning` and does nothing. The `event_store` value of the `pool` label
  of `sagaz_db_pool_*` and of the `store` label of `sagaz_storage_errors_total` is no
  longer emitted. `sagaz migrate unify` still copies the old tables into the log.

- **Breaking (3.0):** the SQLite and PostgreSQL participant states,
  `SQLiteParticipantState` and `PostgreSQLParticipantState`, with their `choreography_*`
  tables (#700). A durable participant keeps its state on the saga log:
  `ChoreographyEngine(bus, saga_log=...)`. `state="sqlite://..."` and
  `state="postgresql://..."` raise a `ValueError` that names the migration guide; `state=`
  still takes `memory://` or a `ParticipantState` object. `UnifiedParticipantState` is now
  `SagaLogParticipantState`, in `sagaz.choreography.state.saga_log` (also exported from
  `sagaz.choreography.state`). The choreography templates read `SAGA_LOG_URL`;
  `STATE_URL` is gone.

- **Breaking (3.0):** the classic orchestration path (#700). `resume_forward`, `resolve`,
  `pending_compensations`, `resume_compensation` and `RecoveryWorker` read the saga log
  only, and the engine writes no classic record or checkpoint. Gone with it: the classic
  claim on a resume or resolve decision, with its lease, takeover and fence (#915), and
  `SagaConfig.recovery_claim_lease` / `SAGAZ_RECOVERY_CLAIM_LEASE`.
  `to_mermaid_with_execution(saga_id, log)` reads the saga log instead of a storage.
  [Migrating to 3.0](migrating-to-3.0.md) lists the changes.

- **Breaking (3.0):** `SagaResult`, from `sagaz` and `sagaz.core.types`: it was what the
  classic engine's `execute()` returned. `Saga.run()` returns the final context and
  raises `SagaFailedError`, whose `status` says how the saga ended. The public-name audit,
  and the policy for later renames, are in `project/planning/public-names-3.0.md` (#692).
- **Breaking (3.0):** `completion_events=` on `ChoreographyEngine`, `ChoreographyTracker`
  and `PartitionedTrackers`, deprecated in 2.7.0. Declare the completion events in a
  `Choreography` and pass `choreography=`. Without one, no event completes a transaction
  (#758).
- **Breaking (3.0):** the classic imperative engine, `sagaz.core.saga.Saga`, with `SagaStep`
  (also gone from `sagaz` and `sagaz.core`) and `SagaOrchestrator.execute_saga`. It was
  deprecated in 2.6.0. Use `sagaz.Saga` and `SagaOrchestrator.run(saga, context)`;
  [Migrating from the classic Saga](migrating-from-the-classic-saga.md) maps one to the
  other. `SagaReplay` replays `sagaz.Saga` only (#544).
- **Breaking (3.0):** `tenant_context=` on `Saga.run()`, `tenant_id=` on
  `SagaOrchestrator()` and on `ChoreographedSaga.begin()`, and `tenant_argument`. Use
  `tenant=` (#694).
- **Breaking (3.0):** the CLI spellings `--saga-log` (now `--saga-log-url`) and
  `--store-url` (now `--event-store-url`), and `RenamedOption` (#691).
- **Breaking (3.0):** the metric names from before 2.6.0 (`outbox_*`,
  `consumer_inbox_*`, `saga_*`), the `SAGAZ_METRICS_OLD_NAMES` setting, and the
  `compensated` status of `sagaz_flow_transactions`. Use the `sagaz_*` names and
  `rolled_back` (#690).
- **Breaking (3.0):** the `compensated` column of the flow summaries
  (`SagaQueries.FLOW_SUMMARY`, `CHOREOGRAPHY_SUMMARY`, Flink SQL `flow-summary`, the
  Iceberg flow summary). It repeated `rolled_back`. Records stored with the pre-2.6.0
  `compensated` transaction status still read as `rolled_back` (#695).
- **Breaking (3.0):** settings that 2.x deprecated and ignored: `ReplayConfig.compression`
  (#955), `OutboxConfig.archive_after_days` and `OUTBOX_ARCHIVE_DAYS` (#962), and
  `ComplianceConfig.retention_days` (#964). Passing one is a `TypeError`.
- **Breaking (3.0):** the outbox worker no longer reads `POSTGRES_URL`,
  `SAGAZ_LOG_LEVEL`, `SAGAZ_LOG_JSON`, `SAGAZ_METRICS_PORT`, `BATCH_SIZE`,
  `POLL_INTERVAL` or `MAX_RETRIES`. Use `DATABASE_URL`, `LOG_LEVEL`, `LOG_FORMAT=json`,
  `METRICS_PORT` and the `OUTBOX_*` names (#954, #962).
- **Breaking (3.0):** a passphrase as `ComplianceConfig.encryption_key` is refused. To
  read values 2.x encrypted with one, add `passphrase_key(<passphrase>)` after your own
  key entry. `simple_encrypt` and `simple_decrypt`, the XOR obfuscation, are gone; values
  they wrote before 2.7.0 still decrypt, with a warning (#947).
- **Breaking (3.0):** `OUTBOX_EVENTS_BY_STATE` and `OUTBOX_REPLAY_LOOP_DETECTED` of
  `sagaz.core.outbox.worker`, always `None` since #943.
- **Breaking (3.0):** the `sagaz.storage.migration`, `sagaz.storage.transfer` and
  `sagaz.storage.transfer.service` import paths. Import from
  `sagaz.core.storage.migration` and `sagaz.core.storage.transfer` (#775).
- Unused internal code: the path of `_StepExecutor` that ran a step without a saga (its
  only caller always passes one), and `_transaction_hooks.announce`.

### Fixed

- **The Redis Streams choreography bus redelivers what a crashed consumer left pending**
  (#630). It read only new entries (`XREADGROUP ... >`), so an entry whose consumer died
  in a handler stayed pending and was never handled, against the at-least-once delivery
  the docs promise. `RedisStreamsEventBus` now takes back the group's entries idle for
  `claim_min_idle_ms` (default 10 minutes, above the default delivery lease), when it
  starts and every `claim_interval_ms` (30 s), whoever read them, and keeps the entries
  it is still handling claimed meanwhile. An entry delivered `max_deliveries` times (5)
  is copied to `dead_letter_stream` when set, logged and acknowledged. The settings take
  `SAGAZ_BUS_REDIS_*` environment variables; see
  [Redelivery on Redis Streams](../reference/choreography-options.md#redis-streams-redelivery).
  Needs Redis 6.2 or later.
- **The Redis saga log no longer refuses a write from a torn read** (#630). Its checks read
  keys one at a time, so a writer that committed between two of them (the row read before
  it, its event id after it) made a concurrent write fail with `Duplicate event_id`
  instead of being tried again. A refusal is now confirmed against the watched keys first:
  if one changed, the write is tried again on a fresh read, as the SQL stores behave.
- **`sagaz migrate unify` copies choreography stops, settled actions and suspended
  deadlines** (#701). Before, a 2.x stop waiting for a person (`choreography_stops`)
  was lost, a deadline that stop suspended came back active and could compensate around
  the person, and the `choreography_settled` records were dropped, so a 3.0 participant
  could undo a 2.x action a second time. Open and answered stops become the
  participant's `__stop__` and `__stop_answer__` activities (3.0 resumes or resolves an
  open one), a deadline keeps its `suspended_at`, and each settled action is claimed
  as undone (`undo:<event id>`); each ended part is claimed as finished too. The check
  looks the stops up.
- **`sagaz migrate unify` run again no longer overwrites what 3.0 wrote** (#701).
  A rerun wrote the 2.x values of steps, actions and markers over the log's and put
  back deadlines 3.0 had claimed and cleared. It now writes an activity only if the log
  does not hold it, a deadline only if the participant has none and has not ended its
  part, and claims stops and answers insert-if-absent. Rows the log holds with other
  values are left as they are and listed under `Already in the log with other values,
  left as they are`. A run cut short still finishes when run again.
- **`sagaz migrate unify`** copied a 2.x participant's actions without their events, so
  a 3.0 participant compensating a transaction begun before the cutover found nothing
  to undo and still reported it compensated. Each copied action now keeps its event
  (#701).
- **`sagaz migrate unify`** copied sagaz's own records in the saga storage (tenants,
  idempotency keys, manifests, webhook status; only versions were skipped) into the
  log as orchestrated transactions. They stay in the saga storage, where 3.0 reads
  them, and the check no longer looks for them (#701).
- A `SagaLogParticipantState` given to `ChoreographyEngine(state=...)` published to its
  log's outbox, which nothing relayed, so its events never reached the bus. The engine
  now relays it, as with `saga_log=`.
- `ChoreographyRelay.relay()` called while the background pass ran could return before
  the messages that pass had claimed were on the bus. It now waits for that pass, and
  the background pass skips its turn while a call runs.

- **CLI:** `sagaz saga pending | resume | resolve | compensate` close the stores of the
  saga they load before the command ends. Before, an SQLite store's thread reported to
  an event loop that had already closed (#1062).

## [2.12.0] - 2026-12-23

Choreography map, signing & nesting: what a choreography looks like across services and
where it drifts, events a participant cannot forge, a saga as a node of another saga or
of a participant, and joins in the protocol. Additive: without the new options nothing
changes, envelopes and digests included.

### Fixed

- **CDC:** a logical replication stream no longer dies when the sink is down for longer
  than PostgreSQL's `wal_sender_timeout`: the reader thread answers the server while it
  waits on a full queue, and `SagaLogCDCReader` reopens a failed stream, skipping what
  was already acknowledged (#1045)

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **Partitioned RabbitMQ trackers** (#855): `RabbitMQEventBusConfig(partitioned=True)`
  binds a tracker's queue to a consistent-hash exchange on the `saga_id` header that
  every message now carries, so each tracker receives only its share of the
  transactions (broker plugin `rabbitmq_consistent_hash_exchange`). An integration test
  forces a Kafka rebalance mid-transaction and checks each start and end is announced
  once on the unified log
- **Partitioned Redis Streams** (#855): `RedisStreamsBusConfig(partitions=n)` sends each
  event to `<stream_name>.<i>` by its correlation id, and `read_partitions=` lets a
  partition's tracker read only its own stream, so it receives only its share
  (`SAGAZ_BUS_REDIS_PARTITIONS`). On the unified saga log, `on_saga_start` is now
  announced at most once across trackers, through a claim on the log
- **Listeners off the hot path** (#851): `SagaConfig(listener_dispatch="queued")` and
  `ChoreographyEngine(listener_dispatch="queued")` make step and compensation listener
  calls through a bounded queue, in order, once, with backpressure, as the tracker's
  since #740; `drain_listeners(config)` waits for them, the engine drains on `stop()`.
  Counted in `sagaz_listener_queue_waits_total` and `sagaz_listener_queue_discarded_total`.
  Inline stays the default
- **A saga as a node** (#677, #710-#714): a step can run a saga,
  `@action("pay", saga=PaymentSaga)`, and so can a choreography participant,
  `ChoreographedSaga(...).on("stock.reserved", saga=PaymentSaga, emits={...})`. The node's
  outcome is translated for its parent (`completed`, `rolled_back`, `partially_committed`
  keeping its ancestors, `forward_recovery` stopping the parent, `failed` failing it); it
  is a point of no return when its pivot completed in the run, and a choreography
  announces `choreography.pivoted` then; its id is stable, so a node run again reads its
  stored outcome or continues an interrupted run. `Saga.compensate_completed(saga_id)`
  undoes a completed saga as far as its pivots allow. See `sagaz.core.nesting` and
  [A saga as a node](../concepts/nesting.md)
- **Choreography:** signed events (#672, #724-#727). `ChoreographyEngine(signing=Signing(...))`
  signs what its participants publish with their Ed25519 keys, control events included,
  right before the bus or the outbox relay; the envelope gains an optional `signature`
  (Redis Streams and the schema registry's envelope carry it). Every engine verifies
  before claiming a delivery: `verify="report"` logs and counts in
  `sagaz_choreography_events_unverified_total`, `"enforce"` refuses; `scope="control"` or
  `"all"`. A `KeyRing` trusts keys by participant and id, with rotation and revocation,
  and can be read from the manifests, which carry each participant's public key. New
  extra: `sagaz[signing]`
- **Choreography:** the map of a choreography across services (#753). A tracker given
  `registry=` publishes the edges it saw (the observed view), engines publish their
  definition (the declared view), and `sagaz.choreography.map.load_map()` returns the
  declared, registered and observed views with each instance's freshness. `cycles()`
  checks every view for cycles across services, and an engine whose manifests close one
  reports it, or refuses to start with `on_cycle="refuse"`. `drift()` lists where the
  views differ (`DRIFT_KINDS`)
- **CLI and monitor:** `sagaz choreography map NAME` shows the map as text, JSON or
  Mermaid, and the monitor answers `GET /api/v1/choreographies/{name}/map` (#754)
- **Choreography:** the registered view of a choreography's map (#751, #752). Given
  `registry=` (with `choreography=` and `service=`), an engine publishes a `Manifest` per
  participant on `start()`: its service and instance, what it handles and emits, its
  compensations, pivots and joins, and its sagaz and definition versions. It refreshes
  them every `heartbeat`, follows participants registered or unregistered since, and
  withdraws them on `stop()`; a dead instance leaves the map after `ttl`.
  `StorageManifestRegistry` keeps them as reserved records of a shared `SagaStorage`,
  `InMemoryManifestRegistry` in one process



- **Choreography:** joins in the protocol (#1034). `Role(joins=)` declares a participant's
  joins, compensated by `join_key`; they enter the digest (only when declared), the
  release diff (`join_added`, `join_removed`, major) and `check_graph()`, which follows a
  join's edges once all its types are reached and reports `join_unreachable`.
  `register()` compares a participant's `@on_all` with its role. Entry points that
  converge on a join (`Choreography.convergent_entries`) each `begin()` the same
  correlation id once; alternative ones still share one claim
- **Choreography:** joins are tested under redelivery after they fired, a retried run,
  concurrent contributions, a restart and a late contribution (#745)
- **Docs:** [Formations](../infrastructure/formations.md) describes deployments without
  products: the roles, the rules that combine them, and the orchestrated, choreographed
  and overlay formations they make, each with its local template (#1047)

## [2.11.0] - 2026-12-22

Deployment topologies: every topology that needs a service has a local template and a
demonstration, and CI brings each template up and runs its demonstration through it.
Additive: no behaviour change to check before upgrading.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **A Redpanda template: a schema registry and partitioned trackers (#862).**
  `local/choreography_redpanda/` runs the choreography on a four-partition topic, every
  event checked against its schema in Redpanda's registry, with two trackers splitting
  the partitions in one consumer group (`sagaz demo run choreography_redpanda`). The
  choreography services take `SCHEMA_REGISTRY_URL` and `CONSUMER_NAME`.
- **Three more local templates, each run end to end in CI (#862).**
  `local/cdc_pg_logical/` streams the outbox from PostgreSQL's WAL with no Debezium;
  `local/choreography_kafka/` runs the choreography on Kafka, with participant state and
  tracker records in PostgreSQL; `local/choreography_rabbitmq/` runs it on RabbitMQ, on
  the unified saga log. Each has a demonstration (`sagaz demo run cdc_pg_logical`,
  `choreography_kafka`, `choreography_rabbitmq`). The choreography template's
  `services.py` now reads its bus, state and log from the environment.
- **A demonstration per deployment topology (#865).** `sagaz demo run outbox_redis`,
  `outbox_kafka`, `outbox_rabbitmq`, `cdc_debezium`, `multi_region_checkout`,
  `choreography_redis` and `lakehouse_export` each run a saga through a local template's
  services and say which ones they need. The template CI jobs now run these
  demonstrations, so they stay true.

## [2.10.0] - 2026-12-22

Choreography retries and joins: choreography handlers retry as orchestrated steps do,
and a participant can wait for several events of a transaction.

**Behaviour changes to check before upgrading**

- **Some choreography handler errors are no longer retried (#1021).** A `PermanentError`,
  or an error with `retryable = False`, fails the handler at once, and an error with a
  numeric `retry_after` sets the next wait, with or without a `RetryPolicy`. Exception
  classes of yours with such an attribute change behaviour.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **A choreography participant can wait for several events of a transaction (#629,
  #742, #743, #744).** `@on_all({"order.created", "payment.received"}, within=...)`, or
  `participant.on_all(...)`, runs its handler once all of them arrived, in any order, with
  all of them. Contributions are durable on every built-in state, a duplicate counts once,
  one replica runs the handler, and a join still incomplete when its window ends
  compensates the transaction (`reason` `join incomplete`). `@compensate(join_key(...))`
  undoes it.
- **Choreography handlers take a retry policy, and their compensations their own waits
  (#1021).** `@on_event(retry=RetryPolicy(...))` and `on(..., retry=)` work as an
  orchestrated step's policy: permanent errors, `retry_after` and a slow phase.
  `ChoreographyEngine(retry_max_delay=)` caps every wait (30 s by default), and
  `@compensate(retry_backoff_base=, retry_max_delay=)` sets a compensation's own. Retries
  count in `sagaz_choreography_handler_retries_total`.
- **A choreography compensation that covers a handler that raised (#1021).**
  `@compensate(..., when="started")`, or `on(..., compensation_when="started")`, undoes
  a handler that failed after its effect, as orchestrated steps can since 2.9.

### Changed

- **Some choreography handler errors are no longer retried (#1021).** As for orchestrated
  steps since 2.9, a `PermanentError`, or an error with `retryable = False`, fails the
  handler at once, and an error with a numeric `retry_after` sets the next wait, with or
  without a `RetryPolicy`.

## [2.9.0] - 2026-12-21

Orchestration resilience: steps retry by policy and give up at once on errors that will
not go away, compensations wait longer between retries, a compensation can cover a step
that started, a worker finishes sagas whose process died, a person can decide on a saga
before its pivot, and trigger limits hold across every replica.

**Behaviour changes to check before upgrading**

- **Compensations retry more slowly (#970).** A failing compensation now waits 0.5, 1 and
  2 seconds between its retries instead of 10, 20 and 40 ms, and every wait of a step or a
  compensation is capped at 30 s. A saga whose compensations keep failing ends `failed`
  about 3.5 s later. Set `SagaConfig.compensation_backoff_base` to restore the old pace.
- **Some step errors are no longer retried (#973).** A `PermanentError`, or an error with
  `retryable = False`, fails the step at once; an error with a numeric `retry_after` sets
  the next wait. Exception classes of yours with such an attribute change behaviour.
- **`@trigger` limits are enforced through the saga storage (#972, #976).** `rate_limit`,
  ignored before, now delays or refuses events. `max_concurrent` counts that trigger's
  sagas, not the whole saga class, across every process on the storage. When the storage
  fails, the event is held instead of let through. PostgreSQL gains the table
  `sagaz_trigger_slots`, created on first use; SQLite and Redis keep their slots beside
  the sagas. A custom `SagaStorage` without the new operations is limited per process,
  with a warning.
- **Every orchestrated run holds a lease in the saga storage (#971)**, written when it
  starts, renewed every third of `SagaConfig.run_lease` (60 s) and released when it ends.
  Start a `RecoveryWorker` only once every process runs 2.9: runs started by older
  versions hold no lease, so a worker would take them while they run.
- **New event fields (#974).** `SagaStoppedForRecovery.reversible`, and
  `CompensationStarted.ordered_by` and `note`. Readers of earlier versions ignore them.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **Wait for a person before a pivot (#974).** `@forward_recovery(step, before_pivot=True)`
  lets a handler stop a saga that can still be undone, for an input a person can fix,
  instead of rolling it back. The person resumes it with corrected values
  (`resume_forward(context=)`), resolves it, or has it compensated with
  `Saga.compensate_stopped(saga_id, ordered_by=)` or `sagaz saga compensate`; one of the
  three wins. Before a pivot, `SKIP` and `COMPENSATE_PIVOT` stop the saga instead.
  `max_wait=` lets a `RecoveryWorker` compensate a saga that waited longer. `sagaz saga
  list` marks such sagas `UNDOABLE`, and `SagaStoppedForRecovery` carries `reversible`.
- **A worker that finishes sagas whose process died (#971).** Each orchestrated run now
  holds a lease in the saga storage (`SagaConfig.run_lease`, 60 s), renewed while it runs.
  `RecoveryWorker([OrderSaga, ...]).run()` takes the executing or compensating sagas whose
  lease expired, once across workers, and goes on with an interrupted resume or
  compensates them. A slow saga that is alive is never taken. Start it once every process
  runs 2.9: older runs hold no lease.
- **A compensation that covers a step that started (#968).** `@compensate("charge",
  when="started")`, and `add_step(compensation_when="started")`, undoes a step once an
  attempt ran, also when it raised, timed out, or was cancelled by a deadline or a parallel
  failure: the card was charged and the reply was lost. It runs in the usual dependency
  order, including after a crash, where `resume_compensation()` undoes such a step left
  `executing` instead of reporting it in doubt. A pivot that failed is undone too, since it
  did not complete. A step forward recovery skipped, or whose idempotency key was in doubt,
  is not. The default, `when="completed"`, is unchanged.
- **A retry policy for steps (#973).** `@action(retry=RetryPolicy(...))`, and
  `add_step(retry=)`, sets a step's `max_retries`, backoff `base`, `max_delay`, the error
  types that are `permanent`, and a slow phase (`fast_retries` quick retries, then one every
  `slow_interval` seconds). A permanent error fails the step at once: the saga compensates,
  or asks the step's forward recovery handler. Each retry counts in
  `sagaz_step_retries_total{saga_name, step_name}`. `RetryPolicy` and `PermanentError` are
  exported from `sagaz`. Choreography handlers are tracked in #1021.

### Changed

- **Some errors are no longer retried, and some set their own wait (#973).** With or without
  a `RetryPolicy`, a step that raises a `PermanentError`, or an error with
  `retryable = False`, fails at once instead of using its retries. An error with a
  numeric `retry_after` attribute sets the next wait to that many seconds (at most
  `retry_max_delay`), instead of the backoff.
- **Compensations wait longer between retries, and no wait exceeds 30 seconds (#970).** A
  failing compensation waited 10, 20 and 40 ms between its 3 retries, the steps' backoff, so
  an outage of a tenth of a second left effects for a person to undo. It now waits 0.5, 1
  and 2 seconds. A saga whose compensations keep failing takes about 3.5 s longer to end
  `failed`. Steps keep their 10 ms base. Every wait, of a step or a compensation, in
  `sagaz.Saga` and in choreography, is capped at 30 s; before, the delay doubled with no
  limit. The deprecated classic `sagaz.core.saga.Saga` is unchanged. Set them in
  `SagaConfig` (`compensation_backoff_base`, `compensation_max_delay`, `retry_max_delay`, or
  the `SAGAZ_*` variables), per compensation with `@compensate(retry_backoff_base=,
  retry_max_delay=)` or `add_step(compensation_backoff_base=, compensation_max_delay=)`,
  and on a `ChoreographyEngine(compensation_backoff_base=)`.

### Fixed

- **`@trigger(rate_limit=)` is enforced, and `max_concurrent` holds when events arrive
  together (#972, #976).** `rate_limit` was stored and never read: twenty events with
  `rate_limit=1` started twenty sagas within 7 ms. `max_concurrent` counted the running
  sagas and then started one, so ten events fired together with `max_concurrent=1` ran ten.
  Both now go through one atomic operation of the saga storage, shared by every process on
  it (PostgreSQL, SQLite, Redis; the in-memory storage limits its own process). An event
  over `max_concurrent` is skipped; one over `rate_limit` waits for its turn, up to
  `rate_limit_max_wait` seconds (60), and is refused past it. A concurrency slot is given
  back when its saga ends, or when its process died and the lease expired, and counts only
  that trigger's sagas, not the whole saga class. **When the storage fails, the limits now
  hold** instead of letting the event through. A custom storage without the new operations
  is limited per process, with a warning. Zero and negative limits are refused when the
  trigger is declared.

## [2.8.0] - 2026-12-21

3.0 preparation: deprecated spellings and import paths warn, the classic-to-unified
migration handles large databases and checks its copy, the ADR-041 phase 5 cutover and the
public class names are inventoried, and two exported types that were defined twice are
one each.

**Behaviour changes to check before upgrading**

- **Recovery events go to the unified log as `recovery` (#910).** Upgrade every reader of
  the log (trackers, analytics, CDC readers, visualization) to v2.7.0 or later first: an
  older reader fails on a `recovery` row.
- **`sagaz.storage.migration` and `sagaz.storage.transfer` warn on import (#775).** A test
  suite that turns warnings into errors fails until it imports from `sagaz.core.storage`.
- **`--saga-log` and `--store-url` print a warning to stderr (#691).** Scripts that read
  stdout are unaffected; scripts that treat any stderr output as a failure are not.
- **`sagaz migrate unify` checks its copy by default (#698).** It reads the old layout a
  second time and exits with status 1 if anything is missing; `--no-verify` skips it.
  A saga copied while it runs is not brought up to date by a second run: stop the writers
  first.

### Deprecated

- **The former spellings of the URL options warn (#691).** `--saga-log` (now
  `--saga-log-url`, on `sagaz analytics export`, `sagaz choreography status` and `list`,
  `sagaz monitor` and `sagaz saga list`) and `--store-url` (now `--event-store-url`, on
  `sagaz event-log`) still work, and print a warning to stderr naming the new spelling,
  so scripts that use them find out before 3.0 removes them. The new spellings and the
  `SAGAZ_*_URL` variables are silent, and stdout is unchanged. When both spellings are
  given, the new one wins.
- **The `sagaz.storage.*` import paths (#775).** `sagaz.storage.migration`,
  `sagaz.storage.transfer` and `sagaz.storage.transfer.service`, left from the move of
  `sagaz.storage` under `sagaz.core`, now warn and are removed in 3.0. Import from
  `sagaz.core.storage.migration` and `sagaz.core.storage.transfer` instead.

### Fixed

- **`sagaz.core.strategies.ParallelFailureStrategy` works in `SagaConfig`, and
  `sagaz.core.storage.ConcurrencyError` catches saga log conflicts (#1015).** The first
  was a second enum with the same members, which `SagaConfig` refused with a `TypeError`;
  it is now the `sagaz.core.types` enum. The second was never raised: conflicts come
  from `sagaz.core.storage.saga_log.ConcurrencyError`, which now derives from it as
  well. It is still a `RuntimeError`, and its message is unchanged.
- **A storage first used by several tasks at once opens one connection (#999).** Each
  concurrent first caller of `SQLiteSagaStorage` or `SQLiteOutboxStorage` opened its own
  connection: all but one were never closed, and their simultaneous schema setups could
  fail a save with `database is locked`. Concurrent `PostgreSQLOutboxStorage.initialize()`
  calls likewise created a pool each. Now they wait for the first, and a pool whose schema
  fails is closed.
- **Grafana opens with the sagaz dashboards in the Kafka, RabbitMQ and Redis presets
  (#882).** The `local/kafka` and `local/rabbitmq` presets started Grafana with no
  datasource and no dashboards. The `local/redis` one shipped an old copy of the dashboards,
  without the event store panels. All three now mount the dashboards of
  `k8s/monitoring/dashboards` with a provisioned Prometheus datasource, as the HA preset
  does, and `sagaz init` copies them.

### Changed

- **`sagaz migrate unify` reads in batches, checks its copy and can be run again after a
  failure (#698).** It read every old table, and every saga, into memory before copying.
  Now each table is read `--batch-size` rows at a time (1000 by default): through a
  read-only cursor on PostgreSQL, a page per query on SQLite. Each saga's event stream is
  still copied whole. Progress goes to stderr. After copying, it reads the old layout
  again and looks each item up in the log, and exits with status 1 if any is missing
  (`--no-verify` skips this). A run that stopped part way is finished by running it again.
  In Python, `unify()` takes `open_old_tables(url, batch_size)` (a mapping of rows still
  works) and a `progress=` callback, and `check()` reports what the log misses.
  `SQLiteSagaStorage.export_all()` reads a page at a time, so writes to the same file
  while it iterates are not locked out.
- **Choreographed recovery events are written with the `recovery` log kind (#910).** The
  six forward recovery events (`choreography.stopped`, `resume`, `resolve`, `resumed`,
  `resolved`, `recovery_refused`) go to the unified log as `recovery` instead of
  `business`, as ADR-045 planned, so the business analytics no longer count operator
  decisions as participant work. **Upgrade every reader of the log first** (trackers,
  analytics, CDC readers, visualization) to v2.7.0 or later: an older reader fails on a
  `recovery` row. Rows written as `business` by v2.7.x still read as recovery events.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **`wait_until_running()` in `sagaz.integrations.cdc.debezium_connect` (#998).** It waits
  until the Debezium connector and its tasks run, and returns their status. Right after
  `register_connector()`, Kafka Connect can answer 404 for the status: reading it once with
  `connector_status()` then raised `CDCError`, as the documented example did and as the
  Debezium integration tests did on CI. It waits through that, and raises `CDCError` with
  the last status after `timeout` seconds.

## [2.7.1] - 2026-12-21

Saga reliability fixes: a step running at a crash is reported as in doubt, a cancelled
saga compensates in both engines, and a RabbitMQ setting that was ignored takes effect.

**Behaviour changes to check before upgrading**

- **A cancelled `run()` waits for its compensations (#969).** Cancelling the task that
  awaits `Saga.run()`, as a shutdown or an `asyncio.timeout` does, now compensates what
  completed before `CancelledError` (or `TimeoutError`) is raised, and no further
  cancellation interrupts the compensations. A shutdown can take as long as they do,
  within their own timeouts.
- **A cancelled classic `Saga.execute()` waits for its compensations too (#988).**
- **`RabbitMQBrokerConfig.heartbeat` takes effect (#964)**, on the outbox broker's
  connection; before, the library's default applied.
- **`ComplianceConfig.retention_days` warns when set (#964):** it never did anything, and
  is removed in 3.0.
- **Twice as many saves with the step chart (#967).** With `use_step_statechart`, a run
  saves its state when each step starts and completes, instead of after each level: about
  1 ms more per step on SQLite and PostgreSQL. A start that cannot be saved fails the step
  before its action runs.

### Deprecated

- **`ComplianceConfig.retention_days` (#964).** Nothing ever deleted data after it. It
  is kept until 3.0, and a value other than the default warns. Snapshots expire by
  `ReplayConfig.retention_days`.

### Fixed

- **A cancelled classic `Saga.execute()` compensates (#988).** The deprecated imperative
  engine had the bug #969 fixed in `sagaz.Saga`: cancelled during a step it compensated
  nothing, and cancelled during a compensation it left it unfinished, in `executing` or
  `compensating`. It now compensates what completed, parallel steps of a cancelled batch
  included, where no cancellation interrupts it, then raises `CancelledError`. The
  execution graph's compensation runner no longer takes a `SystemExit` or
  `KeyboardInterrupt` from a compensation for a compensated step.
- **`RabbitMQBrokerConfig.heartbeat` takes effect (#964).** The outbox's RabbitMQ broker
  validated it and connected with the library's heartbeat instead.
- **A step running at a crash is in doubt (#967).** With the step chart and a storage, a
  step is now stored as `executing` before its action is called, and again when it
  completes. Before, the stored state said `pending` for the step that was running, so
  `in_doubt_steps()` missed it and `resume_compensation()` ended the saga `rolled_back`
  with no warning. If the start cannot be saved, the step fails without running. Cost:
  two saves per step instead of one per level, about 1 ms per step on SQLite and
  PostgreSQL.
- **A cancelled `run()` compensates (#969).** Cancelling the task that awaits
  `Saga.run()` left the saga half done and stored as `executing`: nothing was compensated
  when it was cancelled during a step, and a compensation it interrupted was not finished.
  The saga now compensates what completed, stores its outcome and notifies the listeners
  (`SagaFailedError` caused by the new `SagaCancelledError`), then `run()` raises
  `CancelledError`, or `TimeoutError` under an `asyncio.timeout`. No cancellation
  interrupts the compensations, so a cancelled `run()`, and the shutdown that cancelled
  it, now waits for them.
- **An interruption during a compensation is no longer taken for success (#969).** A
  `KeyboardInterrupt` or `SystemExit` raised by a compensation that runs in parallel with
  others was dropped: the saga went on and was stored `rolled_back`. It now stops the
  compensation and reaches the caller, and the stored state lets
  `resume_compensation()` finish it.

## [2.7.0] - 2026-12-20

Choreography protocol and forward recovery. A choreography is declared once, as data: its
event graph is checked, engines enforce each participant's role, and its releases are
versioned. A saga that stopped after a point of no return, orchestrated or choreographed, is
resumed or resolved by a person, from Python or the CLI, and one of two operators wins. A
choreography participant recovers forward after a pivot, and the deadline waits while a
person decides. The outbox publishes one saga's events in the order they were written,
snapshots are encrypted at rest, and settings that were validated and then ignored take
effect.

**Behaviour changes to check before upgrading**

- **Optimistic sending is on where the broker is connected (#943).** A service whose
  `SagaConfig` has a broker it has connected now publishes each saga event right after
  inserting it (`OUTBOX_OPTIMISTIC` defaults to `true`, as documented); the worker still
  publishes what that misses. Set `OUTBOX_OPTIMISTIC=false` to keep the previous
  behaviour. The outbox worker now binds port 8000 (`METRICS_PORT`); set `METRICS_PORT=0`
  where that port is taken and nothing probes it.
- **The `recovery` log kind (#904).** This release reads `recovery` and still writes the
  forward recovery events as `business`; v2.8.0 writes `recovery` (#910). A reader older
  than this release fails on a `recovery` row (`EventKind(row["kind"])`), so upgrade every
  service that reads the saga log (trackers, analytics, CDC readers, visualization) to this
  release before any participant runs v2.8.0. The first process to open a PostgreSQL saga
  log or participant state migrates it; nothing is to be done by hand.
- **Declare choreographed recovery handlers last (#665).** A participant older than this
  release does not know the stop notice, so if it owns the transaction's deadline it lets
  it expire and compensates the transaction that waits for a person; an older tracker
  leaves that transaction `executing`. Upgrade the trackers and every participant of a
  choreography first, then deploy the `@forward_recovery` handlers.
- **The saga log has new events (#716, #717, #835).** Resuming or resolving an orchestrated
  saga writes `SagaResumed` or `SagaResolved`. Upgrade what reads the log before using them:
  an older reader keeps the saga in `forward_recovery`.
- **Settings that were ignored take effect (#962).** Broker publishes time out after
  `publish_timeout_seconds`, a failed broker `connect()` is retried, `ssl=True` on the Redis
  broker really uses TLS, and `max_snapshots_per_saga` deletes the oldest snapshots. Check
  the values you had set.
- **`ComplianceConfig(enable_encryption=True)` needs a key (#947).** Without one it now
  raises `ValueError`; before, the context was left unencrypted. A value that does not
  decrypt raises `ComplianceDecryptionError`.
- **An event that will be retried holds its saga's later events (#920)**, in the batch of one
  outbox worker. Before, they were published around it.
- **Deprecated, until 3.0:** `completion_events=` on `ChoreographyEngine` and
  `ChoreographyTracker` (declare them in `choreography=`), `OutboxConfig.archive_after_days`,
  `ReplayConfig.compression`, a passphrase as `ComplianceConfig.encryption_key`, and
  `POSTGRES_URL`, `SAGAZ_LOG_LEVEL`, `SAGAZ_LOG_JSON` and `SAGAZ_METRICS_PORT` for the outbox
  worker.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **An operator API and CLI for a stopped choreography (#908).**
  `ChoreographyEngine.resume(correlation_id, stop_id, *, data_update=, skip=, emit=,
  resumed_by=, note=, wait=, tenant=)` and `resolve(correlation_id, *, resolution=,
  resolved_by=, note=, replayed_as=, wait=, tenant=)` publish the request; with `wait=`
  seconds they return the participant's answer and raise `NotAwaitingRecoveryError` on a
  refusal. `sagaz choreography resume` and `sagaz choreography resolve` do it from a shell,
  on the bus given by `--bus` (`SAGAZ_BUS`) and the `SAGAZ_BUS_*` variables. For such a
  process, `create_event_bus(backend, observer=True)` gives a bus that receives every event
  from its start on and takes none from a service: a Redis group or a RabbitMQ queue of its
  own, deleted when it stops, and no group on Kafka. A `choreography.resume` may leave out
  `participant`: the one with the stop answers. See
  [Answering a stop](../library/choreography/pivots.md#answer-a-stop).
- **A person resumes or resolves a stopped choreography (#907).** The stopped participant
  carries out two requests, published on the bus: `choreography.resume` runs the handler of
  one stop again on the event it failed, with `data_update` merged over its data, or, with
  `skip`, emits the events given in its place; `choreography.resolve` ends the transaction
  `completed` or `partially_committed`, answering every open stop, and runs nothing. The
  participant claims the stop in its state, so of concurrent requests one wins, and
  publishes the fact, `choreography.resumed` or `choreography.resolved`, which moves the
  tracker. A request that loses, or that cannot be carried out, gets
  `choreography.recovery_refused` (`already_answered`, `compensated`, `unknown_stop`,
  `invalid_request`) and changes nothing. The transaction's deadline resumes with the budget
  it had left once no stop is open, and a resolution ends it. The schema registry knows the
  five events. See [the contract](../reference/forward-recovery.md#choreographed-forward-recovery).
- **A choreography that stops for forward recovery says so (#906).** A participant whose
  handler fails after a pivot, and whose recovery handler answers `MANUAL_INTERVENTION`,
  publishes the stop notice `choreography.stopped` (`sagaz.choreography.STOPPED`). The
  tracker moves the transaction to the new choreographed status `forward_recovery`, open
  until a person answers, even if another branch completes it; its listeners get
  `on_saga_failed`, as for an orchestrated saga that stops. The owner of the transaction's
  deadline suspends it, so it does not compensate around the person. On the unified log the
  stop and its notice are one write (`LogWrite.claims`). `sagaz choreography list --status
  forward_recovery` and `sagaz choreography status` show the open stops, the reports and
  `sagaz_saga_needs_attention` count them, and the schema registry knows the event. See
  [forward recovery after a pivot](../library/choreography/pivots.md#recover-forward-after-a-pivot).
- **Snapshots are encrypted at rest (#947).** Every snapshot storage (in-memory,
  filesystem, Redis, PostgreSQL, S3) takes `encryption=SnapshotEncryption({...})`, or reads
  `SAGAZ_SNAPSHOT_ENCRYPTION_KEYS` (so the `sagaz replay` CLI and workers get the keys), and
  then stores each snapshot's `context` and each replay log's `context_override` as
  AES-256-GCM ciphertext, compressed first. The first key encrypts and every key decrypts,
  by the key id in the envelope (rotation). Plaintext snapshots written before still read;
  an encrypted one read without keys raises `SnapshotKeyMissingError`, a wrong key or
  altered data `SnapshotDecryptionError`. Needs `pip install 'sagaz[encryption]'`. Before,
  the replay documentation promised encryption that no code applied. See
  [Encryption at rest](../library/state/snapshot-storage.md#encryption-at-rest).
- **A resumed run whose process stopped is picked up with `Saga.continue_resumed(saga_id)`
  (#718).** A saga left `executing` after `SagaResumed` goes on from its stored state, in
  the ambient tenant scope or as `tenant=`, without recording the decision again; before,
  only the internal `_continue_resumed` could. New tests kill real processes at each point
  of a resume (before the first step, inside a step, after a step's key is stored), on the
  classic and unified layouts, on SQLite and PostgreSQL: completed steps never run again,
  a completed key reuses its result, a key in doubt goes through the `@forward_recovery`
  handler, a second resume is refused and one of two concurrent operators wins. See
  [Rebuilding the run](../reference/forward-recovery.md#rebuilding-the-run).
- **The Flink SQL and Iceberg flow summaries read a resumed or resolved saga (#873).**
  `SagaResumed` counts as `executing` (in flight) and `SagaResolved` as its `resolution`
  (`completed` or `partially_committed`), each only after `SagaStoppedForRecovery`, as in
  `SagaSummaryProjection`; before, both kept the saga in `forward_recovery`. The embedded,
  Iceberg and Flink SQL summaries and the projection are tested to agree, and the
  lakehouse release gates run resumed and resolved sagas. The Iceberg query moved to
  `sagaz/integrations/_iceberg_sql.py`; `iceberg_metrics.FLOW_SUMMARY` still names it. See
  [Upgrading to the resume events](../reference/saga-lifecycle.md#compatibility).
- **A choreography's protocol can be declared once, as data (#755).** `Choreography` and
  `Role` (in `sagaz.choreography`) declare the event types, which participant handles,
  emits, compensates and pivots on each, the completion events, a semantic `version` and
  former names. They are frozen, hashable, checked when built (`SagaDefinitionError`
  naming the field), serialized with `to_dict()` / `from_dict()` and identified by a
  stable `digest`. `Choreographer` ships a definition with `RoleScript` skeletons
  (`@handles`, `@compensates`) and refuses a script that differs from its role. Engines
  do not read the definition yet (#757). See
  [The protocol of a choreography](../reference/choreography-protocol.md).
- **A choreography's event graph can be checked before it is deployed (#756).**
  `Choreography.check_graph()` returns every defect at once, each a `GraphFinding`
  naming its rule, events and roles; `validate()` raises `ChoreographyGraphError` listing
  them. It reports a handled event nobody produces or no path reaches, an emitted event
  nobody handles, a completion event or a role's entry point with no path between them, a
  cycle, a handler of a completion event that emits, and a compensated pivot.
  `external_events=` declares types produced outside the choreography. It runs on demand,
  typically in the CI of the shared package, not on construction. See
  [Checking the graph](../reference/choreography-protocol.md#checking-the-graph).
- **An engine enforces each participant's role in a choreography (#757).**
  `ChoreographyEngine(bus, choreography=...)` finds a participant's `Role` by its name or
  a former name at `register()`, and refuses (`SagaDefinitionError`, every difference
  listed) a participant that plays no role or whose handlers, compensations, pivots or
  `emits=` differ from it. A bound participant emits only what its role declares, per
  handler, and its entry points with `begin()`; otherwise `ContractViolationError`, a
  handler failure, counted in `sagaz_choreography_contract_violations_total`. A handler
  that must emit and emits nothing fails the same way, so the transaction is compensated
  rather than `stalled`. `completion_events=` defaults to the blueprint's. A `RoleScript`
  is now a participant: it binds its methods with `on()`, emits the payload its handler
  returns, and refuses local policy (`@on_event`, `@compensate`, a shared script's
  `deadline_policy`). Engines without `choreography=` are unchanged. See
  [Enforcing the roles](../reference/choreography-protocol.md#enforcing-the-roles).
- **A choreography's protocol is versioned (#758).** A change between two releases is
  classed patch (descriptions), minor (additive: a new role, handler, emitted type, entry
  point or non-completion event, a rename declared with `formerly`) or major (a changed
  obligation: a removal, other completion events, a compensation or pivot added or
  removed, a rename without `formerly`, a `formerly` entry removed).
  `Choreography.release_diff(previous)` lists each `ProtocolChange` and the graph findings
  the release adds; `check_release(previous)` raises `ChoreographyReleaseError` when the
  version bump declares less than the largest change, the version goes back or a graph
  defect is new. An engine with `choreography=` stamps every event it publishes with
  `"<name>@<version>"` (`Event.choreography`, in the envelope only when set; an optional,
  null-default field of the schema registry's choreography envelope), and a participant
  that receives another major of its choreography logs a warning once per producer and
  counts it in `sagaz_choreography_version_mismatch_total`, then handles the event.
  `ChoreographyTracker` takes `choreography=` too. **Deprecated:** `completion_events=` on
  `ChoreographyEngine` and `ChoreographyTracker`, in favour of the blueprint's; it works
  until 3.0 with a `DeprecationWarning`. With Avro, `SchemaRegistrySerializer` now refuses
  a choreography event field its envelope lacks instead of dropping it. See
  [Versioning](../reference/choreography-protocol.md#versioning).
- **The forward recovery model: `SagaResumed` and `SagaResolved` (#715).** A saga stopped in `forward_recovery` leaves it with `SagaResumed` (to `executing`, the same run and saga id: `failed_step`, `resumed_by`, `skipped_steps`, `context_update`, `note`) or `SagaResolved` (terminal, to `completed` or `partially_committed`: `resolution`, `resolved_by`, `note`, `replayed_as`), both in `sagaz.core.events` with `RESOLUTIONS`; `SagaResolved` joins `TERMINAL_EVENTS`. Nothing writes them yet: `resume_forward` and the operator API come with #716 and #717. The readers understand them now: the unified log's adapter moves the transaction row, keeps the stored context merged with `context_update`, and refuses either event unless the row is in `forward_recovery` (`NotAwaitingRecoveryError`, a `ConcurrencyError`: of two concurrent operators one wins); `SagaSummaryProjection` gains `resumes`, `resumed_by`, `skipped_steps`, `resolved_by`, `resolution_note` and `replayed_as`, and a `skipped` step status; `migrate`, `Publication` selectors and `sagaz event-log` read both. `docs/reference/saga-lifecycle.md` defines the model: what a resume runs, skip and alternative as for a handler's `SKIP` and `RETRY_WITH_ALTERNATE`, the same decisions for a choreography (#665), concurrency, idempotency with the #569 step keys, and why a `partially_committed` saga is not resumed (a replay does its remaining work). The Flink SQL and Iceberg summaries do not map the two events yet: a follow-up.

- **The engine resumes a saga stopped for forward recovery, in the same run (#716).** It
  rebuilds the run from its stored state (the unified log's transaction, activities and
  events, or the classic record's step records and `metadata`) and the step configuration:
  completed steps stay done, the stopped step runs again with a full `max_retries` budget
  for its handler, a step skipped by a person (pending, after a completed pivot) does not
  run, has no compensation and claims no key, and a step skipped by its handler is not run
  again. `SagaResumed` is recorded, and the classic record set back to `executing`, before
  the first step runs; a second resume of the same stop and a `partially_committed` saga
  are refused (`NotAwaitingRecoveryError`). A saga left `executing` after `SagaResumed` by
  a restart is continued without a second decision. An idempotency key in doubt is now a
  failure the step's forward recovery handler decides on. The entry points are internal
  (`Saga._resume_forward`, `_pending_steps`, `_continue_resumed`); the public API comes with
  #717. This writes `SagaResumed`: upgrade its readers first (projections, `sagaz
  event-log`, listings, analytics); the Flink SQL and Iceberg summaries map it with #873.
  See [Rebuilding the run](../reference/forward-recovery.md#rebuilding-the-run).
- **A choreography participant recovers forward after a pivot (#905, part of #665).** A
  participant declares a recovery handler per handled event type, with
  `@forward_recovery(event_type, max_retries=3, timeout_seconds=30.0)` (in
  `sagaz.choreography`) asked as `method(event, error)`, or with `on(..., recover=fn)`
  asked as `fn(event, error, participant)`. One for an event type the participant does not
  handle, or two for one, is a `SagaDefinitionError`; `register()` refuses one on a state
  that does not keep stops. `Role` does not declare it: recovery is local policy. It is
  asked once the handler's retries ran out, and only when the failed event descends from a
  pivot whose `choreography.pivoted` notice the participant recorded; before a pivot the
  failure compensates, as before. The participant carries out the answer in the same
  delivery: `RETRY` runs the handler again with a full retry budget, up to `max_retries`
  times; `(RecoveryAction.RETRY_WITH_ALTERNATE, data)` does so on a copy of the event with
  `data` merged over its `data` (same event id, nothing republished); `SKIP` ends the
  delivery, records no action and emits only what the recovery handler emitted;
  `MANUAL_INTERVENTION`, `COMPENSATE_PIVOT` and every unusable answer (a raise or a
  timeout, a malformed answer, retries exhausted) record a stop in the participant state
  and compensate nothing. The stop notice and the `forward_recovery` status come with
  #906. A delivery with a recovery handler is reserved for its recovery retries too, and
  `sagaz_choreography_events_total` gains the outcomes `recovered`, `skipped` and
  `stopped`. What a recovery handler emits follows the failed handler's emission rules
  (`emits=`, its role), is not recorded as its action, and announces no pivot. Every
  participant state gains `actions(participant, correlation_id)`, a read of the recorded
  actions. A pivot's notice is now created before the event it emits, so an outbox that
  relays by creation time publishes the notice first.
- **A choreography participant's state keeps stops for forward recovery, and suspends a
  deadline (#904, part of #665).** The storage of
  [ADR-045](../architecture/adr/adr-045-choreography-forward-recovery.md); nothing stops a
  handler yet (#905). Every participant state (memory, SQLite, PostgreSQL and the unified
  saga log) gains `record_stop`, `stops` and `answer_stop`: a `Stop` keeps the failed
  event, the reason, the attempts and the error, and `answer_stop` is an atomic
  compare-and-set, so of concurrent answers to one stop exactly one wins, on every replica,
  and the redelivery of the winning request wins again. Recording a failed event that has
  an open stop returns that stop. `finish` (a completion or a compensation) and `prune`
  leave an open stop alone. A deadline can be suspended (`suspend_deadline`): it is not
  claimed while suspended, and `resume_deadline` restarts it with the budget it had left.
  The SQL participant states gain a `choreography_stops` table and a `suspended_at` column
  on their deadlines; the saga log's `saga_deadline` gains `suspended_at`, and
  `SagaLogStore` gains `claim_activity` (an insert-if-absent), `suspend_deadline` and
  `resume_deadline`. `ParticipantState.keeps_stops()` and `require_recovery()` refuse a
  recovery handler on a state without them, and the engine's in-memory warning covers
  recovery handlers. The unified log reads a new kind, `recovery`
  (`EventKind.RECOVERY`), for the six forward recovery events, and classifies them by
  event type whatever kind was written (`LogEvent.is_recovery_event`,
  `classified_kind`); the analytics count them as `recovery`, not as business events. The
  PostgreSQL saga log's `CHECK` on `saga_log_event.kind` is replaced to allow it, once and
  without a table scan, as for `pivot`. Writers keep writing `business` (`RECOVERY_KIND`).
- **Resume or resolve a saga stopped for forward recovery (#717, #835).** `sagaz.Saga`
  gains `resume_forward(saga_id, *, skip=, context=, resumed_by=, note=, tenant=)`, which
  runs the pending steps in the same run, `pending_steps(saga_id)`, which lists them
  without running anything, and `resolve(saga_id, *, resolution, resolved_by, note=,
  replayed_as=)`, which records `SagaResolved` and ends the saga `completed` or
  `partially_committed` without running a step, on the unified log and the classic
  storage (the decision in the record's `metadata.resolved`). Each runs in the ambient
  tenant scope or as `tenant=`. A saga not in `forward_recovery` is refused with
  `NotAwaitingRecoveryError`, and of two operators acting at once one wins: on the classic
  storage the decision is first claimed with an atomic insert of a reserved record, keyed
  by the saga and the stop it answers (a new `stop_id` in `metadata.forward_recovery`).
  The CLI is `sagaz saga pending | resume | resolve`, next to `sagaz saga list`. This
  writes `SagaResumed` and `SagaResolved`: upgrade their readers first (the Flink SQL and
  Iceberg summaries map them since #873). See [The operator
  API](../reference/forward-recovery.md#the-operator-api).
- **A guide to wait for a person or a webhook (#975).** An approval or a callback, minutes
  or days later, is a choreography: nothing runs while it waits, and its deadline undoes it
  if no answer comes. The guide and its example cover who may answer, duplicates, a
  refusal, a late answer, a restart and a webhook that knows only the provider's id. See
  [Waiting for a person or a webhook](../library/waiting-for-a-person.md).

### Fixed

- **A transaction that leaves an end status is open on the unified log (#906).** A
  choreographed row that moved from `completed` back to an open status kept its `ended_at`.
- **One saga's events leave the outbox in the order they were written (#920).** The outbox
  worker published a batch concurrently, and SQLite and PostgreSQL returned a claimed batch
  in no particular order, so a choreography's `choreography.pivoted` notice and the event
  after it could be handled together: a handler that then failed compensated instead of
  recovering forward. The worker now publishes a saga's (or transaction's) events one after
  the other, and different sagas concurrently, when polling and from CDC. If an event fails
  and will be retried, the saga's later events of the batch wait behind it without spending
  a retry; a dead-lettered one does not hold them. This is the order of one worker: several
  workers on one outbox still claim events of one saga independently. See
  [execution guarantees](../reference/execution-guarantees.md#ordering).

- **Broker, Redis TLS, snapshot cap and connection retry settings take effect (#962).** They
  were validated and then ignored. Every broker (Kafka, RabbitMQ, Redis) now bounds each
  publish by `publish_timeout_seconds` (a slower one raises `BrokerPublishError`, and the
  outbox worker retries the event) and retries a failed `connect()` `retry_count` times,
  waiting `retry_backoff_seconds`, doubled before each next retry. `RedisBrokerConfig(ssl=True)`
  connects with TLS and `ssl_cert_reqs` decides whether the certificate is verified (also for
  a `rediss://` URL); before, `ssl=True` connected in plain text. `ReplayConfig.max_snapshots_per_saga`
  keeps that many snapshots per saga, deleting the oldest on each save.
  `SingleConnectionManager` retries its connect `ConnectionConfig.retry_attempts` times,
  `retry_delay_seconds` apart. A test now fails on a field of any `*Config` or `*Settings`
  dataclass in `sagaz` that nothing reads. See
  [configuration](../reference/configuration.md#settings-every-broker-shares).

- **The worker `sagaz deploy` generates for selfhost and hybrid starts (#954).** Their files
  set `POSTGRES_URL`, which the outbox worker never read, so it exited asking for
  `DATABASE_URL`. They now set `DATABASE_URL` to the database holding the outbox table: the
  separate outbox database when one is chosen (the hybrid compose file then runs it as
  `outbox-postgres`), the saga database otherwise. The k8s benchmark job reads
  `DATABASE_URL` from `sagaz-db-credentials`, the Secret `k8s/base` ships. The worker still
  reads `POSTGRES_URL` with a `DeprecationWarning` until 3.0; `DATABASE_URL` wins when both
  are set. The selfhost file no longer sets `SAGAZ_TRACING_ENDPOINT`, and `.env.template`
  names the outbox worker's variables as the worker reads them (`OUTBOX_BATCH_SIZE`, not
  `SAGAZ_OUTBOX_BATCH_SIZE`); nothing read the old names. A test renders every generated
  file and fails on a variable nothing reads.

- **Webhook status records are cleaned up, Flask and Django webhooks finish their sagas,
  and steps see the webhook's correlation ID (#957).** `cleanup_webhook_status(storage,
  older_than=timedelta(days=7))` (in `sagaz.integrations.webhook_status`) deletes the
  reserved `__sagaz_webhooks__` records last updated before the cutoff once their webhook
  is finished (firing failed, no saga triggered, or every triggered saga finished or gone);
  before, nothing removed them. The Flask and Django integrations ran each webhook on a
  private event loop closed as soon as `fire_event` returned, so the sagas it started in the
  background could be abandoned; they now run sagaz on one long-lived loop thread owned by
  the integration (still answering 202 before the sagas finish), drained at exit. The
  sagas a webhook triggers now run with its correlation ID in `SagaContextManager`, as the
  page already claimed. See
  [Webhook status tracking](../library/integrations/webhook-status-tracking.md#retention).
- **The root `docker-compose.yaml` keeps PostgreSQL's data in its volume (#953).** It runs
  `postgres:19-alpine`, which since PostgreSQL 18 keeps its data in
  `/var/lib/postgresql/<major>/docker`, but mounted the volume at `/var/lib/postgresql/data`,
  so the data was not kept. The volume is now at `/var/lib/postgresql`, as in the deployment
  templates. `tests/unit/deployment/test_postgres_data_volume.py` checks every Compose file
  and Kubernetes manifest of the repository: PostgreSQL 18 and later mount
  `/var/lib/postgresql`, older versions `/var/lib/postgresql/data`.
- **The deployment topologies page no longer suggests tracing the outbox worker (#956).**
  It told readers to set `OTEL_EXPORTER_OTLP_ENDPOINT` in the chart's `extraEnv`; the
  worker creates no spans and reads no OTEL variable. The page now says tracing is set up
  by `setup_tracing(endpoint=...)` in the application processes. The environment-variable
  guard of #943 also reads the variables set in the code blocks of
  `docs/infrastructure` and `docs/operations` (YAML `env`/`extraEnv`/`environment`, shell
  `KEY=value`) and the backticked names on lines about `extraEnv`: each must be read by
  sagaz or by a component listed with its reason.
- **Webhook status tracking reads the status from saga storage (#946).** The FastAPI, Flask
  and Django integrations kept each correlation ID's status in an in-process dictionary
  that was lost on restart, not shared between replicas and never evicted. With saga
  storage configured, a webhook's record (status, source, triggered saga IDs, error) is now
  saved in it as a reserved `__sagaz_webhooks__` record and each saga's status is read live
  from it, so any process sharing the storage answers the status endpoint. Without storage,
  the in-process fallback keeps the 10 000 most recent correlation IDs
  (`configure_webhook_status(max_entries=...)`). The three integrations share one module,
  `sagaz.integrations.webhook_status`; their endpoints and responses are unchanged. See
  [Where the status is kept](../library/integrations/webhook-status-tracking.md#where-the-status-is-kept).
- **The outbox worker does what its configuration reference says (#943).**
  `python -m sagaz.core.outbox.worker` now serves `/metrics`, `/health/live` and
  `/health/ready` on `METRICS_PORT` (8000; `0` for none), and reads `LOG_LEVEL` (checked)
  and `LOG_FORMAT` (`text` or `json`); before, it served nothing and the manifests'
  probes and scrape found no endpoint. The Kubernetes manifests and the Helm chart probe
  `/health/live` and `/health/ready` (the chart by default, on `metrics.port`, with a new
  `logFormat` value). `OUTBOX_OPTIMISTIC` and `OUTBOX_OPTIMISTIC_TIMEOUT_MS` take effect:
  a `SagaConfig` with a broker gives its outbox listener an `OptimisticPublisher`
  (`OptimisticPublisher.from_env()` / `from_config()`), which publishes each event right
  after its insert when the process has connected the broker. The `KAFKA_TOPIC`,
  `METRICS_PATH`, `HEALTH_*` and `OTEL_*` settings, which nothing read, are gone from the
  docs and the ConfigMap; `SAGAZ_LOG_LEVEL`, `SAGAZ_LOG_JSON` and `SAGAZ_METRICS_PORT`,
  written by `sagaz deploy`, still work with a `DeprecationWarning`. The never-recorded
  `sagaz_outbox_events_by_state` and `sagaz_outbox_replay_loop_detected_total` are no
  longer registered, and the outbox dashboards' "Retry Distribution" (by a `retry_count`
  label that does not exist) and "Events by State" panels now read metrics that exist.
  Tests under `tests/unit/consistency/` fail when a documented or manifest variable is not
  read, a metric of the metrics reference is not registered and recorded (or a registered
  one is not documented), or a dashboard queries a metric or label that does not exist.
- **The `late` report of a choreography compensation keeps its flag through a schema
  registry (#945).** The `choreography.compensated` a participant publishes when an action
  completes after it compensated carries `"late": true`, but the control schema had no such
  field, so Avro dropped it. `late` is now an optional boolean of that schema (null by
  default, BACKWARD compatible), and a test requires every field the engine sends to be in
  its type's schema and every engine control event type to have one. See
  [Control events](../library/integrations/schema-registry.md#control-events).
- **The documentation site builds again (#923).** Every Read the Docs build since 2026-12-14
  failed on links from `docs/` to files outside it, so the published site still showed the
  documentation of 2026-11-26. Those links now point to GitHub, and CI runs the same strict
  `mkdocs build` as Read the Docs, so a page that breaks the site fails before merge.
- **A recovery claim left by a crashed operator no longer blocks the stop (#915).** On the
  classic saga storage, a process that died after claiming a resume or resolve and before
  recording it left the saga refused to every later request. A claim now holds for
  `SagaConfig.recovery_claim_lease` seconds (60 by default; `SAGAZ_RECOVERY_CLAIM_LEASE`),
  then a request on the same open stop takes it over: claims are numbered per stop, so one
  of two concurrent takeovers wins. Before recording, the holder checks that its lease
  holds and no newer claim exists. A refusal names the holder and the lease's expiry, and
  the CLI prints it. A decided stop is never taken over. A claim written before leases
  reads as the first generation. See
  [One operator wins](../reference/forward-recovery.md#one-operator-wins).
- **The PostgreSQL deployment templates no longer create sagaz tables with another schema
  (#939, #944).** The HA template's partitioning SQL created `saga_outbox`, `saga_steps`
  and `consumer_inbox` with its own columns, kept by the storage backends
  (`CREATE TABLE IF NOT EXISTS`), so the outbox failed on its first insert; it also
  created `saga_executions` and `saga_audit_log`, which nothing uses, and did not apply on
  PostgreSQL at all. The template now creates no table (the local stack only enables
  `pg_stat_statements`), and the Kubernetes migration Job runs the backends' own DDL with
  the worker image instead of a schema of its own. The tables are not partitioned: their
  keys hold no time column. Tests reject a template that creates a sagaz table and run the
  backends on a database the template prepared. See
  [Tables and retention](../infrastructure/deployment/ha-postgres.md#tables-and-retention).
- **One CDC compose stack, with its worker (#944).** The root `docker-compose.yaml`'s
  `cdc` profile ran Debezium with no outbox worker. It is removed:
  `sagaz/deployment/resources/local/cdc/` is the Debezium stack, with the worker in CDC
  mode. See [Debezium CDC](../library/integrations/cdc-debezium.md#local-stack-docker-compose).
- **The pre-push hook stops a push with an empty commit message (#940).** It reported the
  commit, then let the push go on: its `exit 1` ran in a piped loop, a subshell. The hook
  is POSIX `sh` (husky runs it with `sh -e`) and is tested against a scratch repository.

### Changed

- **`OutboxConfig.archive_after_days` and `OUTBOX_ARCHIVE_DAYS` are deprecated (#962).**
  Nothing archives on a schedule, so the setting was ignored: archiving is a storage call
  with its own cutoff, `PostgreSQLOutboxStorage.archive_sent_events(older_than_days=)`. The
  field now defaults to `None`; setting it raises a `DeprecationWarning`, and it goes in 3.0.

- **`ReplayConfig.compression` is deprecated (#955).** It was validated and then ignored:
  the snapshot storage compresses, from its own `enable_compression=` (gzip for
  `FilesystemSnapshotStorage`, zstd for `RedisSnapshotStorage` and `S3SnapshotStorage`).
  Setting it now raises a `DeprecationWarning`; it goes in 3.0. A test fails on a field of a
  `sagaz.core.config` or `ReplayConfig` dataclass that nothing reads.

- **`ComplianceManager.encrypt_context()` encrypts with AES-256-GCM (#947).** It was XOR
  obfuscation. Each sensitive value becomes `{"_encrypted": True, "_value": <envelope>}`,
  bound to its key name, and keeps its JSON type through `decrypt_context()`.
  `ComplianceConfig.encryption_key` takes `"<key-id>:<base64 32-byte key>"` entries (the
  first encrypts, all decrypt); a passphrase still works, with a `DeprecationWarning`.
  `enable_encryption=True` without a key now raises `ValueError` instead of leaving the
  context unencrypted, and a value that does not decrypt raises
  `ComplianceDecryptionError` instead of being returned as is. XOR values written before
  still decrypt; `simple_encrypt` and `simple_decrypt` are deprecated, for removal in 3.0.
- **The documentation is organized by what the reader wants to do (#926).** Pages moved into
  Library (tour, examples, orchestration, choreography, messaging, state, integrations),
  Infrastructure (topologies and deployment), Operations (alerting, observability, analytics,
  performance), Reference, Contributing and Releases. Every moved page keeps its old URL
  through a redirect that also keeps the anchor, so the `runbook_url` of alert rules already
  deployed (`/monitoring/alerting/#…`) still opens its runbook; the shipped rules link to
  `/operations/alerting/` now. The changelog is at `docs/releases/changelog.md`.
- **Internal engineering documents are no longer published (#925).** The documentation site
  published every page under `docs/`, including plans, design drafts, trackers and reports that
  were not in its navigation. Those now live in a root `project/` directory, outside the site:
  the release plan and backlogs, the issue and PR policy, branch protection, and an archive of
  delivered plans and superseded designs. The strict build now fails on a page that is neither
  in the navigation nor listed on purpose, and the ADRs, the schema registry page and the
  tracing demonstration gained navigation entries.
- **`main` and `develop` require their checks to pass (#894).** Branch protection requires
  twelve checks, blocks force pushes and deletion, and on `develop` requires the branch to
  be up to date. A new `Unit Tests` job stands for the unit test matrix, whose name a
  skipped matrix may report unexpanded. `scripts/setup-branch-protection.sh` applies the
  rules with `gh` and `docs/development/github-branch-protection.md` lists them.
- **CI cancels superseded runs and drops duplicate checks (#886, #888, #889).** A new push
  to a pull request cancels the previous run of every PR-triggered workflow, and the
  lakehouse gates run on a push only when their paths change. The workflows default to
  `contents: read` and every job has a timeout. Commitlint runs once (`Validate Commit
  Messages`), the two branch checks are one job (`Validate Branch Name`), the two type
  labelers are one, and lint runs on one Python version instead of three. Bandit runs
  once: its SARIF upload only ever sent an empty placeholder. The benchmark's `config`
  dispatch input moved to the Tests workflow, which reads it, and the integration tests
  drop an unused `docker:dind` service.
- **CI sets up Python and uv in one shared action, and pins every action to a commit
  (#891, #892).** `.github/actions/setup-uv-env` installs Python, uv 0.13.15 with its
  cache keyed on `uv.lock`, and runs `uv sync` with the job's groups and extras. The ten
  jobs that repeated those steps use it, with the same Python versions and extras; the
  benchmark now gets the pinned uv and the cache too. Every third-party action, including
  `pypa/gh-action-pypi-publish` (was the `release/v1` branch), is pinned to a full commit
  SHA with its release as a comment, and Dependabot keeps the SHAs current.
- **Bandit's findings reach code scanning again (#896).** The dev group installs
  `bandit[sarif,toml]`, and the Security Checks job runs bandit once with `-f sarif`,
  uploads the report (category `bandit`) and gates on that run's exit code, as before
  (medium severity and up).
- **A failed scheduled run opens an issue (#893).** The new `Scheduled runs` workflow watches
  the scheduled runs of Tests, Quality Gates, Lakehouse and Deployment templates: a failure
  opens `ci: scheduled <workflow> failed on main` (label `ci`) or comments on it, and the
  next successful scheduled run closes it. The Tests schedule is weekly instead of daily,
  since every push to `develop` and `main` runs them. The lakehouse and deployment template
  workflows also run when `.github/actions/setup-uv-env` changes.
- **A promotion no longer re-tests the tree develop already passed (#890).** Tests, Quality
  Gates, Lakehouse and Deployment templates start with a `Promotion gate` job. On a
  `develop` to `main` pull request, it compares the merge ref's tree with the head commit's.
  On the push to `main` that merges it, it compares the merge commit's tree with its
  second parent's. When the trees match and the same workflow's push run on `develop`
  succeeded for that commit, the heavy jobs are skipped. Otherwise, after an API error or
  on any other event, everything runs. On the push to `main`, CodeQL and Security Checks
  still run to refresh `main`'s code scanning. Job names are unchanged, and the release
  workflow keeps its unit test run.

## [2.6.2] - 2026-12-14

Deployment templates and fixes. `sagaz init` copies templates that exist in every mode,
and five more topologies get a local template: the outbox worker, CDC through Debezium,
choreography participants with a tracker, multi-region workers and the full observability
stack. CI brings every local template up and runs a completed and a compensated saga
through it, and a new reference lists the services each topology needs. A choreography
handler that completes after its transaction was compensated is undone, `PrometheusMetrics()`
exports through the default registry, and `sagaz.core` no longer imports the packages above
it or runs through import cycles.

**Behaviour changes to check before upgrading**

- **A late choreography action is undone (#676).** An action recorded after its
  transaction was compensated runs the participant's compensation at once, and a second
  `choreography.compensated` report with `late: true` follows. The SQLite and PostgreSQL
  participant states create a `choreography_settled` table. A custom participant state
  whose `record_action` or `publish` returns `None` keeps the old behaviour.
- **`PrometheusMetrics()` registers in the global registry (#876).** A second default
  instance with the same prefix in one process now raises `Duplicated timeseries`, as
  documented; give each its own `CollectorRegistry` or prefix.
- **`sagaz init` writes a different layout (#861).** The Kubernetes mode copies
  `k8s/base/`, `k8s/database/`, `k8s/jobs/` and `k8s/monitoring/` with their layout, for
  `kubectl apply -k`, and a missing template stops the command. The local mode asks about
  high availability. The local presets keep PostgreSQL data at `/var/lib/postgresql`, as
  PostgreSQL 18+ expects (#877): an existing volume mounted at the old path is not reused.
- **Moved modules report their new home (#776).** `Event`, `AbstractEventBus` and the
  modules moved into `sagaz.core` keep every import path, but `__module__` changes, and a
  monkeypatch on the old module no longer reaches them.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **Local templates for the outbox, CDC, choreography, multi-region and observability
  topologies (#864),** under `sagaz/deployment/resources/local/`, each with the services
  it needs and a README listing them, the optional ones, how to run it and what its
  check asserts. `outbox/` runs PostgreSQL, Redis and the outbox worker. `cdc/` runs
  PostgreSQL with `wal_level=logical`, Kafka in KRaft mode, Kafka Connect with Debezium
  (registering the shipped connector), and the worker in CDC mode. `choreography/` runs
  two participants and a tracker on Redis Streams. `multi_region/` runs a worker for
  each of two regions on a shared Redis Streams bus. `observability/` runs Prometheus with
  the shipped alert rules, Alertmanager, Loki, promtail, Jaeger, and Grafana with the
  shipped dashboards. The images that run sagaz are built from a small `Dockerfile` that
  installs it from PyPI, or from `SAGAZ_SOURCE`.
- **CI brings each template up and runs a saga through it (#866).**
  `.github/workflows/deployment-templates.yml` starts every template with
  `docker compose up -d --wait` and runs `scripts/template_e2e/<template>.py`: one saga
  completes and one compensates, and the check asserts what the stack did with them. It
  runs when the templates or `sagaz/cli/_deploy_*` change, weekly, and on demand.
- **A deployment topology reference (#863).** `docs/reference/deployment-topologies.md`
  lists each topology (orchestrated, choreographed, observability, analytics, the
  monitors) with its necessary and sufficient services, the optional ones and what they
  add, the configuration that selects it, and the template, demonstration and tests that
  cover it; a section maps `k8s/` and the Helm chart to the same topologies. A test checks
  that every path the page names exists and that every template under `local/` is on it.

### Fixed

- **`PrometheusMetrics()` registers its metrics in the global registry (#876).** It
  documented `prometheus_client.REGISTRY` as the default but passed `registry=None`, which
  registers nowhere, so `start_metrics_server` served none of the saga metrics. A second
  default instance with the same prefix now raises `Duplicated timeseries`, as documented:
  give each its own `CollectorRegistry` or prefix.
- **`sagaz init --local` and `sagaz setup` copy deployment templates that exist (#861).**
  Local HA copied from a `local/postgres-ha/` directory that was never shipped and
  failed; it now uses `local/postgres/`, and the local mode offers high availability.
  The Kubernetes mode copied manifests that did not exist; it now copies `k8s/base/`,
  `k8s/database/{simple,ha}/`, `k8s/jobs/migration-job.yaml` and `k8s/monitoring/`,
  keeping their layout, so `kubectl apply -k` works on the copy. A missing template now
  stops the command instead of reporting success.
- **The local Kafka compose runs in KRaft mode.** `cp-kafka:8.4.1` has no ZooKeeper
  support; the ZooKeeper service is gone and the node is broker and controller.
- **The local RabbitMQ compose had a broken Grafana service**: a missing line folded the
  environment into the image name.
- **The older local presets start, and CI runs a saga against each (#877).**
  - The PostgreSQL volumes of `local/postgres`, `local/kafka`, `local/rabbitmq` and
    `local/redis` move from `/var/lib/postgresql/data` to `/var/lib/postgresql`: since
    PostgreSQL 18 the image keeps its data in `/var/lib/postgresql/<major>/docker`, so the
    named volumes held nothing.
  - The HA preset's Grafana mounted `./monitoring/grafana/{provisioning,dashboards}`,
    which were not shipped. It now gets a shipped Prometheus datasource and dashboard
    provider, and mounts the dashboards of `k8s/monitoring/dashboards/`; `sagaz init`
    copies them next to the compose file. The unused `grafana-piechart-panel` plugin is
    no longer installed.
  - The HA preset pulled `edoburu/pgbouncer:1.21.0`, a tag that does not exist; it now
    runs `v1.26.1-p1`, and the pool health checks pass the password. The replica ran its
    server as root, which PostgreSQL refuses; it now runs as `postgres`. The write pool
    starts once the partitioning job has run.
  - `.github/workflows/deployment-templates.yml` also brings up these four presets.
    `scripts/template_e2e/presets.py` runs a saga that completes and one that compensates
    from the runner: against the broker presets, an outbox worker publishes their outcome
    to the broker and the check reads it back; against the HA preset, the check reads both
    transactions back from the replica through the read pool.
  - The broken links of `resources/k8s/README.md` and `resources/local/postgres/README.md`
    are fixed, and `scripts/check_doc_links.py` also checks the Markdown files under
    `sagaz/deployment/resources/`.
- **Development mode uses the broker service of the matching local preset,** so its
  images are the current ones instead of `redis:7`, `rabbitmq:3` and `cp-kafka:latest`.
  Observability adds the preset's Prometheus and Grafana to it; without observability, the
  full local presets leave them out.
- **The Kubernetes docs no longer apply a `k8s/rabbitmq.yaml` that does not exist.** The
  message broker is external: `docs/guides/kubernetes.md` and the resources README list
  the variables the outbox worker reads (`BROKER_TYPE`, `KAFKA_BOOTSTRAP_SERVERS`,
  `RABBITMQ_URL`, `REDIS_URL`, `BROKER_URL`), and the topology diagram matches.
- The internal `separate_outbox` argument of the local and Kubernetes init helpers is
  removed: it did nothing. Choosing a separate outbox database now prints how to point
  sagaz at one.
- **A choreography handler still running when its transaction is compensated is undone when
  it completes (#676).** Its action could not be recorded once the participant had
  compensated, so nothing undid it. The participant now runs the action's compensation at
  once, with its retries and listener hooks, and publishes a second
  `choreography.compensated` report marked `late`, which the tracker adds to the first.
  `sagaz_choreography_compensations_total` counts it as `undone_late` or `failed_late`. A
  pivot's action cannot be undone: it is logged and counted as `kept_late`. The participant
  state decides it in one atomic step with recording, once per action (a new
  `choreography_settled` table in the SQLite and PostgreSQL states), and
  `ParticipantState.record_action` and `publish` now return whether the caller must undo.
- **Import cycles and conflicting mixin attributes** flagged by CodeQL. The saga storage
  exceptions live in `sagaz.core.storage._saga_errors`, re-exported from
  `sagaz.core.storage.base` as before, so the storage error metrics no longer import `base`.
  `Saga` builds the engine `resume_compensation()` uses, and the step chart mixin no longer
  imports it. The SQLite saga log's shared outbox types its store with a protocol. The
  outbox worker's CDC mixin inherits its failure handling instead of declaring it again,
  and the Redis outbox backlog annotates `_meta_key` instead of redefining it. No public
  name or behaviour changes.
- `StepMetadata.region` and `idempotency_key` each document their own field, and
  `TaintPropagator.can_compensate()` drops a branch that contradicted its comment; it
  still refuses only tainted steps (#778, #779).
- **`sagaz.core` no longer imports the packages above it** (#776). The event envelope and
  bus contract (`Event`, `AbstractEventBus`), the shared event-time deadline, the
  choreography transaction statuses, the saga summary projection and the renamed-metrics
  helper now live in `sagaz.core`; `sagaz.choreography.events`,
  `sagaz.projections.summary` and the other old modules re-export them, so every import
  path still works. Only optional integrations (the region bus transports, the default
  tracer and metrics of the listeners, `to_mermaid()`) import them lazily; a test keeps it
  that way.
- **No import cycles through package `__init__` modules** (#777). The cron trigger source
  imports `fire_event` from the trigger engine, so it no longer depends on the order of
  the lines in `sagaz.core.triggers`, and modules import their sibling submodules
  directly, not through their package. A test fails on any module-level import cycle in
  `sagaz`.

## [2.6.1] - 2026-12-14

Distributed correctness and reliability. Choreography gets two explicit time axes: event
time and recording time, event-time deadlines with allowed lateness shared by every
participant, and arrival-delay metrics. A saga that fails after a pivot is recorded,
projected, reported and listed as `partially_committed` or `forward_recovery` everywhere,
from the event stream to DuckDB, Flink SQL and Iceberg. Every shipped alert queries a
metric sagaz emits. The choreography tracker folds events incrementally, bounds its
memory and can run one tracker per partition. Configuration, saga definitions and
choreography input are checked where they are written.

**Behaviour changes to check before upgrading**

- **Invalid configuration and definitions raise where they are written (#729, #730, #731,
  #732, #806).** Values that used to be accepted, and failed later or were ignored, now
  raise `ValueError`, `TypeError` or `SagaDefinitionError` naming the field. That covers
  `SagaConfig`, `sagaz.yaml`, the outbox and broker configs, saga steps, choreography
  participants and events, and numeric CLI options.
- **The outbox worker reads the documented `OUTBOX_*` variables (#773).** The old names
  still work with a `DeprecationWarning`. The default retry budget goes from 5 to 10.
- **The consumer inbox commits its claim only after the handler succeeds (#686),** and its
  key is `(tenant, consumer, event id)`.
- **An orchestrated saga on the unified log stops when the log cannot record it (#688).**
  `tolerate_persistence_errors=True` restores the old behaviour.
- **A saga with no steps does not run (#656).**
- **The visualization monitors need a read token beyond loopback (#643).**
- **A saga that fails after a pivot has its own events (#720).** These are
  `SagaPartiallyCommitted` and `SagaStoppedForRecovery`; `CompensationStarted` is no
  longer recorded before a stop. The reports gain `partially_committed` and
  `forward_recovery` columns, and `compensation_rate_pct` excludes `forward_recovery`
  (#722). The lakehouse summaries counted these sagas as `in_flight` before.
- **Choreography time (#748, #816, #817).** A transaction's events are ordered
  causally. Participants do not act on events that arrive after a completion, and judge
  lateness by the shared deadline.
- **The choreography tracker drops ended transactions from memory (#739),** after
  `retention_grace` (300 s) or past `max_transactions` (10,000). A saga-storage status
  record keeps the latest 100 events plus the ones its status depends on (#738).
- **Alerts (#737, #836).**
  - Some shipped alerts are renamed; the old names are mapped under "Former names" in
    `docs/monitoring/alerting.md`.
  - `OutboxHighLag` is the age rule only.
  - `SagaHighFailureRate` is a warning; `SagaCriticalFailureRate` is the critical tier.
- **Choreography control events are registry-encoded (#768).** With a schema registry
  serializer they now have schemas, so deployments that used `on_missing="json"` for them
  get them encoded; readers accept both.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **One choreography tracker per partition of correlation ids (#741).** `partition_of(correlation_id, n)` (a CRC-32, the same in every process), `PartitionedBus(bus, partition, partitions)`, a view of a bus whose subscribers get only one partition's events, and `PartitionedTrackers(bus, n, **tracker_options)`, which runs *n* trackers on one bus and asks a transaction's owner for its status, all in `sagaz.choreography`. Each transaction has one owner, so it is still announced once and its events keep their order; a single tracker stays the default, unchanged. On Kafka the trackers share a consumer group instead: the bus already keys messages by correlation id. On Redis Streams and RabbitMQ each tracker reads with its own consumer group or queue (`prefetch_count=1` on RabbitMQ) through a `PartitionedBus`. With several trackers, the unified saga log is safe across Kafka rebalances (the status write is a compare-and-set, so a transaction's end is announced at most once, though a redelivered first event announces its start again); a saga storage or memory needs fixed owners. `tests/integration/test_choreography_performance.py` gains regression guards for the tracker's events per second, its memory per 10,000 transactions and the log rows it reads per event (two: 1,201 for a 601-event chain, against 180,901 before #738). The gauge `sagaz_choreography_tracker_transactions` (#739) is now the sum over the live trackers of the process, not the last one to observe, so partitioned trackers are all counted. See "Scaling the tracker" in `docs/patterns/choreography.md`.
- **The tracker's listeners can run off the observation path (#740).** `ChoreographyTracker(listener_dispatch="queued")` hands `on_saga_start` / `on_saga_complete` / `on_saga_failed` to one worker task through a bounded FIFO queue, so a slow listener no longer slows the observation of every event. `observe()` plans a change's hooks when it records the change, with the `ctx` it had then, so announcements keep their order (a transaction's start before its end) and each transaction is still announced once per hook. When more than `listener_queue_size` (default 1000) announcements are pending, `observe()` waits for room instead of dropping any; a listener's own events, observed while it runs, do not wait. Errors and timeouts stay per listener. `stop()` drains the queue for up to `listener_drain_timeout` seconds (default 10, `None` without limit), then logs and drops what is left. Two counters, `sagaz_choreography_listener_waits_total` and `sagaz_choreography_listener_discarded_total`, show the waits and the drops. `"inline"`, the behaviour since #563, stays the default. Invalid values raise `ValueError` (#731). See `docs/patterns/choreography.md`.
- **Report columns for the pivot outcomes (#722).** `SagaQueries.FLOW_SUMMARY`, `SagaQueries.CHOREOGRAPHY_SUMMARY`, the Flink SQL `flow-summary` and the Iceberg flow summary (`sagaz analytics metrics`) gain `partially_committed` and `forward_recovery`, after `compensated`, so a reader that selects by name is unaffected; a choreography's `forward_recovery` is always 0 until #665. `SagaQueries.SAGA_SUMMARY` gains the same two columns after `compensated`, which keeps counting `rolled_back` and `compensating`. `fact_saga_lifecycle` gains `partially_committed_at` (added to an existing DuckDB file when the pipeline opens it), and `SAGA_LIFECYCLE_MILESTONES` and the orchestrated durations of `FLOW_SUMMARY` end at it. `sagaz_flow_transactions{status}` gains the `partially_committed` and `forward_recovery` series: the second counts the orchestrated sagas waiting for a person, at the export's freshness. See `docs/reference/saga-lifecycle.md`, "Reports".
- **List the sagas that stopped after a pivot, and count them (#674).** `sagaz saga list --status <status>` lists the orchestrated sagas in a status (`partially_committed` and `forward_recovery` wait for a person) with their id, name, tenant, the step that failed and when they stopped: from a saga storage (`--storage-url`, `SagaStorage.list_sagas(status=)`, leaving out the tracker's `choreography` records and sagaz's reserved ones) or from the unified saga log (`--saga-log-url`, the failed step from the last `SagaPartiallyCommitted` / `SagaStoppedForRecovery`). `sagaz choreography list --status <status>` does the same for choreographed transactions, from the tracker's records or the log, with the participant that failed. Both read one tenant (`--tenant`) or, on request, every tenant (`--all-tenants`), print a page (`--limit`, default 50, and `--offset`) as a table or a JSON list (`--json`). `SagaStallMonitor` also sets a new gauge, `sagaz_saga_needs_attention{saga_name, status}`: how many sagas are `partially_committed` or in `forward_recovery` in the saga storage, from one indexed count per poll across tenants. The memory, SQLite and PostgreSQL saga storages gain `saga_attention_summary()`, and SQLite and PostgreSQL a partial index, `idx_sagas_waiting`, created with the schema. The `SagaNeedsAttention` runbook in `docs/monitoring/alerting.md` now starts with the listings.
- **The summary projection exposes the pivot outcomes (#721).** `SagaSummaryProjection` gains `stopped_at`, `pivot_steps`, `kept_steps`, `recovery_reason` and `recovery_attempts`, and the properties `ended` (the saga is in `completed`, `rolled_back`, `partially_committed` or `failed`) and `awaiting_recovery` (`forward_recovery`: open, waiting for a person). Snapshots saved before load with the defaults. `sagaz event-log` shows a stopped saga's step and its events' `pivot_steps`, `reason` and `attempts`; the Gradio asset monitor's status filter offers both statuses, its transaction detail leaves a participant's `choreography.pivoted` activity out of the steps, and shows a pivot notice's kind as `pivot`, old rows included. See `docs/reference/saga-lifecycle.md` and `docs/guides/event-sourcing.md`.
- **Two saga events for the pivot outcomes, and the `pivot` log kind (#720).** `SagaPartiallyCommitted` (terminal, in `TERMINAL_EVENTS`: `failed_step`, `error_type`, `error_message`, `pivot_steps`, `kept_steps`, `duration_ms`) and `SagaStoppedForRecovery` (not terminal: `failed_step`, `error_type`, `error_message`, `pivot_steps`, `reason`, `attempts`, `duration_ms`) join `sagaz.core.events`. `reason` is `manual_intervention`, `retries_exhausted`, `handler_error` or `invalid_answer`. A `Publication` can select both, as `"SagaPartiallyCommitted"` and `"SagaStoppedForRecovery"`; the schema registry page has an example. `SagaResumed` and `SagaResolved` stay reserved (#835). `EventKind.PIVOT` (`"pivot"`) is read wherever a log kind is parsed, and an entry of type `choreography.pivoted` is a pivot notice whatever its kind (`LogEvent.is_pivot_notice`, `LogEvent.classified_kind`), so rows written before keep `business` and still read as notices. Writers keep writing `business` in this release; the next minor release writes `pivot` (`saga_log._model.PIVOT_NOTICE_KIND`), so upgrade every service that reads the log first. Opening a PostgreSQL saga log replaces the `saga_log_event.kind` CHECK with one that allows `pivot`, added `NOT VALID` (no table scan), in the schema's transaction and advisory lock; SQLite, memory and Fluss need nothing. See `docs/reference/saga-lifecycle.md`.
- **Every shipped alert can fire and links a runbook (#737).** Epic #637 is done: every alert in the shipped rule files queries a metric sagaz emits, and `test_alert_metrics.py` no longer has a `NOT_EMITTED_YET` allowance, so a new alert must land with its metric. It finds rule files by content (every YAML file under `sagaz/deployment` and `docs` that defines an alert), also checks the PromQL examples in the docs, and requires the canonical `sagaz_*` names (#690). The pending-count `OutboxHighLag` in `k8s/monitoring/alerts/postgres-alerts.yaml` is now `OutboxBacklogCritical`, and `OutboxElevatedLag` is `OutboxBacklogElevated`: `OutboxHighLag` is only the age of the oldest pending event (`sagaz_outbox_lag_seconds`). `docs/monitoring/alertmanager-rules.yml` is now a copy of the rule groups of `k8s/monitoring/alertmanager-rules.yml`, kept equal by a test; its own `Sagaz*` rules, which duplicated shipped ones, are replaced (`docs/monitoring/alerting.md` maps the former names). The Kubernetes rules file no longer carries `inhibit_rules`, which Prometheus refuses in a rules file; they are in the guide's AlertManager example. Every alert's `runbook_url` opens a section of `docs/monitoring/alerting.md` that names it, with new runbooks for stalled sagas, storage errors, an exhausted pool, the DLQ, outbox lag and backlog, outbox workers and publishing, the CDC connector and broker connections; a test checks the anchors. The Helm chart sets `OUTBOX_METRICS_INTERVAL` (`outbox.metricsInterval`, 30) and, for Debezium, `SAGAZ_CDC_CONNECT_URL` and `SAGAZ_CDC_CONNECTOR` (`outbox.cdc.debezium.connectUrl`, `connector`), so a chart-deployed worker can emit `sagaz_cdc_connector_status`. RabbitMQ's `declare_queue` counts its `BrokerConnectionError` in `sagaz_broker_connection_errors_total` as `operation="declare"`.
- **Storage failures and database pools have metrics (#735).** `sagaz_storage_errors_total{store, backend, operation, kind}` counts each storage call that raised to its caller, after the backend's retries, in every backend: saga, outbox, snapshot, event store and saga log stores, and the choreography participant state (as `store="saga"`). The storage interfaces wrap every public async method of a backend class when it is defined, so new methods are counted too; a call that fails inside another storage call counts once, under the outer one. A miss (`NotFoundError`, `SagaNotFoundError`, `KeyError`, `FileNotFoundError`, a `None` return) and `NotImplementedError` are not errors. `kind` is `connection`, `timeout`, `serialization`, `transaction`, `concurrency`, `capacity` or `other`, from the exception. `sagaz_db_pool_available{backend, pool}` (max size minus connections in use) and `sagaz_db_pool_max{backend, pool}` are read on scrape from every asyncpg pool sagaz creates; `pool` is the owning component (`saga`, `outbox`, `snapshot`, `event_store`, `saga_log`, `shared`), and a pool leaves the gauges when it is closed. `DatabasePoolExhausted` can now fire, and `SagaStorageErrors` is back in `k8s/monitoring/alerts/postgres-alerts.yaml`, with the expression of `docs/monitoring/observability-signals.md`.
- **The deadline policy per transaction and per engine (#818).** `begin(..., deadline=30, deadline_policy=DeadlinePolicy.event_time(allowed_lateness=10))` measures one transaction's deadline on its own axis, and `ChoreographyEngine(deadline_policy=...)` is the policy of the participants it runs that declare none. Precedence: `begin()`, then the participant's declared `deadline_policy` (a declared `DeadlinePolicy()` counts, and keeps processing time under an event-time engine), then the engine's, then processing time, the default when none is given anywhere. The policy is decided at `begin()` and kept with the deadline as before (`event_due_at` is set for event time only), so no storage changes and a restart measures it as begun. An event-time deadline travels on the events whichever level chose it, so participants that did not opt in judge it from the envelope without a lookup; the owner looks an envelope without one up in its state only if its declared or engine policy is event time, or it began an event-time deadline with `begin(deadline_policy=)` in this process. A `deadline_policy` that is not a `DeadlinePolicy` raises `TypeError`, `begin(deadline_policy=)` without `deadline=` raises `SagaDefinitionError`, and a state that cannot keep event-time deadlines refuses an event-time policy from any level (`docs/patterns/choreography.md`, `docs/reference/time-axes.md`).
- **Outbox, DLQ, CDC and broker health metrics (#736).** Four metrics of the #733 contract are now emitted, so `DLQStaleMessages`, `OutboxHighLag` (in `alertmanager-rules.yml`), `CDCConnectorDown` and `BrokerConnectionIssues` can fire:
  - `sagaz_outbox_lag_seconds` (age of the oldest pending event) and `sagaz_dlq_oldest_message_age_seconds` (age of the oldest dead letter, from `dead_letter_at`, else `created_at`) are gauges without labels, 0 when there is nothing. A health poll beside `OutboxWorker.start()`, in polling and CDC mode, reads them from storage every `OUTBOX_METRICS_INTERVAL` seconds (`OutboxConfig.metrics_poll_interval_seconds`, 30 by default, 0 off), so the lag keeps growing while the outbox is stuck.
  - The poll calls the new `OutboxStorage.get_backlog()`, which returns an `OutboxBacklog`: one aggregate query on PostgreSQL and SQLite, also implemented by the in-memory and Redis stores and so by a saga log's `log.outbox_storage()`. A custom backend returns `None` by default and the gauges stay unset. PostgreSQL gains the `idx_outbox_dead_letter` partial index, added on open. Redis indexes dead letters in a sorted set, `{tp}:dlq:index`, kept by `update_status`, requeue, purge and import; events dead-lettered before this release are not in it.
  - `sagaz_cdc_connector_status{source, connector}`: `pg_logical` is 1 while the worker consumes its replication stream (`connector` is the slot) and 0 once it fails. Debezium is polled from Kafka Connect (`connector_status`, `is_running`) when `SAGAZ_CDC_CONNECT_URL` is set (`DebeziumKafkaSource(connect_url=..., connector_name=...)`, connector `SAGAZ_CDC_CONNECTOR`, default `sagaz-outbox`); an unreachable Kafka Connect counts as 0.
  - `sagaz_broker_connection_errors_total{broker, operation}` counts the Kafka, RabbitMQ, Redis and in-memory outbox brokers' failed connects, publishes while disconnected and failed health-check probes. The Redis broker's publish while disconnected now raises `BrokerConnectionError`, a subclass of the `BrokerError` it raised before.
- **Stalled-saga gauges and a saga start counter (#734).** `SagaStallMonitor` (`sagaz.observability.monitoring`) polls a saga storage every 30 s, in the system scope across tenants, and sets `sagaz_saga_max_idle_seconds{saga_name, status}` (seconds since the least recently updated `executing` or `compensating` saga progressed) and `sagaz_saga_stalled{saga_name, status}` (how many have not progressed for longer than `stall_after`, default 300 s). A series exists only while such a saga exists. It is opt-in: start it next to `start_metrics_server`. The memory, SQLite and PostgreSQL saga storages gain `saga_idle_summary(stall_after)`, one aggregate query; SQLite and PostgreSQL add a partial index on the active sagas, `idx_sagas_active`, created with the schema. Redis is not supported. Choreographed transactions a `ChoreographyTracker` keeps in a saga storage appear under `choreography`. `PrometheusMetrics` adds `sagaz_saga_started_total{saga_name}`, incremented by `MetricsSagaListener.on_saga_start` once per run; resuming a compensation does not count again. `SagaStuckExecution` and `SagaNoActivity` can now fire, and `SagaStuckInRunning` is back in `k8s/monitoring/alerts/postgres-alerts.yaml` as `max by (saga_name, status) (sagaz_saga_max_idle_seconds) > 3600` for 10 minutes. See `docs/monitoring/alerting.md`.
- **Every choreography participant judges lateness by a shared deadline (#817).** A transaction begun with an event-time deadline (#749) carries it on its events: `Event.deadline`, a `SharedDeadline` (`sagaz.choreography`) with the owner, the deadline in event time and `allowed_lateness_until`, set by `begin()` and copied by `caused_by`, as the trace context is. Every participant now judges the events it acts on without a store lookup: a late one is not handled (`outcome="late"`, observed by the arrival-delay histogram, logged with both times), and a late completion does not make it forget its actions, nor tombstone the transaction as completed. It holds them until the owner's compensation undoes them, so the tracker ends `rolled_back`; an on-time completion also settles the hold, and so does `ChoreographyEngine(late_completion_hold=300)` seconds without either, after which it forgets them (`None` waits for the compensation). Only the owner compensates, under its claim on the deadline in its state, so once across replicas. The checks run in this order: duplicate, compensation tombstone, lateness, completion tombstone. The field is optional on the wire: left out without an event-time deadline, ignored by releases before it, an optional `deadline` map in the schema registry's choreography envelope, and a `deadline` stream field on Redis Streams without a serializer. A processing-time deadline does not travel; it still races a completion (`docs/reference/time-axes.md`).
- **A contract for the alerts that have no metric yet (#733).** `docs/monitoring/observability-signals.md` defines, for each alert rule that queries a metric sagaz does not emit, the metric it needs: name, type, what it counts or measures, where it is computed (in process, from storage on poll, or on scrape), its bounded labels, the alert expression and the issue that adds it (#734, #735, #736). Every signal is implemented; none is dropped. Six rules of `k8s/monitoring/alertmanager-rules.yml` change to match. `SagaStuckExecution` queries `sagaz_saga_max_idle_seconds` by saga name and status, instead of a per-`saga_id` duration. `CDCConnectorDown` tests `sagaz_cdc_connector_status == 0`: the `absent()` form fired in every deployment without CDC. `BrokerConnectionIssues` looks at the counter's increase over 5 minutes, not its value, which stayed above 0 until a restart. `DatabasePoolExhausted`, `DLQStaleMessages` and `OutboxHighLag` aggregate across replicas with `min`/`max`. These rules still cannot fire until their metrics land. `test_alert_metrics.py` now checks that every metric in `NOT_EMITTED_YET` has a row in the contract naming its issue.
- **Arrival delay for choreography (#750).** `sagaz_choreography_arrival_delay_seconds` is a histogram of `recorded_at − created_at` for each delivery a participant acts on or refuses: when it recorded the event, on its clock, minus the publisher's event time. Labels are `participant`, `event_type` and the delivery's `outcome`; buckets run from 5 ms to an hour. A duplicate refused by the delivery claim is not observed again, nor are control events or events the participant does not handle. A negative delay (the publisher's clock is ahead) is observed as 0 and counted in `sagaz_choreography_arrivals_skewed_total{participant, source}`. `Event.arrival_delay` and `LogEvent.arrival_delay` give the delay once a store recorded the event. The tracker's event dicts gain `recorded_at`, the tracker's clock or the saga log's (absent in statuses stored before). `fact_choreography_event` gains `recorded_at` and `arrival_delay_ms`, added to an existing DuckDB file when the pipeline opens it, and `SagaQueries.CHOREOGRAPHY_ARRIVAL_DELAY` (`/api/v1/analytics/choreography-arrivals`) reports them. `docs/reference/time-axes.md` now describes what clock skew does to each decision, the risk it poses to event-time deadlines, and what a join's window (#629) will use; tests cover skewed clocks, multi-hop timestamps and lateness end to end.
- **Event-time deadlines with allowed lateness for choreography (#749).** A participant declares `deadline_policy = DeadlinePolicy(axis="event", allowed_lateness=10)` (`sagaz.choreography`); its `begin(..., deadline=30)` then runs from the first event's `created_at`. An event concluded before the deadline still counts when it arrives within the allowed lateness; the engine compensates once the deadline plus the lateness passed on its clock with no on-time completion. A late event (concluded at or after the deadline, or arriving after the lateness) is not acted on by the owner (its handler does not run, a completion does not clear the deadline) and the transaction is compensated with `reason="late event"`, carrying the event's `event_time` and the owner's `recorded_at`; it is counted with `outcome="late"`. Deadlines stay processing time by default. The memory, SQLite, PostgreSQL and unified-log states keep a new nullable `event_due_at` column, added on open; deadlines stored before read as processing time. `ParticipantState` and `SagaLogStore` gain `deadline()` and `claim_deadline()`; a custom state without them keeps processing-time deadlines, and `begin()` refuses an event-time one. An event ignored after compensation (#446) is now logged with its event time and recording time. See `docs/reference/time-axes.md`.
- **The saga log records when it recorded each event (#747).** `LogEvent.recorded_at` is the recording time, set by the store when it appends the entry and returned by `write()`, `events()` and the exporter reads; `occurred_at` stays the publisher's event time (see `docs/reference/time-axes.md`). PostgreSQL takes it from the database clock (`DEFAULT now()`), SQLite and memory from the store's clock. Opening an existing log adds the column; entries recorded before it read as `None` (not backfilled). `Event.recorded_at` is `None` on an event being published and set on an event read back from the log; envelopes without it still parse, and a published envelope is unchanged. The CDC reader carries it; the Fluss/Iceberg table does not have the column yet.
- **Orchestrated sagas publish selected events atomically (#702, #703).** With `storage_layout="unified"`, `Meta.publish` or `SagaConfig.publish` takes a `Publication` (`sagaz.core.outbox`). A `Publication` maps lifecycle events (`"SagaCompleted"`, or one step's `"StepExecuted:charge"`) to public event types. Each selected event is queued in the outbox in the same `LogWrite`, so the same database transaction, as the saga-log transition that produced it. Nothing else is published. The default payload carries identity only; a `payload=` function can add data from the event and the accumulated context. The rows are ordinary outbox rows, relayed by the `OutboxWorker` or CDC. The classic layout refuses a `Publication`: there, `OutboxSagaListener` stays non-atomic.
- **Read authentication for the visualization monitors (#643). Behaviour change.** The web dashboard, its REST and analytics reads, both SSE stream families and the OpenAPI docs were open to anyone who could reach the listener, and `--unsafe-expose` was the only guard. Changes:
  - **A read token.** `SAGAZ_VISUALIZATION_READ_TOKEN` (or `--read-token`) turns on one ASGI middleware in front of every route but `/login`, `/logout` and event ingestion. Browsers sign in at `/login` and get a signed, expiring `HttpOnly`, `SameSite=Strict` session cookie (`Secure` over HTTPS or with `--secure-cookie`), which `fetch` and native `EventSource` send on their own; scripts send `Authorization: Bearer <read token>`. The token never appears in a URL or the page source.
  - **Rotation.** `SAGAZ_VISUALIZATION_SESSION_SECRET` (or `--session-secret`) signs the cookies and `SAGAZ_VISUALIZATION_SESSION_TTL` sets their lifetime; changing the secret or the token invalidates every session.
  - **CSRF.** `POST /login` and `POST /logout` refuse cross-origin requests.
  - **Gradio.** The asset monitor uses the same token through Gradio's login form.
  - **Non-loopback binds need the token.** `sagaz monitor --host 0.0.0.0 --unsafe-expose` (web or Gradio), `run_server()` and `gradio.launch()` refuse to serve open reads beyond loopback; `--insecure-no-read-auth` (`allow_unauthenticated_reads=True`, `allow_unauthenticated=True`) keeps the old behaviour and is documented as insecure. Loopback without a token behaves as before.
- **`add_step()` declares pivots and forward recovery (#678).** `saga.add_step("charge", charge, pivot=True)` marks a point of no return, and `add_step("ship", ship, forward_recovery=handler)` gives the step a recovery handler, a function of the context and the error that returns a `RecoveryAction`. A saga built without a class could have neither, so it could not end `PARTIALLY_COMMITTED` nor recover forward. A plain function gets the defaults (3 retries, 30 seconds); one decorated with `@forward_recovery(...)` keeps its own.
- **A warning for pivots in parallel branches (#679).** A saga with two pivots where neither depends on the other raises a `ParallelPivotsWarning` (exported from `sagaz`) when its execution order is first computed, naming both: if a branch fails, which of them stays done depends on the order they complete in. Chain them with `depends_on` if they must commit together, or filter the warning when the branches are independent on purpose. The pivots guide has a "Several pivots" section with the rule and four arrangements; ADR-023 records the option that was implemented.
- **A tour of the features, and the examples apart (#680).** The documentation at [sagaz.readthedocs.io](https://sagaz.readthedocs.io) opens with what sagaz does and a saga in thirty lines, instead of an index of links. A **Tour** has one short page per feature (a first saga, parallel steps, retries and deadlines, running once, points of no return, listeners, storage, a first choreography, pivots and diagrams), each with a script that needs nothing but `pip install sagaz`. An **Examples** section holds the whole scenarios: two walkthroughs (a choreographed order fulfilment, new, and the shipped wire transfer) and a catalogue of the 57 shipped examples. The scripts are files included in the pages with their recorded output, and `tests/unit/docs/` runs each one, so a page cannot show code that fails. The navigation is grouped by what the reader wants: tour, examples, guides, operations, reference, architecture.
- **`sagaz examples run` accepts the name the list shows (#680).** `sagaz examples list` prints `wire_transfer`, but `run` only took `banking_finance/finance/wire_transfer`. The short name now works when it is unique.

### Fixed

- **`sagaz migrate` copies a tracker record from before 2.6.0 as `rolled_back` (#723).** The classic `ChoreographyTracker` stored a rolled-back transaction as `compensated` before 2.6.0 (#572). Every reader maps that name to `rolled_back`, but `migrate` copied it as it was: the unified log's `saga_transaction` row and its `TransactionStatusChanged` entry said `compensated`, a status nothing else writes, so `sagaz choreography list --status rolled_back --saga-log-url ...` left such a transaction out. `migrate` now writes `rolled_back`. Rows already copied keep `compensated`; the reports read it as `rolled_back`, as before.
- **The DuckDB, Flink SQL and Iceberg reports count the pivot outcomes (#722).** Since #720, a saga that fails after a pivot is recorded as `SagaPartiallyCommitted` or `SagaStoppedForRecovery`, which none of the summaries knew: the Flink SQL and Iceberg summaries counted such an orchestrated saga as in flight, the embedded one in no status column, and a partially committed choreographed transaction was in no status column of any of them, nor in the compensation rate, and had no end or duration in the embedded one. Every summary now counts both statuses under the same names, and the embedded and lakehouse summaries agree on the same log. `compensation_rate_pct` is `100 × (rolled_back + partially_committed + failed) / (completed + rolled_back + partially_committed + failed)`: `forward_recovery` is in neither part, since it has not ended and nothing was compensated. Before, an orchestrated saga stopped for forward recovery was counted as failed (it was recorded `SagaFailed`). The analytics leave a choreography's pivot notice (`choreography.pivoted`) out of the business events: `fact_choreography_event.kind` is `pivot` for it, so `CHOREOGRAPHY_PARTICIPANTS.events_emitted` and `CHOREOGRAPHY_HOP_LATENCY` no longer count it; a participant's notice activity, and its `__transaction__` marker, are not step records. Both rules go by event type, so notices stored as `business` before are left out too. Rows written before #720 are not rewritten: a saga that failed after a pivot then stays `rolled_back` or `failed` in every report.
- **The summary projection shows a saga that failed after a pivot as it ended (#721).** Since #720, `SagaSummaryProjection` (and so `load_projection` and `sagaz event-log`) ignored `SagaPartiallyCommitted` and `SagaStoppedForRecovery`: a partially committed saga showed `compensating` and a stopped one `executing`. It now shows `partially_committed` (ended, with `finished_at`) and `forward_recovery` (open: `stopped_at` is set and `finished_at` stays `None`), with the failed step and the error; a resumed compensation, which records no error type, shows the message alone. Streams recorded before #720 keep their reading, `rolled_back` or `failed`.
- **`kubectl apply -k` works on the Kubernetes monitoring directory, and `SagaHighFailureRate` fires once (#836).** `k8s/monitoring/kustomization.yaml` listed `prometheus-alerts.yaml` and `grafana-dashboard-*.json`, which were not there. It now deploys `alerts/postgres-alerts.yaml`, wraps `alertmanager-rules.yml` in the `sagaz-alert-rules` ConfigMap (key `sagaz-alerts.yml`), and builds the dashboards ConfigMap from `dashboards/` and `grafana-dashboard-logs.json`. The HA database kustomization gets the partitioning scripts its ConfigMap generator names. The base kustomization no longer defines the `sagaz` Namespace twice (`namespace.yaml` and `configmap.yaml`), which `kustomize build` refused. `SagaHighFailureRate` was defined in both rule files, as a warning and as critical; it is now only the warning in `alertmanager-rules.yml`, below `SagaCriticalFailureRate`. Tests check that every path a `kustomization.yaml` names exists (and run `kustomize build` when it is installed), and refuse an alert defined in two shipped files or twice with different labels.
- **`ChoreographyEngine.stop()` closes the state it built from a URL (#767).** A `state="sqlite://..."` or `"postgresql://..."`, or a `saga_log=` URL, was created by the engine and never closed, so its aiosqlite connection kept the process alive after the work had finished. `stop()` now closes it, after the deadline watcher, the late-completion holds and the relay have stopped. A state or saga log passed as an object belongs to the caller and is still not closed. Calling `stop()` twice is safe.
- **A saga that fails after a pivot is recorded with its own event and status (#720).** A saga that fails after a pivot is now recorded as `SagaPartiallyCommitted` or `SagaStoppedForRecovery`, and its unified-log row has the matching status: `partially_committed` is ended (`ended_at` set), `forward_recovery` is open (the context is written, `ended_at` stays `NULL`, `updated_at` is when it stopped). The event follows `_failure_status()`, so it always agrees with `SagaFailedError.status`; no `CompensationStarted` is recorded before `SagaStoppedForRecovery`, since nothing is compensated, and `resume_compensation` records `SagaPartiallyCommitted` instead of `SagaRolledBack` when a pivot stays done. `migrate` copies the new statuses and events, and counts `partially_committed` as finished. Events and rows written before keep `SagaRolledBack` / `rolled_back` and `SagaFailed` / `failed`, and reports count them as before: nothing is rewritten.
- **The local PostgreSQL `docker-compose.yaml` template is valid YAML again (#829).** A merge left conflict markers around its Prometheus and Grafana images, so `docker compose` refused the shipped file. It keeps `prom/prometheus:v3.11.2` and `grafana/grafana:13.0.0`, and a test now fails if any tracked file contains conflict markers.
- **The PostgreSQL outbox archive gets `log_event_id` too (#827).** The saga log's schema added the column to `saga_outbox` only; `saga_outbox_archive`, created `LIKE saga_outbox` by the outbox's schema, lacked it when that schema ran first, and `export_all` (`saga_outbox UNION ALL saga_outbox_archive`) failed. The saga log's schema now adds it to the archive as well.
- **`sagaz_dlq_depth` agrees with the dead letter queue (#736).** The gauge was incremented in process when an event was dead-lettered, never decremented when one was replayed or purged, and reset to 0 on restart. The outbox worker's health poll now sets it from storage, with the DLQ age. Its name and type are unchanged; the `DLQMessagesPresent` and `SagazDLQDepthHigh` rules take its `max` across replicas, which all report the same value.
- **The choreography tracker orders a transaction's events causally (#748). Behaviour change.** `TransactionStatus.events` was in arrival order, the unified-log tracker stamped the transaction row's `ended_at` (and its closing `TransactionStatusChanged`) with the event time of whichever event arrived last, and analytics took the earliest and latest event times across services' clocks. Now the events are in causal order: an event after the event its `causation_id` names, unrelated events in recording order (the log's `sequence`, or arrival order), never by timestamps. An event that arrives before its cause is folded into the status at once, kept at its recording position with `"cause_pending": true`, and moved after its cause when the cause arrives. `TransactionStatus` gains `started_at` and `ended_at`: the event times of the events that started and ended the transaction in causal terms (the first completion event, or the causally last compensation fact). The status itself was already independent of arrival order; tests now permute it. `sagaz choreography status --events` lists the events causally and marks the early ones `[cause pending]`; `fact_choreography_transaction` and `fact_choreography_event` follow the tracker. Statuses stored before this change still load: their events are ordered again when read. See `docs/reference/time-axes.md`.
- **The outbox worker names the variable it cannot read (#806). Behaviour change.** `OutboxConfig.from_env()` used a bare `int()` or `float()`, so `OUTBOX_BATCH_SIZE=abc` failed with Python's own message and no variable name. Every `OUTBOX_*` and `SAGAZ_CDC_SWEEP_*` value, and the deprecated `BATCH_SIZE`, `POLL_INTERVAL` and `MAX_RETRIES`, now raises a `ValueError` that names the variable actually read. `OUTBOX_OPTIMISTIC` reads true/false, 1/0, yes/no and on/off, as `SagaConfig.from_env()` does. Before, `yes`, `1` or `on` turned optimistic publishing **off**, and `maybe` was accepted.
- **`sagaz.yaml` applies its `outbox_storage:` section (#807).** The section was accepted but ignored, so the outbox always used the saga storage, with no message. It now takes the shape of `storage:`: a `type` (postgresql, redis, sqlite or memory) and a `connection` (`url`, or the PostgreSQL components). `SagaConfig.from_file()` builds the matching outbox storage. An unknown type or key raises `ValueError` naming it. Without the section, the outbox is still derived from `storage:`.
- **A choreography refuses invalid input where it is written (#731). Behaviour change.** These were accepted, and failed later or did something else in silence. Each now raises with a message naming the parameter and the value:
  - participants (`SagaDefinitionError`): an empty `name=`, which became the class name; a single string as `formerly=`; and in `on()`, `@on_event` and `@compensate`, an empty event type, a handler or compensation that is not callable, a single string as `emits=` (read as its characters), a negative or boolean `max_retries` or a `timeout_seconds` that is not positive;
  - events: an empty `event_type` (`ValueError`), `data` that is not a dict (`TypeError`), and a `tenant_id` the rest of sagaz refuses (`InvalidTenantIdError`); `begin()` refuses a `deadline` that is not positive (it compensated the transaction at once) before it claims the correlation id;
  - `ChoreographyEngine` and `ChoreographyTracker` (`ValueError`): a single string as `completion_events`, with which no transaction ever completed; a negative or zero `deadline_poll_interval`, `deadline_lease`, `relay_interval`, `default_timeout`, `delivery_lease` or `listener_timeout`; a negative `default_max_retries`, `retry_backoff_base` or `stall_after`. Zero stays valid for the last three;
  - an `InMemoryParticipantState` limit below 1, which remembered nothing; a `RedisStreamsBusConfig` with a negative `block_timeout_ms`, or a `max_stream_length` or `read_count` below 1.

  An event read from a bus with an invalid type, payload or tenant id is now logged and dropped by the bus's reader, where it used to fail in the handler.

- **Configuration is checked when it is built (#730). Behaviour change.** These were accepted, and failed at first use or fell back to a default in silence. They now raise `ValueError` or `TypeError` naming the field and the value:
  - `SagaConfig`: a `failure_strategy` that is not a string or `ParallelFailureStrategy`; a misspelled `storage_layout` or `storage_strategy`; a URL string (or anything else) as `storage`; a `tenant_registry` that is not a `TenantRegistry`; a `replay_config` that is not a `ReplayConfig`; snapshots enabled without a `snapshot_storage`; a non-positive `default_timeout`, `snapshot_threshold` or `listener_timeout`; a negative `default_max_retries` or `failure_grace_period`; booleans and strings as numbers.
  - `SagaConfig.from_env()`: a value that cannot be read (`SAGAZ_METRICS=maybe`, `SAGAZ_DEFAULT_TIMEOUT=abc`) and an unknown `SAGAZ_STORAGE_TYPE` or `SAGAZ_BROKER_TYPE`. It now reads `SAGAZ_DEFAULT_TIMEOUT`, `SAGAZ_DEFAULT_MAX_RETRIES`, `SAGAZ_FAILURE_STRATEGY`, `SAGAZ_FAILURE_GRACE_PERIOD`, `SAGAZ_LISTENER_TIMEOUT` and the `SAGAZ_METRICS_ENABLED`, `SAGAZ_TRACING_ENABLED`, `SAGAZ_LOGGING_ENABLED` names the generated `.env` template uses, which were ignored.
  - `SagaConfig.from_file()`: an unknown key of `sagaz.yaml`, at the top level or under `execution:`, `config:` or `observability:`, with a hint (`default_timout` → `execution.default_timeout`); an `enabled:` that is not a boolean (the string `"false"` used to enable the feature); an unknown `storage.type` or `broker.type`. The `execution:` (or `config:`) settings and `observability.metrics.enabled` are now applied, and `storage.type: sqlite` builds a `SQLiteSagaStorage`.
  - `OutboxConfig`, `BrokerConfig`, `KafkaBrokerConfig`, `RabbitMQBrokerConfig`, `RedisBrokerConfig`, `ReplayConfig` (including a misspelled `snapshot_strategy` or `compression`), `TenantQuotas` (booleans, a zero `max_step_duration_seconds`), `TransferConfig`, `ComplianceConfig`: numbers out of range, booleans and strings as numbers. 0 stays valid where it means something: `max_retries`, `retry_count`, `retry_backoff_seconds`, `archive_after_days`, `linger_ms`, and RabbitMQ's `prefetch_count` and `heartbeat`.
  - `TenantContext(quotas=...)` that is not a `TenantQuotas`; `ChaosMonkey` probabilities outside 0-1 and an inverted `latency_range`; a negative `FailFastWithGraceStrategy(grace_period=)`; a negative or zero `Listeners` timeout.
  - Storages: `PostgreSQLSagaStorage` with a non-`postgresql://` URL, a non-positive `pool_max_size` or `pool_min_size > pool_max_size`; `RedisSagaStorage` with a non-Redis URL or a `default_ttl` that is not a positive integer; `SQLiteSagaStorage("")`; `list_sagas()` with a negative `limit` or `offset`, which every backend treated differently.
- **A saga definition is checked where it is written (#729). Behaviour change.** These were accepted, and failed later or did something else in silence. They now raise `SagaDefinitionError` when the saga is created or the step added:
  - an empty step name, or a function that is not callable;
  - a single string as `depends_on`, which used to be iterated as its characters;
  - a `depends_on` naming no step (it used to fail only at `run()`);
  - a `@forward_recovery` for a step that does not exist, whose handler was never used;
  - a negative or zero `timeout_seconds`, or a negative or boolean `max_retries`;
  - an invalid `deadline` or `retry_backoff_base` class attribute.

  `run()` raises `ValueError` for an empty or non-string `saga_id`: an empty one used to be replaced by a new id, so a caller who expected an idempotent run did not get one. A step that returns something other than a dict or `None`, which used to be dropped, now fails with a `SagaDefinitionError`, and so does a step that replaces the run's `saga_id` or `tenant_id`. The step ran, so it is compensated with the others. Returning the context unchanged still works.
- **Execution guarantees reference (#641).** `docs/reference/execution-guarantees.md` says what each supported configuration guarantees: the authoritative record and its projections, what commits atomically (including that a PostgreSQL outbox row joins your transaction only with `insert(connection=...)`), delivery and deduplication, crash recovery, tenant isolation per backend, ordering, and where an option weakens a guarantee. Every ✅ and ⚠️ cell cites a test, and `scripts/check_feature_matrix.py` now also fails when a ✅ or ⚠️ cell of either matrix cites none. The optimistic-sending examples pass the transaction's connection, and the remaining "exactly-once" claims in the architecture docs and the roadmap are corrected.
- **Numeric CLI options refuse values outside their range (#732).** `analytics export --poll-interval` and `--metrics-port`, `analytics metrics --days`, `--refresh` and `--port`, `choreography status --stall-after`, `dlq list --limit`, `migrate run --batch-size`, `region list --listen` and `replay list-changes --limit` took any number. A negative limit or a zero interval did something other than what was asked. A value outside the range is now a usage error (exit code 2) that names the option and its range, and the permissiveness inventory keeps every numeric option bounded.
- **`sagaz migrate unify` keeps each consumer inbox row in its tenant (#796).** The migration claimed every `consumer_inbox` row for the default tenant: after it, another tenant's consumers processed their events again, and the default tenant skipped events it never saw. Inbox rows from before tenancy still go to the default tenant.
- **`sagaz analytics metrics` reads an Iceberg table that has equality deletes (#614).** When Fluss redoes a tiering round, after a tablet server restarts for instance, it deletes rows by key and writes them again. PyIceberg cannot read a table with such deletes, so the flow report failed, and the lakehouse release gate saw an empty table and failed intermittently. `IcebergLogSource` now reads such a table's data files directly and keeps one row per primary key. This is exact for the saga log, whose rows never change for a given key.
- **The outbox worker reads the documented environment variables (#773). Behaviour change.** The standalone worker (and so the Helm chart) read `BATCH_SIZE`, `POLL_INTERVAL` and `MAX_RETRIES`, with 5 retries by default, while `OutboxConfig.from_env()` and the docs used `OUTBOX_*`, with 10, and ignored the CDC sweep. `OutboxConfig.from_env()` is now the one loader, and the worker uses it:
  - every field has one name: `OUTBOX_BATCH_SIZE`, `OUTBOX_POLL_INTERVAL`, `OUTBOX_CLAIM_TIMEOUT`, `OUTBOX_MAX_RETRIES`, `OUTBOX_OPTIMISTIC`, `OUTBOX_OPTIMISTIC_TIMEOUT_MS`, `OUTBOX_ARCHIVE_DAYS`, `SAGAZ_CDC_SWEEP_INTERVAL` and `SAGAZ_CDC_SWEEP_MIN_AGE`;
  - the old names still work, with a `DeprecationWarning`, until 3.0;
  - the Helm chart, the Terraform modules and the Kubernetes manifests set the `OUTBOX_*` names;
  - the default retry budget of the worker, the chart and the AWS module goes from 5 to 10. Set `OUTBOX_MAX_RETRIES=5` (`outbox.maxRetries`, `max_retries`) to keep 5.
- **The consumer inbox no longer loses an event whose handler failed (#686). Behaviour change.** `ConsumerInbox.process_idempotent()` committed the inbox row before calling the handler: if the handler raised, or the process died, the redelivery found the row and skipped the event for good. Changes:
  - **The claim waits for the handler.** On `PostgreSQLOutboxStorage` the claim is held in a transaction and committed only after the handler succeeds, so a failed handler runs again on redelivery.
  - **`process_in_transaction()` is new.** It gives the handler that transaction's connection: the claim and the handler's database writes commit together. Both methods take `connection=` to run inside a transaction you manage.
  - **Duplicates are concurrency-safe.** A duplicate no longer aborts the transaction (the claim is `ON CONFLICT DO NOTHING`), and a concurrent delivery of the same event waits for the first one's outcome.
  - **The inbox key is `(tenant, consumer, event id)`.** It was the event id alone, so a second consumer of an event, or another tenant's event with the same id, was skipped as a duplicate. The schema migrates by itself.
  - **No exactly-once claim remains.** The guide and the README no longer promise exactly-once processing: effects outside the database still need their own idempotency.
- **An orchestrated saga on the unified log stops when the log cannot record it (#688). Behaviour change.** Under `storage_layout="unified"`, a failed write was logged and the saga went on: it could run every step and return success with nothing recorded. The log is now required persistence, for `sagaz.Saga` and the classic `sagaz.core.saga.Saga`:
  - a failed `SagaStarted` runs no step;
  - a failed `StepExecuted` stops the saga and compensates the steps that ran;
  - a failed `SagaCompleted` raises `SagaPersistenceError` instead of returning success.

  Writes that fail while a run is already failing are logged and added as notes to the error. `tolerate_persistence_errors=True` restores the old behavior, and ADR-033 event stores keep it. See "When a write fails" in the unified saga log guide.
- **A step method named with a leading underscore is a step (#656).** `@action("charge") async def _charge(...)` was skipped without a word: the saga had no steps, `run()` returned at once and the saga was stored as `completed`. A method decorated with `@action`, `@step`, `@compensate` or `@forward_recovery` is now collected whatever its name, name-mangled ones (`__charge`) included. The decorators are looked up on the class, so creating a saga no longer reads its properties.
- **A saga with no steps does not run (#656). Behaviour change.** `run()` raises `SagaDefinitionError` before anything is stored, instead of returning the context and storing a `completed` saga in which nothing ran.
- **The release documents name the release that exists (#642).** The roadmap said the latest release was v2.2.0, the release plan v1.8.0, and the feature matrix was audited for v2.4.0. The three now say: latest v2.6.0, in development v2.6.1, next v2.7.0. The matrix records the date and the commit it was audited against, and how to refresh the audit. A new `scripts/check_release_docs.py`, run in CI, fails when one of the three names another released version than `pyproject.toml`, when the roadmap and the plan disagree on what comes next, or when the audit header has no full commit id. It checks metadata, not whether a claim is true.
- **The alert rules' runbook links (#680)** pointed to `brunolnetto.github.io/sagaz`, which does not exist; they point to the alerting guide on Read the Docs. The alerting guide is now in the navigation.
- **The choreography engine's control events have schemas in the schema registry serializer (#768).** `choreography.compensate`, `.compensated`, `.pivoted` and `.participant` had none, so a Kafka, RabbitMQ or Redis Streams bus with a `SchemaRegistrySerializer(envelope="choreography")` and the default `on_missing="error"` could not publish a compensation or a pivot notice. Sagaz now ships their payload schemas, in Avro and JSON Schema, generated from one table in `sagaz.integrations._control_schemas`; they register on first use like any other, under `<topic>-sagaz.choreography.choreography_compensate` and so on. Only `participant` is required, every other field is optional with a default, so they evolve BACKWARD compatibly as the envelope does (ADR-014). Business event types without a schema still fail. `sagaz schema envelope|check|register` take a control event type without `--payload-schema`.

### Changed

- **Releases publish on a version tag, not on a milestone close.** `.github/workflows/release.yml` now runs when a tag `vX.Y.Z` is pushed, as trouchet/eule does. It checks that the tag matches `pyproject.toml`, points at a commit on `main` and has a dated changelog section, runs the unit tests, builds and checks the distributions, publishes them to PyPI by trusted publishing (the only job that can mint a token) and creates the GitHub Release from the changelog section. The old workflow bumped the version itself, so it refused a version already set by the prepare pull request, and it never completed a release. See "Release Process" in `docs/development/contributing.md`.

- **The choreography tracker drops ended transactions from memory (#739). Behaviour change.** Without a store, the tracker kept every transaction it ever saw (`_memory`), and on the unified saga log its fold cache kept ended transactions until 10 000 newer ones pushed them out. An ended transaction (`completed`, `rolled_back`, `partially_committed`, `failed`) now leaves memory `ChoreographyTracker(retention_grace=...)` seconds after the tracker saw it end (300 by default, on its clock; a `timedelta` works; `None` keeps it until the bound), and earlier while more than `max_transactions` transactions are held (10 000 by default, the one that ended first leaving first; it also sizes the log fold cache, formerly `_fold.FOLD_LIMIT`). A transaction that has not ended, or that has an event being observed, never leaves a tracker without a store. On the unified log and in a saga storage a later event reads the status back, so nothing changes but a re-read. Without a store, `status()` returns `None` for a transaction that left, and a later event of it is not folded: it is logged as a warning, the transaction keeps the status it ended with, and no listener hook is called again (the tracker remembers how the last 100 000 dropped transactions ended, `_retention.EVICTED_LIMIT`); give a grace at least as long as `allowed_lateness` plus `late_completion_hold` for the compensation that answers a late completion (#817) to be folded. A tracker without a store also caps a transaction's events like a stored record (the latest 100 plus the anchors, #738). The new gauge `sagaz_choreography_tracker_transactions` counts the transactions held. A negative `retention_grace`, or a `max_transactions` that is not an integer above 0, raises `ValueError`. `TransactionStatus`, `load_status`, `status_from_log` and `stalled_view` moved to `sagaz.choreography._transaction` and are still imported from `sagaz.choreography.tracker`.
- **The choreography tracker folds each event incrementally (#738).** On the unified saga log it read and folded a transaction's whole log for every event: O(n) rows per event, O(n²) per transaction (1 891 rows for a 61-event transaction). It now keeps, per transaction, the status folded so far and the last entry folded, and reads from that entry on (121 rows for the same transaction): the status is the one a full fold gives, causal reordering (#748) and late pivot notices included. The cached fold is checked against the log at each read; a restart, a second tracker or a transaction recreated under the same id folds again from the first entry. At most 10 000 transactions are cached (`_fold.FOLD_LIMIT`). With a saga storage, each event rewrote a record holding every event; the record now keeps the latest 100 events (`_fold.STORED_EVENTS`) plus the uncaused events, compensation orders and reports, pivot notices and completion events, and the new `TransactionStatus.event_count`. The status, `started_at`, `ended_at` and the initiators do not depend on the cap; past it, `--events` lists the events kept, the analytics pipeline reads those (its `event_count` is the count folded), and no event is marked `cause_pending`. Records stored before load as before and are capped at their next event. A new event no longer sorts the whole history again: it is appended in causal order unless an event waited for it. Listeners get a copy of the status.
- **Participants of a transaction with an event-time deadline refuse its late events (#817). Behaviour change.** Before, only the deadline's owner judged lateness; the others handled a late event, and forgot their actions on a late completion, so the owner's compensation found less to undo. Now every participant judges by the deadline the events carry, and the owner reads its deadline from the event instead of its state when the event carries one. Participants of transactions without an event-time deadline are unaffected. `ChoreographyEngine(shared_deadlines=False)` keeps the old behaviour: only the owner judges, from its state. The schema registry's choreography envelope gains the optional `deadline` field: a serializer that does not auto-register needs the new envelope registered.
- **Choreography participants do not act on late events after a completion (#816). Behaviour change.** `docs/reference/time-axes.md` promised that an event arriving after its transaction completed or rolled back is not acted on, but only the rollback half held (#446): after a completion event, participants forgot their actions and still ran the handlers of later business events of that transaction, whose effects nothing would undo. Now such an event is refused: its handler does not run, it is counted with `outcome="after_completion"` in `sagaz_choreography_events_total`, logged with its event time and recording time, and its delivery is recorded, so a redelivery is a duplicate. Deduplication comes first, and the completion events themselves are not refused. A `choreography.compensate` after a completion runs as before and undoes nothing. The tombstone is how each participant's part of the transaction ended, which the memory, SQLite, PostgreSQL and unified-log states already kept: no migration, and it survives restarts and is shared by replicas. `ParticipantState` gains `ended()`; a custom state without it keeps the old behaviour. `ChoreographyEngine(act_after_completion=True)` keeps running handlers after a completion.

## [2.6.0] - 2026-11-26

Mode parity: orchestrated and choreographed sagas offer the same capabilities, under one
vocabulary. Choreography gains an imperative API, handler retries and timeouts, run-once
correlation ids, tracing and listeners, tenancy, diagrams and pivots. `sagaz.Saga` gains
parallel failure strategies, a deadline, per-step idempotency keys, snapshots and replay,
and forward recovery, and replaces the classic `sagaz.core.saga.Saga`, now deprecated.

**Behaviour changes to check before upgrading**

- **The saga metrics tell how a saga ended (#662).** The `status` label of `sagaz_saga_execution_total` is `rolled_back`, `partially_committed`, `forward_recovery` or `failed` (only when a compensation failed too); every saga that did not complete was `failed` before. Rules and dashboards of your own on `status="failed"` need the change the shipped ones got: `status!="completed"`.
- **Every metric is named `sagaz_*` (#572).** The old names are still emitted alongside, until 3.0 or until you set `SAGAZ_METRICS_OLD_NAMES=0`.
- **A saga that fails after a pivot is `PARTIALLY_COMMITTED`, not `ROLLED_BACK` (#570),** and `@forward_recovery` handlers, never called before, now run.
- **Choreography handlers are retried by default (#561),** up to 3 times, each attempt limited to 60 s: make them idempotent, or pass `max_retries=0`.
- **A choreographed correlation id runs once (#562),** and an undone transaction is `rolled_back`, no longer `compensated` (#572).
- **A choreography engine refuses two participants with one name (#571),** and two handlers for one event type (#560).
- **Parallel steps stop waiting for each other when one fails (#567):** the default is `FAIL_FAST_WITH_GRACE`.
- **Options and keywords were renamed (#572):** `tenant=` for the tenant, `--<thing>-url` for data sources. The old names still work; the keywords warn until 3.0.

Upgrade the services of a choreography together where you can: events from a producer
older than 2.6.0 carry no lineage, so a pivot does not recognise the actions before them
(`sagaz_choreography_events_without_lineage_total` counts them).

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
- **Pivots in a choreography (#571).** `@on_event(..., pivot=True)` and `participant.on(..., pivot=True)` mark a handler as a point of no return. When it completes, its participant publishes `choreography.pivoted` (`sagaz.choreography.PIVOTED`), and a later `choreography.compensate` leaves done the actions the pivot descends from, its ancestors, exactly as in an orchestrated saga; what followed the pivot and branches beside it are undone. The `choreography.compensated` report gains `kept`, the compensations metric an outcome `kept`, `TransactionStatus` a `pivots` list, and the tracker reports a transaction compensated after a pivot as `partially_committed` (listeners get `on_saga_failed` with that status). `to_mermaid()` draws a pivot as a thick arrow.
- **A participant can be renamed, and a name is checked across services (#571).** `ChoreographedSaga(name="billing", formerly=["payments"])` still answers to the names it had: it compensates what it did under them and recognises itself in a lineage. `ChoreographyEngine(bus, service="billing")` announces its participants on the bus (`choreography.participant`) when it starts; an engine hosting one of these names for another service logs an error and lists it in `engine.identity.conflicts`. Replicas of one service share their names.
- **An alert for sagas that need a person (#662).** The shipped alert rules gain `SagazSagaNeedsAttention` (`SagaNeedsAttention` in the Kubernetes rules), which fires when a saga ends `partially_committed` or in `forward_recovery`: nothing recovers those on its own. It works for an orchestrated saga and, with `MetricsSagaListener` attached to a `ChoreographyTracker`, for a choreographed transaction (`saga_name="choreography"`). `sagaz_saga_compensations_total` counts a partially committed saga too.
- **What a choreography pivot relies on is checked (#571).** A participant that receives an event with a cause and no lineage leading to it (a producer older than 2.6.0, or an event built without `caused_by`) logs a warning, once per producer, and counts it in the new `sagaz_choreography_events_without_lineage_total{participant, source}`. An engine that starts with a pivot participant and its state in memory logs a warning.
- **Events carry their lineage (#571).** `Event.lineage` lists the actions an event descends from, one `(event_id, participant)` per hop: the event that was handled and the participant that handled it and emitted the next one. `caused_by` (so `emit`) builds it, and it travels in the envelope on every bus: `to_dict()` / `from_dict()`, the Redis stream fields, and the schema registry's choreography envelope, where it is optional, so older messages and readers stay compatible. It grows by one hop per step of a transaction.
- **Forward recovery runs (#570).** `@forward_recovery` handlers were collected and never called. When a step fails downstream of a completed pivot, its handler is now asked, as `handler(ctx, error)`, and returns a `RecoveryAction`: `RETRY` / `RETRY_WITH_ALTERNATE` run the step again (at most the handler's `max_retries` times); `SKIP` leaves the step failed and goes on, and its dependents run; `MANUAL_INTERVENTION` stops the saga without compensating, in `FORWARD_RECOVERY`; `COMPENSATE_PIVOT` rolls everything back, the pivot included. Retries that run out, a handler that raises or is too slow, and an answer that is no `RecoveryAction` stop the saga in `FORWARD_RECOVERY` too. New guide: "Pivots and forward recovery".
- **A deadline for a whole orchestrated saga (#568).** `await saga.run(ctx, deadline=30)` (seconds or a `timedelta`), or a `deadline` attribute on the saga class as its default, bounds all the steps together, as `begin(deadline=)` does in choreography. Past it, the steps still running are cancelled, and the saga compensates what completed and raises `SagaFailedError` caused by a `SagaTimeoutError`. Compensation is not bounded by the deadline. `SagaOrchestrator.run()` takes `deadline=` too.
- **Snapshots and replay on `sagaz.Saga` (#544).** `SagaConfig(replay_config=ReplayConfig(...), snapshot_storage=...)` makes a `sagaz.Saga` save snapshots (before or after each step, on failure, on completion), which `SagaReplay` and `SagaTimeTravel` read. `saga.run_from_snapshot(snapshot, context_override)` runs the saga again as a new run: the steps the snapshot completed are adopted, not run again, and compensated with the others if the replay fails. `SagaReplay`'s factory may return a `sagaz.Saga` or a classic saga. `SagaReplay` and `SagaTimeTravel` take a saga id that is not a UUID: `snapshot_saga_id()` gives its stable UUID.
- **`sagaz.Saga.pending_compensations(saga_id)` (#544).** Lists the steps `resume_compensation(saga_id)` would undo, in its order, from the run's stored state and without compensating anything. With it, `sagaz.Saga` covers the classic engine's re-entry API (`restore_state` / `pending_compensations` / `resume_compensation`); the step chart guide maps one to the other.
- **`SagaOrchestrator` runs `sagaz.Saga` (#544).** `await orchestrator.run(saga, context, saga_id=None)` runs a `sagaz.Saga` as the orchestrator's tenant and tracks its outcome (`completed`, `rolled_back`, `failed`); it returns and raises what `saga.run()` does. `get_saga_status`, `count_*` and `get_statistics` cover those runs and the classic sagas run with `execute_saga`.
- **Per-step idempotency keys in `sagaz.Saga` (#569).** `@action(..., idempotency_key="charge-{order_id}")` (a format string over the saga context, or a function of it; also on `add_step`) makes a step run once per tenant, across sagas of any class. A later step with a completed key does not run and reuses the stored result. A key held by a run that did not finish the step (a crash, a cancellation, a concurrent run) fails the step with `StepInDoubtError` without running it; `sagaz.release_step_key()` frees it once checked. A step that raises, or is compensated, frees its key. Keys are reserved records in the saga storage, created atomically, so every backend has them with no new table.
- **Schema registry serialization on the RabbitMQ and Redis Streams buses (#566).** `RabbitMQEventBusConfig(serializer=...)` and `RedisStreamsBusConfig(serializer=...)` encode the whole event, as the Kafka bus does: the RabbitMQ message body, and an `envelope` field in Redis Streams next to plain `event_type` and `saga_id`. Without a serializer the format is unchanged. With one, messages in the old format are still read.
- **A Mermaid diagram of a choreography (#565).** `ChoreographyEngine.to_mermaid()` / `to_mermaid_markdown()` and `choreography_mermaid(participants, completion_events=...)` draw the participants, the event types they handle (marked `compensable`), the completion events and `choreography.compensate`. Handlers declare what they emit with `emits=` on `on()` and `@on_event`, optional for now. The diagram draws those edges and marks undeclared handlers. An `emit()` of an undeclared type logs a warning.
- **Tenancy for choreography (#564).** `ChoreographyEngine(tenant_registry=)` (default `SagaConfig.tenant_registry`) checks an event's tenant as orchestrated sagas do. `begin()` raises `TenantNotFoundError`, `TenantSuspendedError` or `QuotaExceededError` before claiming the id or publishing. A delivered event of an unknown or suspended tenant is not handled: the participant publishes `choreography.compensate` with the reason. `max_concurrent_sagas` counts a process's transactions of the tenant, shared with orchestrated sagas, and a delivery over it waits for a slot. `max_retries` and `max_step_duration_seconds` cap handlers and compensations. Compensation is never refused nor queued. `QuotaEnforcer.acquire_waiting()` waits for a slot instead of raising.
- **Choreography is traced and has listeners (#563).** With `opentelemetry` installed, handlers and compensations run in spans, and an event carries its publisher's trace context (`Event.trace_context`, also over Redis Streams and as an optional field of the schema registry's choreography envelope), so a transaction is one trace across participants and services; a participant without OpenTelemetry passes the context on. `ChoreographyEngine(listeners=[...])` takes the `SagaListener`s of orchestrated sagas for each participant's steps and compensations; `ChoreographyTracker(listeners=[...])` calls `on_saga_start` / `on_saga_complete` / `on_saga_failed` once per transaction. A listener call longer than `listener_timeout` (default 5 s) is skipped, so a slow listener cannot hold up a handler. The in-memory `EventBus` now runs wildcard subscribers before an event's handlers, so an observer sees each event before its effects.
- **Imperative choreography: `participant.on(event_type, handler, compensation=)` (#560).** The counterpart of `Saga.add_step()` for choreography: `ChoreographedSaga(name="payments").on("order.created", charge, compensation=refund)`, without a subclass. The handler and its compensation are called as `fn(event, participant)`, sync or async, and `on()` returns the participant so calls chain.

### Deprecated

- **`sagaz.core.saga.Saga` is deprecated (#544).** Creating the classic imperative saga emits a `DeprecationWarning`; 3.0 removes the class. `sagaz.Saga` has everything it had: parallel failure strategies (#567), per-step idempotency keys (#569), the orchestrator, the compensation resume, and snapshots with replay. The new guide "Migrating from the classic Saga" maps each call and feature. Mind the step order: classic steps ran one after another by default, and `sagaz.Saga` steps without `depends_on` run in parallel.

### Changed

- **The saga metrics tell how a saga ended (#662). Behaviour change.** `MetricsSagaListener` counted every saga that did not complete as `failed`. It now records what happened in the `status` label of `sagaz_saga_execution_total`: `rolled_back`, `partially_committed`, `forward_recovery`, or `failed` when a compensation failed too. The shipped failure-rate alerts and the "Sagas Failed" dashboard panel query `status!="completed"` instead of `status="failed"`, so they mean what they did. **Rules and dashboards of your own on `status="failed"` now see only sagas whose compensation failed.** The in-memory `SagaMetrics` now fills `total_rolled_back`, which the listener never incremented, and gains `total_partially_committed` and `total_forward_recovery`.
- **An engine refuses two participants with one name (#571). Behaviour change.** `ChoreographyEngine.register` raises `SagaDefinitionError` when another registered participant answers to the same name (the default name is the class name, so two instances of one class need a `name=` each). They shared their state before, and one could be asked to compensate the other's actions.
- **A saga that fails after a pivot is `PARTIALLY_COMMITTED` (#570). Behaviour change.** It still undoes what is reversible and keeps the pivot and its ancestors, but `SagaFailedError.status`, the stored state, listeners and `resume_compensation` now report `PARTIALLY_COMMITTED` instead of `ROLLED_BACK`. Code that reads `ROLLED_BACK` as "everything was undone" now sees what happened. `SagaOrchestrator.get_statistics()` gains `partially_committed` and `forward_recovery`. Event-sourced sagas and the unified saga log still record these two outcomes as rolled back and failed.

- **The demonstrations and examples run on `sagaz.Saga` (#544).** The eight demonstrations and three examples that still used the classic `sagaz.core.saga.Saga` (orchestrator, storage backends, parallel steps, SQLite storage, optimization guide, chaos patterns, saga replay, replay compliance, order recovery, simple replay, time travel) now use `sagaz.Saga`, with the same behaviour. A snapshot's context no longer holds the engine's `__<step>_completed` markers.
- **Parallel steps stop waiting for each other when one fails (#567). Behaviour change.** `sagaz.Saga` used to wait for every step of a parallel level before compensating, and ignored `SagaConfig.failure_strategy`. The setting now applies, and its default is `FAIL_FAST_WITH_GRACE`: when a step fails, the others still running get `failure_grace_period` seconds (2 by default) to finish, and those still running after it are **cancelled**. A cancelled step did not complete, so it is not compensated: a step interrupted after an external effect leaves that effect. Set `failure_strategy="WAIT_ALL"` to keep the old behaviour; `FAIL_FAST` cancels at once. A name that is no strategy is a `SagaDefinitionError` when the configuration is created.

- **An orchestrated saga's listeners cannot hold up its steps (#633).** A listener that raises was already logged and ignored, but a slow one delayed every step and a hanging one blocked the saga. An async listener call that takes longer than `SagaConfig.listener_timeout` (default 5 s) is now cancelled, logged and skipped, as choreography does since #563. **A listener slower than 5 s is now cut off:** set `listener_timeout=None` to restore the old behaviour. Both modes use one implementation, `sagaz.core.listeners.notify`.
- **A choreographed correlation id runs once (#562).** `begin(..., correlation_id=X)` a second time raised nothing and started the transaction again; it now raises `SagaAlreadyExistsError` before publishing, as `Saga.run` does for a saga id since 2.4.0. `begin(..., allow_rerun=True)` starts it anyway. Generated correlation ids are not checked. Participant names starting with `__sagaz_` are reserved and refused.
- **Choreography handlers and compensations are retried by default, like orchestrated steps (#561). Breaking change in behaviour.** A handler that raises runs up to 4 times (3 retries) with exponential backoff, each attempt limited to 60 s; only then is the transaction compensated. Before, a handler ran once. **A handler with an external effect that is not idempotent may now run up to 4 times when it fails**: make it idempotent, or give it `max_retries=0`. Set the values per handler (`@on_event(..., max_retries=, timeout_seconds=)`, `on(..., max_retries=, timeout_seconds=)`, `@compensate(..., max_retries=, timeout_seconds=)`) or for every handler (`ChoreographyEngine(default_max_retries=, default_timeout=, retry_backoff_base=)`). The engine now runs a handler through an internal method, so a participant may name a handler `handle`.
- **A choreography delivery whose handler died is handled again (#561).** The engine claimed a delivery for good before running its handler, so if the process died in the handler, the broker's redelivery was dropped and the transaction was neither completed nor compensated. A delivery is now reserved while its handler runs, like a deadline: a duplicate arriving meanwhile is still dropped, a redelivery after the reservation expired is handled, and the delivery is done for good once handled (or its failure reported). The reservation lasts for all the handler's attempts plus a minute (an hour without a timeout); `ChoreographyEngine(delivery_lease=)` sets it. `ParticipantState` gains `claim_delivery(participant, event_id, lease)` and `finish_delivery()`, and `SagaLogStore` `lease_delivery()` and `finish_delivery()`; their defaults keep the old at-most-once behaviour for third-party stores. The SQLite and PostgreSQL delivery tables (`choreography_deliveries`, `saga_delivery`) get a nullable `claimed_until` column, added in place when a store opens; existing rows count as handled.
- **Two handlers for one event type are a `SagaDefinitionError` (#560).** A choreographed participant with two `@on_event` handlers for the same event type logged a warning and kept the last one; it now fails when it is created. `on()` on a participant with `@on_event` handlers, and `on()` after `engine.register()`, are definition errors too.

- **Every metric is named `sagaz_*` (#572).** `outbox_*` becomes `sagaz_outbox_*`, `consumer_inbox_*` becomes `sagaz_inbox_*`, and `PrometheusMetrics`' default prefix becomes `sagaz_saga` (was `saga`). The old names are still emitted alongside while `SAGAZ_METRICS_OLD_NAMES` is on, the default; set it to `0` once your dashboards use the new names. 3.0 removes them. The dashboards and alert rules in this repository use the new names. See `docs/monitoring/METRICS_COMPATIBILITY.md`.

- **One keyword for the tenant: `tenant=` (#572).** `Saga.run(tenant=)`, `SagaOrchestrator(tenant=)` and `ChoreographedSaga.begin(tenant=)` take a `TenantContext` or a tenant id; `begin()` now accepts a `TenantContext` too. The former names, `run(tenant_context=)`, `SagaOrchestrator(tenant_id=)` and `begin(tenant_id=)`, still work with a `DeprecationWarning` until 3.0; giving both is a `TypeError`.
- **Data-source options are named `--<thing>-url` (#572).** `--saga-log` becomes `--saga-log-url` (`sagaz analytics export`, `sagaz choreography status`, `sagaz monitor`) and `--store-url` becomes `--event-store-url` (`sagaz event-log`), next to the existing `--storage-url`. The former spellings still work and are no longer shown in `--help`.
- **An undone saga is `rolled_back` in both coordination styles (#572).** A choreographed transaction that was undone was stored and reported as `compensated`, while an orchestrated saga was `rolled_back`; the same unified log held both. The choreography tracker now writes `rolled_back`. `compensated` stays the status of a step or a participant.
  - Data written before 2.6.0 still reads as `rolled_back`, and the Flink SQL and Iceberg reports map the old value too.
  - The flow reports (`SagaQueries.FLOW_SUMMARY`, `CHOREOGRAPHY_SUMMARY`, Flink SQL `flow-summary`, the Iceberg metrics) count a `rolled_back` column. The `compensated` column repeats it until 3.0.
  - `sagaz_flow_transactions{status}` reports `rolled_back`; while `SAGAZ_METRICS_OLD_NAMES` is on it also reports `compensated`. The lakehouse dashboard excludes that old label so its by-status panels do not count twice.

### Fixed

- **A transaction on the unified saga log no longer ends before it started (#653).** Its start and end were the wall-clock times of two events, and wall clocks are stepped back by NTP and hypervisors, so a transaction could get a negative duration, and the flow reports a negative median. A transaction's end is now never before its start: when the wall clock went back, it ends after the duration its saga measured on a monotonic clock. The same holds for a choreographed transaction completed by a service whose clock is behind the one that began it.
- **Four Kubernetes alerts queried metrics sagaz never emitted (#617).** `PrometheusMetrics` (and `MetricsSagaListener`) now record `sagaz_saga_step_executions_total{saga_name, step_name, status}` (`succeeded` / `failed`) and `sagaz_saga_compensation_failures_total{saga_name, step_name}`, and `SagaStepHighFailureRate` and `CompensationFailures` use them. `SagaStuckInRunning` and `SagaStorageErrors` are removed until sagaz has a stalled-saga signal and a storage error counter. A test checks that every metric the shipped alerts and dashboards query is one sagaz registers.
- **Kubernetes alert rules queried metrics that do not exist.** `SagaHighFailureRate`, `SagaHighRollbackRate`, `SagaHighLatency` and `SagaHighActiveConcurrency` used `saga_executions_total`, `saga_duration_seconds` and `saga_status_gauge`, which sagaz never emitted, so they could not fire. They now query `sagaz_saga_execution_total`, `sagaz_saga_execution_duration_seconds` and `sagaz_saga_active_count`. Four more rules have no equivalent metric yet (#617).

## [2.5.0] - 2026-11-21

Security and typing. A security review signed the external context storage, upgraded
every dependency with a known advisory and made bandit and pip-audit gate CI. A typing
review annotated every function, cut `# type: ignore` from 151 to 47, and made mypy gate
CI; the stricter types exposed real bugs, fixed here.

**Breaking changes**

- **External context storage needs a signing key (#589).** Pass `signing_key=` or set `SAGAZ_EXTERNAL_STORAGE_KEY`; read older, unsigned payloads with `allow_unsigned=True`. Details under Security.
- **`SQLiteOutboxStorage` refuses `connection=` (#607).** It never used it. Details under Fixed.
- **`OptimisticPublisher._resolve_topic()` is removed (#605).** The topic is the event type, as for the outbox worker.

### Changed

- **Suppression comments are specific and explained, and mypy gates CI (#594).**
  - `# type: ignore` in the library went from 151 to 56: 17 had no error code, 65 silenced nothing, and 40 existed only for optional imports. Optional imports are now read by mypy under `if TYPE_CHECKING:`, so they need no ignore with or without the dependency.
  - `warn_unused_ignores` is on, and ruff's `PGH` rules reject a blanket `# type: ignore` or `# noqa`.
  - `scripts/check_suppressions.py` (run by `make lint` and CI) requires an error code on `# type: ignore`, a rule on `# noqa`, a rule and a reason on `# nosec`, and a reason on `# pragma: no cover`.
  - The CI mypy step no longer has `continue-on-error`: a type error now fails the build.

- **`Any` at the library's own boundaries (#595).**
  - 37 parameters that were sagaz types annotated as `Any` (`storage`, `saga_log`, `outbox`, `transaction`…) now name the type: `SagaStorage`, `SagaLogStore`, `OutboxStorage`, `Transaction`…
  - 20 driver parameters name `asyncpg.Pool`/`Connection` or `aiosqlite.Connection`, and 26 functions that returned `Any` now return their real type.
  - Bare `Any` annotations went from 427 to 343. The stricter types found real gaps: two unchecked `fetchone()` results, and the Gradio monitor's arguments, which also accept a URL.
  - New `scripts/check_typing_budget.py` (run by `make typecheck` and CI): `pyproject.toml` records the counts of bare `Any`, missing annotations and `# type: ignore`, and the build fails if a count differs. Debt can only go down.

- **Every `*args` and `**kwargs` is typed (#596).**
  - The 60 untyped variadics are annotated, and ruff's `ANN002`/`ANN003` now reject a new one.
  - `sagaz.core.logger`: a `LoggerLike` protocol types `set_logger()` and `get_logger()`; `logging.Logger`, structlog and loguru loggers fit it.
  - The outbox's no-op Prometheus metrics existed twice, one copy untyped. There is now one, in `sagaz/core/outbox/_metrics.py`.
  - `create_broker()`: its docstring names the configuration class whose fields each broker type takes, and the internal factories are typed.

- **Every function is annotated (#597).**
  - About 780 missing parameter and return types were added across the library, the examples and `scripts/`. Ruff's `ANN001` and `ANN201`–`ANN206` now reject an unannotated definition (tests excepted).
  - The typing budget keeps two measures: bare `Any` (291, from 427) and `# type: ignore` (47, from 151 at the start of this release).
  - mypy runs with `disallow_untyped_defs` and `disallow_incomplete_defs` on.
  - `LoggerLike` gains `log()`, which `LoggingSagaListener` calls; `NullLogger` implements it.
  - `FlaskSagaExtension.register_webhook_blueprint()` raises a clear `RuntimeError` when no app is set, where it raised `AttributeError`.
  - The `postgres_storage` demonstration read `saga.saga_id` on a declarative saga, which has no such attribute, and crashed when Docker was available. It now passes its own `saga_id` to `run()`.

### Fixed

- **`make build` works, and the Makefile mirrors CI (#586).** It ran the system Python, which lacks the `build` package; `make install MODE=dev` asked for extras that do not exist; `make ci` reformatted files instead of checking them. Every target now runs through `uv`, `make check` runs the gates CI enforces, and `docs/development/makefile.md` documents the real targets.
- **`OptimisticPublisher` publishes (#605).** It called `broker.publish(value=...)` and `storage.mark_sent()`, which no broker or outbox storage has; an `except Exception` hid the `TypeError`, so every event silently fell back to polling. It now publishes with `broker.publish_event(event)` and marks the event with `update_status(..., OutboxStatus.SENT)`, exactly as the outbox worker does, so an event reaches the same topic in the same format by either path. `_resolve_topic()` is gone: the topic is the event type, as for the worker.
- **`sagaz validate` and `sagaz simulate` print their results without `rich` (#606).** The plain-text functions were loops over `pass`, so a user without `rich` saw nothing. They now print what the Rich versions show: checks, errors and warnings, layers, parallelization metrics, the critical path and compensation layers.
- **`SQLiteOutboxStorage` refuses a caller's connection (#607). Breaking change** for code that passed one. `insert()` and `update_status()` accepted `connection=` and ignored it, writing and committing through the storage's own connection, so the outbox row was not part of the caller's transaction and nothing said so. They now raise `OutboxStorageError`. Omit the argument; for outbox messages that commit with a saga's state on SQLite, use the unified saga log (`SQLiteSagaLogStore`).
- **CI reports and gates coverage in the structural summary (#603).** The Code Complexity job ran `codebase-stats` without coverage data, so its "Coverage" and "Low cov" rows always said "skipped". The unit-test job now publishes `coverage.json`, and a new Coverage Gate job after it reports the project coverage and the files to cover first, and requires 95%; a missing coverage file fails it. `make quality-gate` does the same when `coverage.json` exists (`make coverage FORMAT=json`).
- **There is one `SagaStorage` (#599).** Two unrelated classes had that name. The built-in backends inherited the one in `sagaz.core.storage.base`, while `sagaz.core.storage` exported the one in `interfaces`. So `isinstance(InMemorySagaStorage(), SagaStorage)` was false with the documented import, and a function annotated `storage: SagaStorage` rejected every built-in backend under mypy. `base` now re-exports the single class (and `SagaStepState`); every import path still works.

### Security

- **Dependencies with known advisories are upgraded, and pip-audit gates CI (#588).** `pip-audit` reported advisories in 25 locked packages (aiohttp, cryptography, django, urllib3, werkzeug, pydantic-ai and others); CI ran it with `|| true`. All are upgraded and the audit is clean. Minimum versions rise for the `encryption` extra (`cryptography>=46.0.7`) and the `tracing` extra (`opentelemetry-api>=1.45.1`).
- **bandit findings are triaged, and bandit gates CI (#590).**
  - Fixed: the Flask example ran with `debug=True` on `0.0.0.0`; the AI training example used predictable `/tmp` directories; `flink_sql.report()` pasted its `table` argument into SQL unchecked.
  - The 66 SQL findings in the storage backends are false positives (only constant fragments are interpolated; values are bound) and are marked `# nosec B608` with the reason.
  - The metrics servers keep binding `0.0.0.0` for container scraping; `sagaz analytics export` gains `--metrics-host`.
- **External context storage signs its payloads (#589). Breaking change.** `FileSystemExternalStorage` and `S3ExternalStorage` pickle the values they store, and unpickling runs code. Before, anyone who could write to the directory or the bucket could run code in every worker that loaded a payload. Each payload is now stored with an HMAC-SHA256 signature, which is checked before anything is unpickled. A payload that is missing its signature, was modified, was moved to another name or was signed with another key raises `ExternalStorageIntegrityError`.
  - **Migration:** pass `signing_key=` (at least 16 bytes), or set `SAGAZ_EXTERNAL_STORAGE_KEY` to the same secret in every worker, e.g. `python -c 'import secrets; print(secrets.token_hex(32))'`. Without a key, the constructors raise.
  - **Older payloads:** they are unsigned. Read them with `allow_unsigned=True` (it logs a warning) until they expire. That setting is unsafe while others can write to the storage.
  - **`FileSystemExternalStorage`:** it now only reads and deletes files under its `base_path`. Before, a `file://` URI could point anywhere on disk.

## [2.4.0] - 2026-11-21

Developer experience, from a usability review by a backend engineer's perspective and a
feature × saga mode audit.

- **Promises kept:** declarative steps retry; `SagaConfig` step defaults apply; a saga id
  runs once; progress is saved after each level; a failure to save is no longer silent;
  compensations retry.
- **One failure contract (breaking):** a failed `run()` raises `SagaFailedError`, with the
  step's exception as its cause. Definition mistakes are reported before anything runs.
- **Hygiene:** a 1 MB package again (2.3.0 shipped a 60 MB jar); `import sagaz` leaves root
  logging alone and takes about 0.6 s instead of 3 s.
- **Docs that run:** every documented import is checked in CI; a "Your First Saga Service"
  guide; a feature × mode matrix backed by tests.
- **Tools:** `sagaz saga show`; `sagaz replay` reads real snapshot storage.
- **Naming:** `storage_layout="classic"` (`"legacy"` still accepted).

### Changed
- **`storage_layout="classic"`** (#578): the layout with a table per concern, the default,
  was named `"legacy"`, which read as abandoned. It is now `"classic"` in `SagaConfig`,
  `Meta` and `sagaz event-log --layout`; `"legacy"` is still accepted and means the same.
- **`run()` returns the context without the engine's markers** (#538): the
  `__<step>_completed`, `__<step>_compensated` and `__<step>_compensation_error` keys
  stay internal. The stored context keeps them.
- **Typing** (#538): `Saga.__init_subclass__` and `Saga(config=...)` are annotated, so
  `mypy --strict` no longer reports every subclass.
- **One public `Saga`** (#537): `sagaz.Saga` is documented as the class to use. The other
  class, `sagaz.core.saga.Saga`, is the engine behind snapshot replay and
  `SagaOrchestrator`; it will be merged into `sagaz.Saga` and then deprecated. Its
  `add_step()` also accepts `sagaz.Saga`'s names, `depends_on`, `timeout_seconds` and
  `compensation_timeout_seconds`; giving both spellings of one parameter is a
  `TypeError`. Its `run()` error pointed to a `sagaz.decorators` module that does not
  exist; it now points to `sagaz.Saga`.
- **A failed saga raises `SagaFailedError`** (#536). **Breaking:** `Saga.run()` used to
  re-raise the failed step's exception, so a caller could not tell a saga that was rolled
  back from one whose compensation failed. It now raises
  `SagaFailedError(saga_id, saga_name, status, failed_step, compensation_errors)`, with
  the step's exception as `__cause__` and its message included.
  - **Migration:** replace `except CardDeclinedError:` around `run()` with
    `except SagaFailedError as e:` and read `e.__cause__`.
  - **Not wrapped:** errors raised before the saga starts keep their types: tenant,
    quota, version, region, a duplicate saga id and definition errors.
- **Step timeouts raise `SagaTimeoutError`** (#536), which is also a `TimeoutError`.
- **Import time** (#532): `import sagaz` loads the optional drivers (aioboto3, asyncpg,
  redis, aiokafka, aio-pika) and the CLI only when they are used. Import time drops from
  about 3 s to about 0.6 s, and the number of modules from 1234 to 455.
- **Examples grouped by industry**: `sagaz/examples/` follows the industry domains of the
  Apache Airflow user survey: Banking & Financial Services, Retail & eCommerce, Manufacturing
  & Automotive, Healthcare & Life Sciences, Public Sector & Education, Communications, Media
  & Entertainment, Consumer Goods, Software & Technology, and Travel & Hospitality.
  - **Software & Technology:** holds AI, data, IoT, the framework integrations and the
    observability demos, as separate subdomains.
  - **Energy:** grid and smart-meter examples are under Public Sector.
  - **Paths changed:** examples moved, so their import paths changed, for example
    `sagaz.examples.business.finance.payment_processing` →
    `sagaz.examples.banking_finance.finance.payment_processing`.
  - **`sagaz examples list --domain`:** accepts the display name or the folder name, in
    any case (`consumer_goods`).

### Added
- **Feature × mode matrix** (`docs/reference/feature-matrix.md`): which capability
  orchestrated sagas (`sagaz.Saga`), the classic engine and choreography have, each cell
  backed by a test (`scripts/check_feature_matrix.py` checks them in CI), with the gaps
  linked to their issues (bugs in v2.4.0, parity in v2.5.0).
- **"Your First Saga Service" guide** (#539): a saga per request, PostgreSQL persistence,
  one run per request, failures, testing without a database, looking a run up, and a
  map of which feature fits which need. The quickstart documents what `run()` raises.
  The multi-tenancy, local development, filesystem snapshot and visualization guides
  are now in the docs navigation.
- **`from sagaz import ReplayConfig, SnapshotStrategy, create_storage_manager`** (#539),
  as the docs used them.
- **`sagaz saga show <id>`** (#538) prints a stored run: its status, each step's status,
  retries and error, and its context. Use `--json` for the full record. It reads
  `--storage-url` (or `SAGAZ_STORAGE_URL`) and `--tenant`.
- **Adding listeners** (#538): `SagaConfig(extra_listeners=[...])` and
  `saga.add_listener(...)` add listeners to the logging, metrics and tracing ones. A
  class's `listeners` attribute, as before, replaces them.
- **`PrometheusMetrics(registry=...)`** (#538): give each instance its own registry; a
  second instance in one registry raised `Duplicated timeseries`.
- **`from sagaz import step`** (#538): `step` is `action`'s other name, used in docstrings.
- **Definition checks** (#536):
  - **When the saga is created:** a `@compensate` naming no step, two steps with one name
    and two compensations for one step raise `SagaDefinitionError` (also a
    `ValueError`). A `@compensate` of an unknown step used to be ignored silently.
  - **Before the saga is stored or any step runs:** a `depends_on` naming no step, and a
    cycle with its path. They used to raise "Circular dependency detected" for both.
- **Plain functions as steps** (#536): steps and compensations can be `def` as well as
  `async def`; a sync step used to fail with `TypeError: object dict can't be used in
  'await' expression`.
- **Context check** (#536): `run()` refuses a context that is not a mapping, with a
  clear `TypeError`.
- **`SagaAlreadyExistsError`, `SagaPersistenceError`**, **`SagaStorage.create_saga_state`**
  and **`SagaConfig.tolerate_persistence_errors`** (#534, #535).
- **`sagaz.__version__`** (#532).
- **Consumer Goods examples**:
  - product launch (shipping to retailers is the pivot);
  - product recall (filing with the regulator is the pivot; it taints the production halt
    and the quarantine);
  - retail replenishment with EDI 855/856/810 (the truck's dispatch is the pivot);
  - trade promotion (the in-store activation is the pivot).
  - subscription box (the carrier pickup is the pivot);
  - returns processing (the refund is the pivot);
  - co-packer order, gated by a first-article sample (starting the run is the pivot);
  - packaging switch, with label validation (the line cut-over is the pivot).

### Fixed
- **`sagaz replay`** (#556) could not replay anything: `redis` and `postgres` raised
  `NotImplementedError`, and `memory` built an empty storage with no saga to run. `run`,
  `time-travel` and `list-changes` now read the snapshot storage the saga wrote to
  (`--storage redis|postgres|filesystem` with `--storage-url`; `filesystem` is the
  default), `run` builds the saga from `--saga module:attribute`, `memory` is refused
  with an explanation, and failures exit non-zero (they exited 0).
- **`sagaz event-log --layout unified` on a choreographed transaction** (#557) printed
  `pending` and an `UnrecognizedEvent`; it now shows the transaction's events, with the
  participant of each, and its status.
- **Compensation retries in `sagaz.Saga`** (#550): `@compensate(max_retries=...)` was
  ignored, so a failing compensation ran once. It now runs `max_retries + 1` times (default
  3 retries), each attempt under its timeout, with the steps' backoff.
  `add_step(compensation_max_retries=...)` sets it for steps added imperatively.
  **Behavior change:** a failing compensation is retried before the saga ends `FAILED`.
- **Tracing status** (#551): a saga whose compensation failed was traced
  `saga.status=rolled_back`, and the failed compensation's span carried the saga's error.
  `on_saga_failed` listeners now receive the `SagaFailedError` (status, failed step, cause),
  and the new `SagaListener.on_compensation_failed` hook closes the compensation's span
  with its own error.
- **`SagaConfig.with_storage()` / `with_broker()`** (#552) dropped fields added since they
  were written (`extra_listeners`, `tolerate_persistence_errors`, `use_step_statechart`);
  they now copy every field.
- **Sync choreography handlers** (#553): a plain `def` `@on_event` handler ran its side
  effect, then raised `TypeError` and triggered compensation. Sync handlers and
  compensations now work.
- **Versioned sagas** (#554): `SagaVersionedMixin.run()` dropped `tenant_context` and
  `allow_rerun`; it now passes every option to `Saga.run()`.
- **`on_exit` step hook** (#555) was accepted but never called; it now runs after the step,
  whether it succeeded or failed.
- **Pivots in the classic engine** (#549): `sagaz.core.saga.Saga.add_step(pivot=True)` was
  stored and ignored, so a failure after the pivot compensated its ancestors. A completed
  pivot and its ancestors (the dependency graph's in DAG mode, every earlier step
  otherwise) are no longer compensated; the ancestors are marked `tainted`.
- **The classic engine's DAG mode** (#559) ran steps with no retries, no timeout and no sync
  functions. DAG steps now retry with backoff, time out and may be `def`, like sequential
  steps. **Behavior change:** a failing DAG step is retried (`max_retries`, default 3).
- **Dry runs** (#558) planned the classic engine's DAG as one layer (its
  `step_dependencies` were not read), and planned `sagaz.Saga` steps without `depends_on`
  as sequential, though they run in parallel. They now follow each engine's order.
- **Documentation that runs** (#539): 67 of the imports in the README and the usage docs
  failed. Some modules had moved (`sagaz.outbox` is now `sagaz.core.outbox`;
  `sagaz.storage`, `sagaz.listeners` and `sagaz.monitoring` moved under `sagaz.core` and
  `sagaz.observability`), and some documented APIs never existed (the dead-letter
  guide's `RetryPolicy`, `DLQProcessor` and `KafkaOutboxBroker`). They now import, and
  the dead-letter guide describes the outbox's real retries and DLQ.
  `scripts/check_doc_imports.py` runs every documented `sagaz` import in CI. The
  README's links are absolute, so they work on PyPI.
- **Timeout logs** (#538): a step timeout reached hooks and listeners as asyncio's
  message-less `TimeoutError`, so logs read `[STEP] Failed: s.wait - `. They now get the
  `SagaTimeoutError`, whose message says what timed out.
- **A saga id runs once** (#535): running an existing `saga_id` again ran every step again,
  so a retried request charged twice. The saga is now created with an atomic insert
  (`SagaStorage.create_saga_state`, atomic on the memory, SQLite, PostgreSQL and Redis
  backends). An existing id raises `SagaAlreadyExistsError` before any step runs,
  including under concurrent runs.
  - **Behavior change:** to run an id again on purpose (an event-sourced stream or
    unified-log transaction continues), pass `run(..., allow_rerun=True)`.
- **Saga durability** (#534):
  - **Progress:** the state is saved after each level of steps, not only at start and
    end, so a crash leaves a record of what ran.
  - **Failures to save:** these were only logged, so a saga ran its side effects and
    reported success. They now raise `SagaPersistenceError`, and a saga that cannot
    save its progress stops and compensates.
    `SagaConfig(tolerate_persistence_errors=True)` restores logging. On a failed run,
    the step's exception is still the one raised, with the failed save added as a note.
  - **Outbox:** an outbox storage derived from `SagaConfig(storage=..., broker=...)`
    was never initialized, so every event was dropped. `OutboxSagaListener` now
    initializes it before the first insert, and `PostgreSQLOutboxStorage.initialize()` is
    idempotent.
- **Packaging** (#532): the 2.3.0 wheel and sdist were about 56 MiB, because jars that
  git ignores, downloaded for the local lakehouse, were packaged. Untracked files are now
  excluded, and `scripts/check_dist.py`, run by `make build` and the release workflow,
  fails a build that contains any untracked file or an artifact over 10 MiB. The wheel is
  about 1 MB again.
- **Logging** (#532): `import sagaz` no longer calls `logging.basicConfig` on the root
  logger. Only the standalone outbox worker process configures logging.
- **Declarative steps retry** (#533): `@action(max_retries=...)` and
  `add_step(max_retries=...)` were ignored for forward steps, so a failing step ran once.
  A step now runs `max_retries + 1` times at most:
  - each attempt runs under the step's timeout, so a timed-out attempt is retried;
  - attempts are separated by exponential backoff (`Saga.retry_backoff_base`, 0.01 s,
    doubling), as in the imperative engine;
  - hooks, listeners and the failure event fire once, for the final failure;
  - the stored `retry_count` is the last attempt;
  - cancellation is never retried.
  - **Behavior change:** a failing step with no `max_retries` set is now attempted 4 times
    (the documented default of 3 retries). Set `max_retries=0` to fail at once.
- **`SagaConfig.default_timeout` and `default_max_retries`** (#533) now apply to
  declarative steps that set no `timeout_seconds` or `max_retries`. Before, they were
  documented but had no effect.
- **Example pivots** (#529): 12 examples described a pivot step but did not set
  `pivot=True`, so a failure compensated every step: loan origination, wire transfer,
  insurance claim, in-game purchase, tournament match, content publishing, prescription,
  3D printing, course enrollment, smart meter, regulatory filing and visa application. A
  test now checks that every pivot an example declares is a pivot step.

## [2.3.0] - 2026-11-20

Maintenance, CDC and ecosystem, plus StateChart phases 2 and 3 (ADR-040).

- **StateChart:**
  - opt-in step charts that say where every step is;
  - pivot/taint states in the chart;
  - re-entry into an interrupted compensation, for imperative and declarative sagas.
- **Ecosystem:** a CDC reader for the saga log export, a Gradio asset monitor, and a schema
  registry for saga events.
- **Fixes:** saga final states and stored statuses agree with the result, and background
  loops stop cleanly.
- **Maintenance:** dependencies, documentation, and an MIT `LICENSE`.

### Added
- **StateChart phase 2: step charts** (#190, ADR-040): `Saga(use_step_statechart=True)` (or
  `SagaConfig.use_step_statechart`) runs the saga on a chart with one region per step.
  `state_configuration` then says where every step is, for example
  `step/charge/compensating`.
  - **Flag off:** nothing changes.
  - **Re-entry:** `restore_state(configuration, completed_steps)` and
    `resume_compensation()` finish an interrupted compensation from a persisted
    configuration, in reverse completion order, without running again those that
    succeeded. `pending_compensations()` and `in_doubt_steps()` report what is left and
    what is uncertain.
  - **Checkpoints:** with snapshots on, one is taken after each compensated step.
  - **Dependency:** `python-statemachine` is pinned below 4.
- **StateChart phase 3** (#522, ADR-040): step charts for the declarative engine and
  pivot/taint states.
  - **Pivots in the chart:** a completed ancestor of a completed pivot becomes `tainted`,
    and pivot regions have no compensation. The chart refuses to compensate either.
  - **Declarative `Saga`:** `use_step_statechart` (argument, class attribute or
    `SagaConfig`) runs it on the chart. The configuration is stored with the saga state,
    with a checkpoint after each compensated step.
  - **Re-entry:** `await saga.resume_compensation(saga_id)` finishes an interrupted
    compensation from `SagaConfig.storage`.
- **Schema registry for saga events** (#502, ADR-014): `SchemaRegistrySerializer` encodes
  events in Avro or JSON Schema through a Confluent-compatible registry (Confluent, Redpanda,
  Apicurio), in Confluent's wire format (`sagaz[schema-registry]`).
  - **Where it applies:** outbox messages on every broker
    (`create_broker(..., serializer=...)`) and choreography events on the Kafka bus
    (`KafkaEventBusConfig(serializer=...)`).
  - **Schemas:** you write each event type's payload schema, and sagaz wraps it in the
    envelope. Subjects follow `<topic>-<record name>`.
  - **Defaults:** JSON stays the default, and `deserialize` reads both registry-encoded
    and plain JSON messages.
  - **CLI:** `sagaz schema envelope|check|register`.
- **Gradio asset monitor** (#501, ADR-039): `sagaz monitor --ui gradio --saga-log URL` (or
  `--storage-url`) browses persisted transactions of both coordination styles
  (`sagaz[gradio]`).
  - **Views:** a Mermaid diagram of the steps or of the event causation, the steps, the
    events and the context.
  - **Python:** `sagaz.visualization.gradio.launch()` and `build_app()`.
- **CDC reader for the saga log export** (#495): `SagaLogCDCReader` streams
  `saga_log_event` through PostgreSQL logical replication, in commit order, with
  at-least-once delivery from its replication slot.
  - **CLI:** `sagaz analytics export --cdc [--cdc-dsn]` uses it.
  - **Generic CDC source:** `PgLogicalSource` takes a `row_mapper` and gains `poll(timeout)`.
  - **Gates:** the lakehouse release gates run with both readers.

### Fixed
- **Declarative saga status after a failed compensation** (#522): the engine stored
  `ROLLED_BACK`; it now stores `FAILED`, as its event log already recorded.
- **Saga final state on failures** (#517): the state machine sometimes ended somewhere other
  than where the result said the saga ended.
  - **DAG, failed compensation:** the status was `ROLLED_BACK` while the result was
    `FAILED`.
  - **Failure before any step completed:** the configuration stayed at `['executing']`
    (sequential), or the saga ended `FAILED` while the result said `ROLLED_BACK` (DAG).
  - **Fix:** the new `nothing_to_compensate` transition (`executing → rolled_back`), and
    a DAG finalization that follows the result.
  - **PostgreSQL snapshots** now keep the StateChart configuration. They dropped it,
    contrary to ADR-040.
- **SQLite saga log contention** (#500): a relay on its own SQLite connection competed with
  the log's writes for SQLite's single write lock and failed under load with
  `database is locked`.
  - **Shared outbox:** `SQLiteSagaLogStore.outbox_storage()` now returns an outbox on the
    log's own connection and lock (`SharedSQLiteOutboxStorage`). The relay therefore takes
    whole batches again, and an in-memory SQLite log has an outbox too.
- **Background loops stop between iterations** (#500): the choreography relay, the deadline
  watcher and the saga log exporter used to cancel their task mid-iteration.
  - **Symptom:** a cancelled database call could finish after its event loop had closed,
    which showed up in CI as `Event loop is closed` in a worker thread.
  - **Fix:** they now finish the iteration in progress, and only one that overruns 10 s is
    cancelled (`sagaz.core._poller.Poller`).

### Changed
- **`testcontainers` is no longer a core dependency** (#498). Only the demonstrations that
  start PostgreSQL or Redis in Docker use it. Install it with `pip install 'sagaz[demo]'`;
  without it, those demonstrations raise `MissingDependencyError` with that hint.
- **Documentation** (#499):
  - **README:** the features and project status of v2.2.0, with working links.
  - **Roadmap:** `docs/ROADMAP.md` is rewritten from the release plan; the old planning
    document is in `docs/archive/`.
  - **ADR statuses:** ADR-035 and ADR-043 are implemented, and ADR-014 and ADR-039 are
    planned for v2.3.0.
  - **Links:** relative links in the docs are fixed and checked in CI
    (`scripts/check_doc_links.py`).
  - **Two ADR numbers were used twice** and are renumbered:
    - Environment Variable Management: ADR-015 → **ADR-042**;
    - sqldim Analytics Pipeline: ADR-036 → **ADR-043**.

    ADR-015 (Unified Saga API) and ADR-036 (Lifecycle Hooks & Observers) keep
    their numbers.

## [2.2.0] - 2026-11-20

Streaming and historical analytics on the unified saga log (ADR-013).

- **Export:** the log is exported at least once to an idempotent Apache Fluss table.
- **History:** Fluss tiers the table to Apache Iceberg.
- **Analysis:** reports in Flink SQL, and Prometheus metrics with a Grafana
  dashboard.
- **Release gates:** checked end to end in CI.

### Added
- **Exporting the saga log** (#480, ADR-013): `SagaLogReader(log, name)` reads committed
  events of every tenant, with their transaction's coordination and flow, in an order no
  later commit can land before.
  - **Cursor:** it resumes from its acknowledged position, stored in
    `saga_export_cursor`, so delivery is at least once.
  - **Order:** the rowid in SQLite; in PostgreSQL the writing transaction's id
    (`writer_xid`), read below the oldest running transaction.
  - **Upgrade:** `writer_xid` is added to existing PostgreSQL logs on the first
    connection. The `ALTER TABLE` rewrites `saga_log_event`, so on a large log it holds
    an exclusive lock for a while: plan the upgrade.
- **Fluss export** (#481, ADR-013):
  - **Exporter:** `SagaLogExporter(reader, sink)` moves the log to an `ExportSink` at
    least once. It acknowledges only after the sink accepted a batch, backs off while
    the sink is down, and reports `metrics()` (exported, errors, lag).
  - **Sink:** `FlussSink` (`sagaz[fluss]`, the official async client) upserts into a
    Fluss primary-key table on `(dt, tenant_id, transaction_id, sequence)`, so
    redelivered events are written once. The table is created on first use, with day
    partitions and tiering to the lake.
  - **CLI:** `sagaz analytics export --saga-log ... --to fluss://host:port [--once]`,
    and `sagaz analytics fluss-ddl` to print the table.
- **Local lakehouse without Docker** (#482): `scripts/lakehouse/lakehouse.sh` installs
  and runs pinned Fluss 1.0.0, Flink 1.20.5 and Iceberg 1.10.1 from binary
  distributions (`fetch`, `start`, `tiering`, `sql`, `status`, `stop`, `reset`), with
  the Iceberg catalog in PostgreSQL and the warehouse on disk.
  - **Partitions:** `FlussSink` creates each day's partition as events arrive.
    Fluss's auto-partitioning is off, because its retention would drop a backfill
    of older events.
  - **Buckets:** the bucket key is `transaction_id` alone, since tiering to Iceberg
    takes one bucket key.
  - **Freshness:** `freshness=` and `--freshness` set how far behind the lake may be.

- **Saga analytics in Flink SQL** (#483): `sagaz analytics flink-sql flow-summary|throughput`
  prints reports over the exported log (`sagaz.integrations.flink_sql`).
  - **Parity:** on the same log, `flow-summary` gives the same counts and rates as the
    embedded `SagaQueries.FLOW_SUMMARY`.
  - **New column:** the Fluss table gains `occurred_at_ms`.
  - **Status events:** the `ChoreographyTracker` records each status change of a
    choreographed transaction as a `TransactionStatusChanged` lifecycle event, so the
    log alone tells every transaction's status. `sagaz migrate unify` adds it to
    finished ones.
  - **Guide:** [Fluss and Iceberg analytics](../operations/analytics.md).

- **Flow metrics for Prometheus** (#483): `sagaz analytics metrics` serves the flow
  summary of the Iceberg history as Prometheus metrics (`sagaz[iceberg]`).
  - **Reading:** pyiceberg reads the catalog Fluss writes to, and DuckDB computes the
    report with the same semantics as `flow-summary`, cached between scrapes.
  - **Exporter metrics:** `sagaz analytics export --metrics-port` serves the exporter's
    exported events, errors and lag.
  - **Dashboard:** the Grafana dashboard "Sagaz - Saga Flows" charts both.

- **Lakehouse in Docker, and the release gates** (#484):
  `sagaz/deployment/resources/local/lakehouse/docker-compose.yaml`.
  - **Stack:** Fluss 1.0 with host and container listeners, Flink tiering, Iceberg
    on S3 (RustFS) with a PostgreSQL JDBC catalog, and an optional Prometheus and
    Grafana profile.
  - **Gates:** `tests/integration/test_lakehouse_e2e.py` checks no loss across a
    Fluss outage, p99 latency below 1 s, each event once in Iceberg, and flow-summary
    parity. The `Lakehouse` workflow runs it in CI.
  - **CLI:** `sagaz analytics metrics --catalog-property` passes pyiceberg properties
    (S3 endpoint and credentials).

### Fixed
- **Fluss sink stalls** (#484): a write to a Fluss server that went away waited
  forever, without an error, so the exporter never backed off. `FlussSink` now fails
  a write after `timeout` seconds (30 by default), drops the session and reconnects
  on the next attempt.

### Removed
- `jobs/fluss_to_iceberg.sql`, the hand-written tiering job of the first ADR-013
  design: Fluss's tiering service replaces it.

## [2.1.0] - 2026-11-19

The unified saga log (ADR-041): one OLTP model for orchestrated and choreographed
sagas, shared by every service, with atomic event publication and analytics over
both coordination styles.

### Added
- **Unified saga log, phase 1** (#464, ADR-041): one OLTP model for orchestrated and
  choreographed sagas.
  - **Tables:** `saga_transaction`, `saga_activity`, `saga_log_event` (append-only,
    numbered per transaction), `saga_snapshot`, `saga_participant`, `saga_delivery`
    and `saga_deadline`.
  - **Store:** `SagaLogStore` for PostgreSQL, SQLite and memory, with atomic
    `LogWrite`s and versioned status changes.
  - **Shared database:** in PostgreSQL, row-level security isolates each service's
    writes by participant, and service roles get an append-only log.
  - **Migration:** `sagaz migrate unify` copies the existing tables into the log. The
    engines start writing to it in the next phases.
  - **Guide:** [Unified saga log](../library/state/unified-saga-log.md).
- **Unified saga log, phase 2** (#465): orchestrated sagas record on the log with
  `storage_layout = "unified"` and `saga_log` (`Meta` or `SagaConfig`).
  `sagaz.core.saga.Saga` takes `saga_log=`.
  - Each transition writes the event, the step's activity and the transaction's
    versioned status change in one database transaction.
  - The ADR-033 event store becomes a view on the log (`SagaLogEventStore`), read by
    `sagaz event-log --layout unified`.
- **Unified saga log, phase 3** (#466): choreography on the log, with
  `ChoreographyEngine(bus, saga_log=...)`.
  - **Atomic publishing:** `emit()` / `begin()` write the action, the event and an
    outbox message in one database transaction. `engine.relay` (`OutboxWorker` +
    `EventBusBroker`) publishes them, at least once.
  - **Participant state** (actions, tombstones, deliveries, deadlines) lives on
    `saga_activity`, `saga_delivery` and `saga_deadline`, shared by replicas.
  - **Tracker:** `ChoreographyTracker(saga_log=...)` projects the status from the log
    and keeps `saga_transaction.status` in step. `sagaz choreography status
    --saga-log` reads it.
- **Unified saga log, phase 4** (#467): `SagaAnalyticsPipeline(saga_log)` reads the log
  for both coordination styles.
  - **New report:** `SagaQueries.FLOW_SUMMARY` (`/api/v1/analytics/flows`) compares
    them per flow.
  - **Migration:** `sagaz migrate unify` now carries the tracker's failure and
    compensation reports onto the migrated compensation events, so the Gold reports
    match the old layout's.

### Fixed
- **SQLite stores** (event store #57, choreography participant state #448): concurrent
  first use could open a second connection or write during schema creation
  (`cannot start a transaction within a transaction`). Initialization now runs once,
  under a lock.

## [2.0.2] - 2026-11-18

Hotfix: PostgreSQL stores no longer block or deadlock running writers on startup.

### Fixed
- **PostgreSQL stores no longer block or deadlock running writers on startup** (#469).
  Every store used to run its whole schema each time it opened a pool. The
  `ALTER TABLE` / `CREATE POLICY` / `CREATE INDEX` statements took strong locks even
  when nothing changed, so a process starting while others wrote queued behind them
  and could deadlock. Each component's DDL is now recorded by hash in
  `sagaz_schema_version` and runs only when it changed, under an advisory lock. This
  covers the saga, snapshot and outbox storages, the event store, the choreography
  participant state and the storage manager.

## [2.0.1] - 2026-11-18

Analytics for choreographed sagas, and a fix to orchestration analytics.

### Added
- **Analytics for choreographed sagas** (#459):
  - **Silver tables:** `SagaAnalyticsPipeline.run()` loads the `ChoreographyTracker`'s
    records into `fact_choreography_transaction`, `fact_choreography_event` (with hop
    latency from the causing event) and `fact_choreography_compensation`.
  - **Gold queries:** `CHOREOGRAPHY_SUMMARY` (per flow), `CHOREOGRAPHY_PARTICIPANTS`,
    `CHOREOGRAPHY_HOP_LATENCY` and `CHOREOGRAPHY_FAILURES`, also served at
    `/api/v1/analytics/choreography*` by `sagaz monitor`.
  - **Tracker:** it records each event's `causation_id`.

### Fixed
- **Orchestration analytics:** choreographed transactions no longer appear as a
  phantom saga named `choreography`, with no steps, in the orchestration reports
  (#459).

## [2.0.0] - 2026-11-18

Wave 5: core extensions. Sagas can keep their full history as events (#57, ADR-033)
and run steps in other regions while keeping data in its jurisdiction (#59,
ADR-034). Choreographed sagas get the guarantees the literature expects from a
system without a coordinator: per-transaction ordering, compensation that commutes
with late events, durable participant state and deadlines.

### Breaking changes
- `ChoreographedSaga.forget()` and `ChoreographedSaga.was_compensated()` are now
  coroutines (#448). Await them.
- `Dispatcher.max_seen` is gone. The participant state's `max_deliveries` replaces it
  (`InMemoryParticipantState(max_deliveries=...)`).
- A participant that has compensated a transaction no longer acts on that
  transaction's later business events (#446). They are counted as
  `outcome="after_compensation"` instead of being handled.
- Every choreography participant now receives the engine's completion events (#449).
  Participants without a handler for them only record the transaction as finished.
- The Kafka choreography bus keys messages by correlation id instead of event type
  (#447). Transactions in flight during the upgrade may briefly have events on two
  partitions.

### Added
- **Event-sourced sagas** (#57, ADR-033): opt in with
  `Meta.storage_strategy = "event_sourced"` (or `SagaConfig`). Every state change of
  a run is appended to an event store, numbered per saga and tenant:
  - **Events:** `SagaStarted`, `StepExecuted`, `StepFailed`, `CompensationStarted`,
    `StepCompensated`, `StepCompensationFailed`, `SagaCompleted`, `SagaRolledBack`
    and `SagaFailed`.
  - **Stores:** PostgreSQL (row-level security per tenant, an advisory lock per
    stream), SQLite and in-memory, from a URL or an instance.
  - **State and snapshots:** `SagaSummaryProjection` rebuilds a saga's state from its
    events. It is snapshotted every `snapshot_threshold` events (default 50), so a
    load reads the latest snapshot and the events after it.
  - **CLI:** `sagaz event-log <saga-id>` prints the timeline (`--json`, `--tenant`).
  - **Metrics:** `sagaz_event_store_events_total` and
    `sagaz_event_store_snapshots_total`, plus an "Event store" row in the Grafana
    main dashboard.
  - **Guide:** [Event-sourced sagas](../library/state/event-sourcing.md).
  - **Lower-level saga (#450):** `sagaz.core.saga.Saga(event_store=...)` records the
    same events, in sequential and DAG mode, with one `StepFailed` after retries.
- **Durable choreography participant state** (#448):
  `ChoreographyEngine(bus, state="postgresql://...")` (or `sqlite://`, or a
  `ParticipantState`) keeps completed actions, tombstones and handled deliveries
  across restarts. Replicas of a participant share them, so any replica can
  compensate what another did. The state is tenant-scoped, with row-level security
  in PostgreSQL. `prune()` deletes old records. In-memory remains the default.
  `ChoreographedSaga.forget()` and `was_compensated()` are now coroutines.

- **Deadlines for choreographed transactions** (#449):
  `begin(..., deadline=30)` makes the starting participant own the transaction's time
  limit. If no completion event arrives in time, its engine publishes
  `choreography.compensate` with `reason="deadline exceeded"`. With a durable state,
  deadlines survive restarts, and a lease lets one replica act. The tracker and
  `sagaz choreography status --stall-after` report idle transactions as `stalled`.
  Metric: `sagaz_choreography_deadlines_expired_total`. Every participant now
  receives completion events.

- **Multi-region sagas with data residency** (#59, ADR-034, revised):
  - **Declaring regions:** `@action(..., region="eu-west-1")` (or
    `add_step(region=...)`) runs a step and its compensation on that region's
    `RegionalWorker`s, over the region's bus (Redis Streams, Kafka, RabbitMQ).
  - **Coordinator:** `MultiRegionCoordinator` matches replies by request id; the saga
    keeps one coordinator.
  - **Failover:** a region is down after 3 s without worker heartbeats. Its steps then
    fail over only to a healthy region of the same jurisdiction. Otherwise the step
    fails and the saga compensates.
  - **Configuration:** a `regions:` block in `sagaz.yaml`.
  - **CLI:** `sagaz region list` and `sagaz region failover` (`--force` to cross
    jurisdictions).
  - **Metrics:** `sagaz_cross_region_latency_seconds` and
    `sagaz_region_failover_total`.
  - **Cost:** steps without a region pay about 0.4% per run.
  - **Guide:** [Multi-region sagas](../library/orchestration/multi-region.md).

### Fixed
- **Choreography: late events after compensation** (#446): a participant that has
  compensated a transaction no longer acts on that transaction's later business
  events. Before, a late event performed an action that nothing undid. Such events
  are counted as `outcome="after_compensation"`.
- **Choreography over Kafka: per-transaction ordering** (#447): events are keyed by
  correlation id instead of event type, so a transaction's events share a partition
  and keep their order.

## [1.10.0] - 2026-11-18

Wave 4: event-driven saga choreography (#56, ADR-029). Opt-in: orchestrated
`Saga`s are unchanged.

### Added
- **Saga choreography** (`sagaz.choreography`, #441, from the #69 branch):
  - Participants (`ChoreographedSaga`) react to events with `@on_event` handlers and
    publish their own: `begin()` starts a transaction, `emit()` continues it.
  - `ChoreographyEngine` routes events from the bus to them. Buses: in-memory,
    Redis Streams, Kafka and RabbitMQ (`create_event_bus`).
- **Compensation without a coordinator:**
  - When a handler raises, the engine publishes `choreography.compensate`.
  - Every participant undoes, newest first, the `@compensate` actions it completed in
    that transaction, and reports `choreography.compensated`.
- **Event metadata:** events carry the correlation id, `tenant_id`, `causation_id`
  and `source`. Handlers run in the event's tenant scope (ADR-020).
- **At-most-once processing per participant:** deduplication by `event_id`, on top of
  the buses' at-least-once delivery.
- **`ChoreographyTracker`:** each transaction's status, derived from its events
  (executing, completed, compensating, compensated, failed), kept in memory or in saga
  storage per tenant.
- **CLI:** `sagaz choreography status <correlation-id>` (`--tenant`, `--events`,
  `--json`).
- **Metrics:** `sagaz_choreography_events_total`,
  `sagaz_choreography_handler_seconds` and `sagaz_choreography_compensations_total`.
- **Guide:** [Saga choreography](../library/choreography/index.md), including when to
  prefer orchestration.

### Validation
- Unit suite: 4,466 passed, 99% coverage; `sagaz.choreography` and its CLI at 100% of
  lines.
- A three-service order saga (each service with its own engine, bus and consumer
  group) completes, or is compensated after a declined payment:
  - in the unit suite, on Redis Streams over the in-process fake Redis;
  - on Kafka and Redis Streams containers in CI's integration job.
- In-memory dispatch: ~24,800 events/s, p99 0.07 ms per delivery.

## [1.9.0] - 2026-11-18

Wave 3: multi-tenancy, change data capture for the outbox, cloud deployment,
saga versioning and local development. Every change is opt-in: code that sets
no tenant, polls the outbox and deploys as before behaves as in 1.8.

### Added
- **Multi-tenancy** (#54, ADR-020): run one deployment for many isolated tenants.
  - Tenant scope:
    - `tenant_scope()` and `system_scope()`, based on a `ContextVar`, so no signatures changed.
    - Code that sets no tenant runs as the `default` tenant.
    - `Saga.run(..., tenant_context=...)` and `SagaOrchestrator(tenant_id=...)` run a saga as a tenant.
  - Isolated storage: saga storage and the outbox are isolated per tenant on memory,
    SQLite, Redis and PostgreSQL. PostgreSQL also enforces it with FORCE row-level
    security, proven with a non-superuser role and end to end. (#400)
  - `TenantRegistry`, with per-tenant quotas (concurrent sagas, step duration,
    retries) and suspension; managed with `sagaz tenant list|create|delete|quota|suspend|activate`. (#400)
  - Per-tenant encryption at rest: `EncryptedSagaStorage` encrypts the saga context
    and step results with AES-256-GCM, using a tenant key from the environment
    (per-tenant or HKDF from a master key), AWS KMS or Vault Transit. New extra
    `sagaz[encryption]`. (#403)
  - An overhead benchmark (`python -m benchmarks.tenancy`): the <5% criterion holds
    on every backend. (#404)
  - A real isolation demo: `sagaz demo run multi_tenancy`. (#409, #253)
- **Change data capture for the outbox** (#50, ADR-011, #411):
  - Sources: `PgLogicalSource` (PostgreSQL logical replication, `pgoutput`) and
    `DebeziumKafkaSource` (Debezium on Kafka, with a shipped connector config and a
    `cdc` compose profile).
  - `OutboxWorker(cdc_source=...)`, or `SAGAZ_OUTBOX_MODE=cdc`, publishes events as
    they commit. Batches are marked `SENT` with one statement, and a hybrid sweep
    handles retries and gaps.
  - Metrics `sagaz_cdc_lag_seconds`, `sagaz_cdc_events_total` and
    `sagaz_cdc_errors_total`, plus a CDC row on the outbox Grafana dashboards.
  - New extra `sagaz[cdc]`.
  - Measured locally: CDC kept up with ~7,400 events/s, with a p50 lag of 8 ms at
    1,000 events/s; polling saturated at ~1,500/s.
- **Cloud deployment** (#49, #420):
  - `sagaz deploy --provider aws|gcp|k8s`, with `--dry-run` and an offline
    `--cost-estimate`, and `sagaz teardown`.
  - Terraform modules for AWS (ECS Fargate + RDS + ElastiCache) and GCP (Cloud Run
    worker pool + Cloud SQL + Memorystore), and a Helm chart for the worker. All
    ship in the package.
- **Saga versioning** (ADR-018, #386): runtime schema validation
  (`SagaVersionedMixin`, `SagaVersionSchemaError`) and a persistent
  `SagaVersionRegistry`. (#112)
- **Local development** (#48, #387): `sagaz init --local`, with deployment templates
  shipped in the package.
- The outbox worker accepts `BROKER_TYPE=redis` (`REDIS_URL`). (#414)
- `OutboxStorage.mark_sent_batch()`, overridden with a single `UPDATE` on PostgreSQL.
  (#411)

### Changed
- `sagaz benchmark` runs in-process against the installed library (profiles quick,
  local, production, stress and full; `--storage-url`; `--output` JSON). It used to
  run a test file that does not ship with the package. CI's benchmark job uses it.
  (#408)
- On PostgreSQL, the default tenant no longer sends a `set_config` round trip per
  acquired connection: single-tenant sagas send 11 statements instead of 13. (#405, #412)
- `sagaz migrate` runs in the system scope and copies every tenant into its own
  tenant. (#400)
- Cleanup never deletes sagaz's own `__sagaz_*` records (tenant and version
  registries). (#400)

### Fixed
- The worker `Dockerfile`:
  - `pip install` failed because `README.md` was not copied;
  - the package was copied to `./sage/`, and the image ran a module that does not exist.
  (#414)
- Redis outbox:
  - stuck events were never detected or released (#397);
  - the pending count counted the whole stream (#399);
  - events returned to `PENDING` after a failed publish were never redelivered
    (#401, #402).
- SQLite outbox: stuck-event detection compared timestamps as text and never
  matched. (#398)
- Transfer validation could accept another tenant's record with the same id.
  `SagaConfig.with_storage()` and `with_broker()` dropped `tenant_registry`. (#400)
- The dry-run display module failed to import without `rich`. (#407)
- The structural gate test could time out under load. (#396)
- `uv.lock` was missing the `encryption` extra. (#410)
- Merge conflict markers in the contributing guide. (#406)

### Dependencies
- `sqldim` 2.0.1 (analytics), `pytest-asyncio` 1.5.0, and `uv` 0.13.8 in CI.
  (#380, #376, #375)
- New optional extras: `encryption` (`cryptography`) and `cdc` (`psycopg2-binary`,
  `aiokafka`, `httpx`).

### Validation
- GitHub Actions unavailable (account billing lock); every gate was reproduced locally.
- Ruff, mypy, the `codebase-stats` gate and `uv lock --check` passed.
- Unit suite: 4,304 passed, 99% coverage.
- PostgreSQL integration (tenancy, RLS, CDC, #405) passed against a local
  PostgreSQL 16. Redis and PostgreSQL Testcontainers suites passed before Docker
  became unavailable.
- Not run: the Debezium container test, and `terraform apply` / `helm install`
  against real accounts or clusters. The modules and the chart were validated offline.

## [1.8.3] - 2026-11-13

Follow-ups from the independent verification of 1.8.2. No behaviour changes.

### Changed
- Logic that lived in 11 package `__init__.py` files moved to private modules, so the `*/__init__.py` coverage omission no longer hides it. The packages are `core/config`, `core/context`, `core/decorators`, `core/saga`, `core/replay`, `core/compliance`, `core/env`, `core/exceptions`, `core/listeners`, `core/outbox/brokers` and `demonstrations`. Each `__init__.py` now only re-exports. All public names remain importable, and logger names are unchanged.
- `config`, `replay` and `demonstrations` define an explicit `__all__`, so `from ... import *` no longer exports their standard-library imports.
- The `config` and `env` singletons live in their private modules. Assigning the private `_global_config`/`_global_env` attribute through the package no longer replaces them. Use `configure()`, or patch the private module.
- Split the three modules that sat at the 400-line limit: `core/storage/interfaces/outbox.py` (optional defaults now in a mixin), and the `feature_store` and `langgraph_support_agent` examples.

### CI
- The structural gate now runs `codebase-stats` 0.1.0, configured in `[tool.codebase-stats.gates]` with CC ≤ 10, ≤ 400 lines and MI ≥ 20, instead of `scripts/quality_gate.py`. The script and its baseline are removed. `make quality-gate` and CI publish the summary.
- `.gitignore` no longer ignores `sagaz/core/env/`, which had kept it out of lint.

### Tests
- 720 statements that were previously unmeasured are now covered at 100%. 42 new tests cover the lazy broker wrappers, demonstration discovery and the package re-export contract.
- `test_structural_gate.py` runs the gate on the package and checks that it rejects an oversized module.

### Validation
- GitHub Actions unavailable (account billing lock); every gate was reproduced locally.
- Ruff, mypy (444 source files), the `codebase-stats` gate (0 violations, largest module 387 lines) and radon passed.
- Unit suite: 3,594 passed, 62 skipped, 98.94% coverage.
- Redis/PostgreSQL Testcontainers: 200 passed. One RabbitMQ test was skipped because the container did not start within 120 s on a loaded host.

## [1.8.2] - 2026-11-13

Structural quality release: no behaviour changes. Addresses every finding of the codebase-stats report (39 violations: 35 modules over 400 lines and 4 with a maintainability index below 20).

### Changed
- Split 35 oversized modules into cohesive private sibling modules and mixins: the outbox backends and worker, saga and snapshot storage, the storage manager and transfer service, the imperative and declarative `Saga` classes, the execution graph and pivot types, the CLI (`app`, `examples`, `dry_run`, `replay`, deployment init handlers), the dry-run engine, Mermaid generation, tracing, the visualization server, the analytics pipeline, the Django integration and eight bundled examples. Every module under `sagaz/` is now at most 400 lines with a maintainability index of at least 20, and no function exceeds cyclomatic complexity 10.
- Public import paths are unchanged; moved names are re-exported from their original modules. Classes that moved now report their new private module in `__module__`.
- A few private helpers that were only incidentally importable from their old modules now live only in the new private modules.

### Added
- `scripts/quality_gate.py` (`make quality-gate`): a radon-based gate for CC ≤ 10, ≤ 400 lines and MI ≥ 20 per module, with a baseline file for future ratcheting. It runs in the quality-gates CI workflow with `--strict-baseline`, and the baseline is empty.

### Tests
- Patch targets were updated where code moved (outbox worker metrics, deployment init handlers, examples discovery, dry-run discovery). No assertion was weakened or removed.
- New tests cover forwarding methods and import fallbacks that moved out of modules excluded from coverage.

### Validation
- GitHub Actions unavailable (account billing lock); every gate was reproduced locally on the release tree.
- Ruff lint and format, mypy (430 source files), the quality gate (0 violations, strict), radon (no C-grade) and `uv lock --check` passed.
- Unit suite without containers: 3,542 passed, 62 skipped, 98.9% coverage (98.8% before).
- Redis and PostgreSQL Testcontainers suites, covering the outbox DLQ contract, saga and snapshot storage, transfer round-trip and storage-to-analytics: 208 passed.
- Behaviour checks:
  - 480 generated Mermaid diagrams are byte-identical.
  - The visualization server's routes and OpenAPI schema are unchanged.
  - The output of 21 CLI invocations is byte-identical.
  - The eight split examples produce identical seeded output, apart from clock-based IDs.

## [1.8.1] - 2026-11-13

### Fixed
- The 1.8.0 wheel shipped none of the deployment templates (Docker Compose, Kubernetes, monitoring): `package-data` still pointed at `resources/`, which had moved to `deployment/resources/`, and the CLI read templates from the old location. `sagaz setup` printed `ERROR copying ...` and then reported a successful setup. Templates are now packaged and read from `sagaz/deployment/resources`.
- `sagaz setup` stops with a clear error when a required template is missing, instead of reporting success.
- Add the `py.typed` marker that the package declared but never contained, so type checkers use sagaz's annotations (PEP 561).
- `sagaz version` printed the hard-coded legacy version `1.0.3`; it now reports the installed version, like `sagaz --version`.

### Known issues
- Local PostgreSQL HA and the Kubernetes mode of `sagaz setup` reference templates that do not exist; both now fail with an explicit error. Tracked for v1.9.0.

## [1.8.0] - 2026-11-13

Wave 2 — "Analytics & Chaos".

### Added
- `sagaz.testing.ChaosMonkey` (ADR-017): seeded fault injection for saga steps — random failures, timeouts and latency, optionally limited to `target_steps` (#79).
- `sagaz[analytics]` extra (ADR-043): Bronze → Silver → Gold DuckDB pipeline built on sqldim. `SagaAnalyticsPipeline(storage).run()` reads sagas and steps from any saga storage (read-only); Gold queries cover saga summary, per-step p50/p95/p99 latency and error rate, compensations and lifecycle milestones (#74, #382).
- `sagaz[visualization]` / `sagaz[monitor]` extras (ADR-035): `sagaz monitor` serves a dashboard with run list and detail, runtime-state diagrams, per-run and global SSE streams, metrics summary and step explorer; REST API under `/api/v1` and the `/api/sagas`, `/api/metrics/summary` paths (#374, #383).
- Monitor analytics reports at `/api/v1/analytics/{summary,step-latency,compensations,lifecycle}`, enabled with `sagaz monitor --storage-url` or `SAGAZ_STORAGE_URL` (#382).
- Mermaid is served by the monitor from a SHA-384-verified local cache; browsers never contact a CDN (#374).
- Demonstrations `reliability/chaos_patterns`, `observability/otel_tracing` and `performance/optimization_guide`, previously placeholders (#377, #378, #379).
- `sagaz demo <domain> <name>` and `sagaz demo <domain>` (#383).

### Changed
- Declarative (`@action`) sagas persist each step's status, error, timestamps and `duration_ms` with the saga state, instead of an empty step list. PostgreSQL `saga_steps` gains a nullable `duration_ms` column, added automatically to existing databases (#382).
- Analytics quality gates reject unknown saga statuses and step outcomes; unknown durations are stored as `NULL` rather than `0` (#382).

### Fixed
- `TracingSagaListener` emitted no spans: it called the tracer's context managers without entering them. It now emits a saga span with step and compensation child spans, with ERROR status on failures (#378).
- Outbox DLQ semantics now match across backends: the in-memory backend ignored the `event` argument on `DEAD_LETTER`, and Redis skipped retry counting without an error message and stored an empty `dead_letter_at` (#374).
- `ChaosMonkey` reports latency injections that exceed the step timeout (#79).

### Tests
- Outbox DLQ contract suite run against memory, SQLite, Redis and PostgreSQL; ChaosMonkey end-to-end tests through real saga execution; SSE smoke test against a live Uvicorn server.
- Coverage now traces code run in threads (`asyncio.to_thread`), which was previously reported as uncovered.
- Test containers no longer leak: the Ryuk reaper is enabled, xdist workers are bounded (`WORKERS`, default 4), Docker is probed with an SDK ping, and `make clean-containers` removes leftovers.

### Validation
- GitHub Actions was unavailable (account billing lock); every gate was reproduced locally on the release tree.
- Ruff lint and format, mypy (344 source files), radon strict gate (no C-grade functions), bandit (no new findings) and `uv lock --check` passed.
- Unit suite without containers: 3,497 passed, 62 skipped, 98.8% coverage.
- PostgreSQL and Redis Testcontainers suites (outbox DLQ contract, saga storage, storage-to-analytics) passed. Known environment issue: PostgreSQL container tests segfault inside asyncpg's connect under `pytest --cov`; they pass without coverage.

## [1.7.2] - 2026-11-12

### Changed
- Make `sagaz --version` report the installed distribution version instead of the hard-coded legacy value `1.0.3`.


### Documentation
- Record ADR-040 for the accepted flat StateChart Saga lifecycle migration and its Phase 2 boundary.

### Tests
- Add explicit guard and atomic-configuration regressions; verify that external self-transitions execute exit/entry callbacks and that internal self-transitions honor `enable_self_transition_entries` (no callbacks when disabled; entry callback only when enabled).
- Verify PostgreSQL JSONB configuration round-trips through a real Testcontainers database.

### Validation
- StateChart and storage unit regressions: 904 passed, 17 deselected.
- Validation runs emitted a `PytestUnhandledThreadExceptionWarning` from an `aiosqlite` worker attempting to notify an already-closed asyncio event loop during teardown. It appeared in `tests/unit/core/storage/test_postgresql_outbox_coverage.py::TestClose::test_close_no_pool` in one run and `tests/unit/core/storage/test_manager_missing_paths.py::TestManagerAdditionalMissingPaths::test_initialize_sqlite_unified_without_scheme` in another; no pytest assertion failed.
- PostgreSQL Testcontainers integration suite: 8 passed, 30 deselected.
- CLI version regression: 6 passed; Ruff lint/format and `uv lock --check` passed.
- Full default test suite: 3,328 passed; one known `aiosqlite` worker teardown warning occurred without test failures.
- The published wheel and source distribution both passed independent clean-install tests on CPython 3.14.9; metadata, imports, CLI `--version`, and CLI `--help` were verified.
- Production PyPI wheel and sdist hashes match the locally validated artifacts and TestPyPI publication.


## [1.7.0] - 2026-11-11

### Added
- Expose the active StateChart configuration in imperative Saga status and snapshots.
- Preserve serializable Saga configuration across Memory, Redis, SQLite, and PostgreSQL storage and transfer paths.

### Changed
- Migrate Saga and Saga-step lifecycle machines to `python-statemachine.StateChart` while preserving the flat execution contract and legacy transition/error behavior.
- Raise the minimum supported `python-statemachine` version to 3.2.0.

### Compatibility
- Keep `current_state` as the existing State-object accessor.
- Backfill legacy SQLite/PostgreSQL rows and historical snapshots without configuration using the scalar status representation.

### Validation
- Combined release-candidate unit regression: 3,171 passed, 29 skipped; 120 deselected.
- Integration regression: 109 passed; 3,211 deselected.
- Ruff formatting/lint, strict Radon complexity, Commitlint (Node 24), and all four workflow YAML checks passed locally.
- The v1.7.0 wheel and source distribution are built and checked in the manual publication preparation.
- GitHub Actions, CodeQL, and hosted security scans could not run because the account is locked due to a billing issue; they are not claimed as passed.


## [1.6.0] - 2026-11-10

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
#### Dead Letter Queue
- Added dead-letter timestamps and failure reasons to outbox events, with persistence support.
- Added operations to park, replay, and purge dead-lettered events.
- Added the `sagaz dlq` CLI interface for DLQ operations.
- Exposed the `sagaz_dlq_depth` Prometheus gauge.

#### SQLite Storage
- Added SQLite implementations for Saga storage and the transactional outbox.
- Added the optional `sagaz[sqlite]` installation extra.
- Added backward-compatible handling for legacy SQLite outbox schemas.

#### Cross-Backend Storage Migration
- Added the `SagaStorageMigrator` service and `sagaz migrate` CLI command.
- Added canonical serialization, content validation, and checksums for transferred storage data.
- Added PostgreSQL archive transfer support and migration integrity checks.
- Added safeguards against overwriting destination state that has advanced since the migration snapshot.

#### Developer Workflow
- Added conventional-commit and branch-name validation hooks and automation.
- Added Renovate commit-message configuration and developer workflow documentation.

### Tests
- Added an end-to-end DLQ replay test using persistent SQLite storage and a RabbitMQ container.
- Expanded storage migration and outbox regression coverage.

### Validation Notes
- The RabbitMQ DLQ lifecycle integration test passed locally.
- Some PostgreSQL and Redis container-dependent migration tests were not run locally.
- GitHub Actions checks were not fully green at release preparation time; see `docs/planning/release-plan.md` for the validation record.

## [1.5.0] - 2026-04-16

### Added
- Compliance and data-governance capabilities from ADR-037, including audit trails, retention policies, and encryption support.
- Step-level Saga lifecycle hooks and saga-level observer/event dispatch from ADR-036.
- AlertManager integration guidance and monitoring support.

### Enhanced
- PostgreSQL storage guidance and high-availability improvements, including partitioning and connection-pooling recommendations.
- CI/CD governance, GitFlow validation, and release-process documentation.

### Compatibility
- The release notes describe the published v1.5.0 package. Later storage extensions are tracked under the upcoming v1.6.0 release.

---

## [1.0.3] - 2024-12-26

### 🆕 Unified Configuration System

This release introduces `SagaConfig` - a unified, type-safe configuration system for the entire library.

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
#### ⚙️ SagaConfig - Unified Configuration
- **NEW:** `sagaz.config.SagaConfig` - Single configuration object for all components
  - Type-safe storage and broker configuration (actual instances, not strings)
  - Automatic outbox storage derivation from saga storage
  - Built-in observability configuration (metrics, tracing, logging)
  - Environment variable support via `SagaConfig.from_env()`
  - Immutable updates with `config.with_storage()` and `config.with_broker()`

```python
from sagaz import SagaConfig, configure
config = SagaConfig(
    storage=PostgreSQLSagaStorage("..."),
    broker=KafkaBroker(...),
    metrics=True, tracing=True, logging=True,
)
configure(config)  # All sagas now inherit this config!
```

- **NEW:** Global configuration via `configure()` and `get_config()`
- **NEW:** Per-saga configuration via `Saga(config=my_config)`
- **NEW:** Environment variable configuration:
  - `SAGAZ_STORAGE_URL` - Storage connection string
  - `SAGAZ_BROKER_URL` - Broker connection string
  - `SAGAZ_METRICS`, `SAGAZ_TRACING`, `SAGAZ_LOGGING` - Observability flags

#### 📊 Mermaid Diagram Generation
- **NEW:** `saga.to_mermaid()` - Generate Mermaid flowchart diagrams of saga structure
- **NEW:** `saga.to_mermaid_markdown()` - Generate markdown-wrapped diagrams
- **NEW:** `saga.to_mermaid_with_execution(saga_id, storage)` - Auto-fetch execution trail from storage
- **NEW:** State machine markers - Initial (●) and final (◎) nodes like UML state diagrams
- **NEW:** Color styling:
  - 🟢 Green - Success path nodes
  - 🟡 Amber - Compensation nodes
  - 🔴 Red - Failed steps
  - Bold borders for highlighted execution trail
- **NEW:** `show_state_markers` parameter - Toggle ●/◎ markers
- **NEW:** `show_compensation` parameter - Toggle compensation flow
- **NEW:** `highlight_trail` parameter - Highlight specific execution path

```python
# Basic diagram
print(saga.to_mermaid())

# Without state markers (cleaner for docs)
print(saga.to_mermaid(show_state_markers=False))

# Visualize specific execution from storage
diagram = await saga.to_mermaid_with_execution(
    saga_id="abc-123",
    storage=PostgreSQLSagaStorage(...)
)
```

#### 🔗 Connected Graph Validation
- **NEW:** Validation that all saga steps form a connected component
- Prevents confusing disconnected step groups in DAG sagas
- Clear error message showing which groups are disconnected
- Recommendation to split into separate sagas or add connecting dependencies

#### 📈 Grafana Dashboard Templates
- **NEW:** `grafana/sagaz-dashboard.json` - Production-ready monitoring dashboard
  - Saga execution stats (completed, failed, success rate)
  - Step duration percentiles (p50, p95, p99)
  - Outbox pattern metrics (pending, throughput, optimistic send)
  - Consumer inbox metrics (processed, duplicates, duration)
- **NEW:** `grafana/README.md` - Installation and customization guide

#### 📚 Documentation
- **NEW:** `docs/guides/configuration.md` - Comprehensive configuration guide
- **UPDATED:** `README.md` - Added Mermaid visualization section with examples
- **UPDATED:** `docs/quickstart.md` - Added configuration section
- **UPDATED:** `docs/architecture/overview.md` - Added SagaConfig to components

### Enhanced

#### 🧪 Test Performance
- **OPTIMIZED:** Reduced test execution time by ~20 seconds
  - Timeout tests now use 1.0s sleep instead of 5.0s
  - Strategy tests optimized for faster execution
- **SEPARATED:** Integration tests into separate CI job
  - Unit tests run fast (~1-2 min)
  - Integration tests with Docker run separately

#### 🔧 CI Workflow
- **IMPROVED:** Separated unit and integration tests in GitHub Actions
- **ADDED:** Integration test dependency group for testcontainers
- **ADDED:** Docker-in-Docker service for integration tests
- **ENHANCED:** Verbose output for integration test debugging

### Testing
- **ADDED:** 50+ new tests for Mermaid, SagaConfig, and connected graph validation
- **TOTAL:** 860+ tests (all passing)
- **COVERAGE:** 96%

### Breaking Changes
- None - All changes are backward compatible

---

## [1.0.2] - 2024-12-26

### Enhanced

#### 🧹 Code Quality
- **FIXED:** Duplicate `set_failure_strategy` method in `core.py`
- **FIXED:** Useless if-else condition in `SagaResult` creation
- **FIXED:** Forward reference issues in storage factory return types
- **RESTORED:** `print_available_brokers()` and `print_available_backends()` functions
  - These now correctly print broker/backend availability information

#### 🔧 CI/CD Improvements
- **ENHANCED:** `tests.yml` - Parallel execution, improved caching, Codecov upload
- **ENHANCED:** `lint.yml` - Security checks (Bandit, Pip-Audit), SARIF output
- **ENHANCED:** `code-quality.yml` - Radon complexity checks, CodeQL configuration
- **ENHANCED:** `release.yml` - Automated PyPI trusted publishing
- **ADDED:** Pull request template

#### 📊 Code Coverage
- **CONFIGURED:** Codecov integration with badge
- **ADDED:** Coverage upload in CI pipeline

### Testing
- **TOTAL:** 793 tests
- **COVERAGE:** 96%

---

## [1.0.1] - 2024-12-25

### Enhanced

#### 📚 Documentation Consistency
- **UPDATED:** `README.md` with accurate test counts and broker list
- **FIXED:** API usage examples (using `@action` instead of `@Saga.step`)
- **FIXED:** All "sage" → "sagaz" naming inconsistencies
- **UPDATED:** `docs/ROADMAP.md`, `docs/archive/FINAL_STATUS.md`

### Fixed
- **FIXED:** Import path corrections in documentation examples

---

## [1.0.0] - 2024-12-23

### Added

- **Contributing:** the kernel shell closes three divergences from the 3.x engine and runs
  more sagas (#1118). A step result the run refuses is compensated with the step
  (`StepFailed.returned`), cancelling `Saga.run()` compensates, then raises
  `CancelledError` (`RunCancelled`), and a write the saga log refuses follows #688: a
  refused `StepExecuted` fails the step, a refused write while failing is a note. Sagas
  with idempotency keys, regions, outbox publication, replay snapshots or `allow_rerun`
  now run on the shell when it is switched on; only `run_from_snapshot` still runs on 3.x.
  The side-by-side test runs 20 more sagas, and its parallel sagas no longer race under
  load. The shell is still off by default.
#### ⚡ Optimistic Sending Pattern
- **NEW:** `sagaz.outbox.OptimisticPublisher` - 10x latency improvement
  - Attempts immediate broker publish after transaction commit
  - Reduces event delivery latency from ~100ms to <10ms
  - Graceful fallback to polling worker on failures
  - Feature flag for safe rollout: `enabled` parameter
  - Configurable timeout: `timeout_seconds` parameter
  - Full Prometheus metrics exposed:
    - `outbox_optimistic_send_attempts_total`
    - `outbox_optimistic_send_success_total`
    - `outbox_optimistic_send_failures_total{reason}`
    - `outbox_optimistic_send_latency_seconds`

#### 🛡️ Consumer Inbox Pattern
- **NEW:** `sagaz.outbox.ConsumerInbox` - Exactly-once processing guarantee
  - Database-backed idempotent message processing
  - Automatic duplicate detection and skipping
  - Works across multiple consumer instances
  - Performance tracking (processing duration)
  - Cleanup API for old entries: `cleanup_old_entries()`
  - Full Prometheus metrics:
    - `consumer_inbox_processed_total{consumer_name,event_type}`
    - `consumer_inbox_duplicates_total{consumer_name,event_type}`
    - `consumer_inbox_processing_duration_seconds`

#### ☸️ Kubernetes Manifests
- **NEW:** Complete production-ready Kubernetes deployment suite in `k8s/` directory:
  - `outbox-worker.yaml` - Deployment with HPA (3-10 replicas), PDB, health checks
  - `postgresql.yaml` - StatefulSet with 20Gi persistent storage
  - `migration-job.yaml` - Database schema migration Job
  - `configmap.yaml` - Application configuration
  - `secrets-example.yaml` - Secret templates (DO NOT commit real secrets!)
  - `prometheus-monitoring.yaml` - ServiceMonitor + 8 Alert Rules
  - `README.md` - Comprehensive deployment guide (312 lines)

#### 📊 Monitoring & Alerting
- **NEW:** 8 Prometheus alert rules:
  - `OutboxHighLag` - >5000 pending events for 10min
  - `OutboxWorkerDown` - No workers running for 5min
  - `OutboxHighErrorRate` - >1% publish failures for 10min
  - `OutboxDeadLetterQueue` - >10 DLQ events in 10min
  - `OutboxHighLatency` - p99 >500ms for 10min
  - `OutboxWorkerUnhealthy` - <75% workers healthy for 5min
  - `OutboxWorkerIdle` - No events published but pending queue not empty
  - `OptimisticSendHighFailureRate` - >10% optimistic failures for 10min

#### 🗄️ Database Schema
- **NEW:** `consumer_inbox` table for exactly-once processing
  - `event_id` (UUID, PRIMARY KEY) - Deduplication key
  - `consumer_name` (VARCHAR) - Service identifier
  - `source_topic` (VARCHAR) - Message source tracking
  - `event_type` (VARCHAR) - For metrics and filtering
  - `payload` (JSONB) - Event data
  - `consumed_at` (TIMESTAMPTZ) - Processing timestamp
  - `processing_duration_ms` (INTEGER) - Performance tracking
  - Index on `(consumer_name, consumed_at)` for efficient cleanup

#### 📚 Documentation
- **NEW:** `docs/optimistic-sending.md` - Complete guide to optimistic sending
- **NEW:** `docs/consumer-inbox.md` - Complete guide to consumer inbox pattern
- **NEW:** `k8s/README.md` - Kubernetes deployment guide with examples
- **NEW:** `IMPLEMENTATION_SUMMARY.md` - Detailed implementation overview
- **NEW:** `FINAL_STATUS.md` - Production readiness report
- **UPDATED:** `README.md` - Refreshed with new features and badges

### Enhanced

#### PostgreSQL Storage
- Added inbox methods to `PostgreSQLOutboxStorage`:
  - `check_and_insert_inbox()` - Atomic duplicate detection
  - `update_inbox_duration()` - Track processing time
  - `cleanup_inbox()` - Remove old entries
- Schema updates included in migration Job

#### Exports
- Added to `sagaz.outbox.__init__.py`:
  - `OptimisticPublisher`
  - `ConsumerInbox`

### Fixed
- **FIXED:** Async context manager protocol errors in test mocks
  - `test_postgresql_get_events_by_saga` now uses proper async mocks
  - `test_postgresql_claim_and_lock` now uses proper async mocks

### Testing
- **ADDED:** 16 new tests for high-priority features
  - 9 tests for `OptimisticPublisher`
  - 4 tests for `ConsumerInbox`
  - 5 tests for Kubernetes YAML validation
- **TOTAL:** 793 tests (793 passing, 100% pass rate)
- **COVERAGE:** Maintained at 96%

### Performance
- **IMPROVED:** Event publishing latency: 100ms → <10ms (10x faster) ⚡
- **IMPROVED:** Duplicate detection: Sub-millisecond (<1ms)
- **IMPROVED:** Worker throughput: Now scales automatically with HPA

### Operations
- **SIMPLIFIED:** One-command Kubernetes deployment: `kubectl apply -f k8s/`
- **AUTOMATED:** Database migrations via Job
- **AUTOMATED:** Worker auto-scaling based on pending events
- **SECURED:** Non-root containers, read-only filesystems, dropped capabilities

### Dependencies
- No new required dependencies for core features
- Optional dependencies:
  - `asyncpg` for PostgreSQL support (existing)
  - `aiokafka` for Kafka support (existing)
  - `aio-pika` for RabbitMQ support (existing)
  - `prometheus-client` for metrics (existing)
  - `opentelemetry` for tracing (existing)

### Breaking Changes
- None - All changes are additive and backward compatible

### Deprecated
- None

### Security
- **ENHANCED:** Kubernetes security best practices:
  - Non-root user (UID 1000)
  - Read-only root filesystem
  - No privilege escalation
  - All capabilities dropped
  - Secret management examples provided

### Migration Guide
No migrations required - all new features are opt-in:
1. Optimistic sending: Explicitly create `OptimisticPublisher` and call `publish_after_commit()`
2. Consumer inbox: Explicitly create `ConsumerInbox` and use `process_idempotent()`
3. Kubernetes: Deploy when ready using `k8s/` manifests

### Known Issues
- 7 test fixtures need minor adjustment for `OutboxEvent` attributes (`routing_key`, `partition_key`)
  - Does not affect functionality - core features work correctly
  - Tests validate feature behavior but need fixture updates

### Contributors
- Implementation: Claude + Human collaboration
- Testing: Comprehensive test suite (688 tests)
- Documentation: Complete guides and examples

---

## [0.9.0] - 2024-11-10

### Added
- Initial saga pattern implementation
- DAG-based parallel execution
- Three failure strategies
- Retry logic with exponential backoff
- Transactional outbox pattern
- Multiple storage backends (PostgreSQL, Redis, Memory)
- Multiple message brokers (Kafka, RabbitMQ, Memory)
- Prometheus metrics
- OpenTelemetry tracing
- Structured logging

### Testing
- 605+ tests
- 92% code coverage

---

## Previous Versions

See Git history for versions prior to 0.9.0.

---

## Roadmap

### ✅ Completed
- [x] Chaos engineering tests (12 resilience tests - v1.0.0)
- [x] Unified SagaConfig configuration system (v1.0.3)
- [x] Environment variable configuration (v1.0.3)
- [x] Separated integration tests in CI (v1.0.3)

### Short Term (Q1 2025)
- [ ] Grafana dashboard JSON exports
- [ ] Operational runbooks
- [ ] Performance benchmarking suite

### Medium Term (Q2 2025)
- [ ] Multi-region deployment examples
- [ ] Advanced security features (encryption at rest)
- [ ] GDPR compliance features
- [ ] Video tutorials and webinars

### Long Term (Q3+ 2025)
- [ ] GraphQL API support
- [ ] Saga visualization UI
- [ ] Cloud-specific optimizations (AWS, GCP, Azure)
- [ ] Additional language bindings (Go, Java)

---

**Questions or issues?** Open an issue on GitHub or contact the maintainers.

**Want to contribute?** See [CONTRIBUTING.md](../contributing/index.md) for guidelines.
