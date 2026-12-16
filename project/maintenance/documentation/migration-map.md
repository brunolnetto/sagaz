# Documentation migration map

The audit of `docs/` and the architecture proposal for its reorganization (epic #922), as approved
on 2026-12-16 with every recommended decision (D1 to D7 in §11; D7 remains a product question).
This is the record of what moves where and why; the issues track the work:

| Step | Issue | Scope |
|---|---|---|
| 0 | #923 | Repair the site build, run the strict build in CI (done, #924) |
| 1 | #925 | Publication boundary: this `project/` directory |
| 2 | #926 | Moves into the taxonomy, with redirects |
| 3 | #927 | Merges and splits |
| 4 | #928 | Content corrections |
| — | #929 | Code and documentation discrepancies |

Paths in this document are those before the migration. Line numbers refer to develop @ 6e14c699.

---


## 1. Current-state assessment

### 1.1 Facts

- **Size:** 152 Markdown pages outside `docs/archive/`, plus 32 in `docs/archive/`. The rest are
  fixtures: `tour/code/*.py|.out` (24), `examples/code/*` (2), `benchmarks/*.json` (3),
  `monitoring/alertmanager-rules.yml`, and `requirements.txt`.
- **Navigation:** 79 pages are in `nav`, about 73 are not. `exclude_docs` excludes only `archive/` and
  `STRUCTURE.md`, so **every page left out of the nav is still built and published**: 34 ADRs,
  `architecture/cdc/` (10), `implementation-plans/` (11), `future/`, `deep-dives/`, `planning/` (6),
  `ISSUE-PR-POLICY.md`, `VERSIONING_DECISION.md`, `coverage/PRAGMA_ANALYSIS.md`,
  `reference/performance-slo.md`, and others. `development/mkdocs.md` says that material is excluded;
  it is not.
- **The published site is stale.** Every Read the Docs build since 2026-12-14 has failed, for both
  versions. The last good build was 2026-11-26 (commit 8266a823). Cause: `.readthedocs.yml` sets
  `fail_on_warning: true`, and the strict build aborts with **15 warnings**, all links that leave
  `docs/` (`../../sagaz/...`, `../../.github/...`, `../../examples/...`). They come from
  `architecture/README.md`, `implementation-plans/*` (3), `development/contributing.md`,
  `development/demo-backlog.md`, `guides/kubernetes.md`, `guides/ha-postgres-quickref.md`,
  `guides/filesystem-snapshot-storage.md` and `guides/replay-storage-backends.md`.
- **CI never builds the site.** `quality-gates.yml` runs `check_doc_links.py`, which checks links as
  files on disk, so a link to `../../sagaz/x.py` passes there and still breaks MkDocs.
  `check_feature_matrix.py`, `check_release_docs.py`, `check_doc_imports.py`,
  `tests/unit/docs/test_documentation_examples.py` (tour/examples snippets) and
  `test_deployment_topologies.py` all run in CI, but none of them runs `mkdocs build`.
- **The theme config mentions an unused tool.** `extra.version.provider: mike` is set, but Read the
  Docs does not use mike.

### 1.2 Main problems

1. **Internal material is published.** It sits next to user pages: plans, trackers ("COMPLETE ✅"),
   CDC design drafts that describe flags that don't exist, coverage reports, and a "performance SLO"
   built from pytest durations.
2. **Domains are mixed.** `guides/` holds deployment (kubernetes, cloud, HA Postgres), performance
   (benchmarking), library usage and internals (step-statechart). `reference/` holds explanatory
   pages (time-axes, deployment-topologies), and `architecture/` holds a user-facing behaviour page
   (idempotency-webhook).
3. **There is no conceptual layer.** Theory is buried inside API pages: `patterns/choreography.md`
   (1119 lines: concept, API, operations and performance in one page), `consumer-inbox.md`,
   `time-axes.md`, and the pivots guide.
4. **Content is duplicated and has drifted.**
   - The first saga is explained four times.
   - The config option table appears twice; the copy in the quickstart is missing five options.
   - Two visualization-UI pages.
   - Three overlapping metrics pages.
   - Three replay/snapshot pages.
   - Three ADR indexes: `adr/README.md` is current; `decisions.md` and `architecture/README.md` are
     stale, and the README's statuses are wrong.
5. **The internals docs are outdated.** Every source path in `overview.md`, `components.md` and
   `dataflow.md` refers to the pre-`sagaz/core/` layout. Choreography, the saga log, statecharts,
   triggers, tenancy and regions are all missing. `diagrams/saga-state-machine.md` uses statuses that
   don't exist (`RUNNING`, `COMPENSATED`, `TIMEOUT`).
6. **Some guarantees are overstated or contradictory.** See §7.
7. **Some code examples are broken.**
   - `saga-replay.md`: five API misuses, checked against the code.
   - `filesystem-snapshot-storage.md`: `Saga(snapshot_storage=...)`, a parameter that doesn't exist.
   - `multi-sink-fanout.md`: listener hook names that don't exist.
   - `benchmarking.md`: scripts that don't exist.
8. **Pages fell behind v2.7.0 work.**
   - `guides/pivots-and-forward-recovery.md:204` and `reference/feature-matrix.md:140` say there is
     no choreography forward recovery; `patterns/choreography.md:1065` says engines don't read the
     protocol yet. Both shipped (#905, #757/#756/#758).
   - `observability-signals.md:261`, `alerting.md:222` and `saga-lifecycle.md:12-18` say nothing
     records `SagaResolved`. It does, since #913.

### 1.3 Coupling that a migration must respect

These references point into `docs/` from outside it.

| Referenced doc | Referenced from | Consequence of moving it |
|---|---|---|
| `monitoring/alerting.md` (+ anchors) | **published URL** in `sagaz/deployment/resources/k8s/monitoring/alertmanager-rules.yml`, `alerts/postgres-alerts.yaml`, `docs/monitoring/alertmanager-rules.yml` (`runbook_url`), k8s README, chart README; tests `test_alert_rules.py`, `test_alertmanager_rules.py` | Rules already deployed in users' clusters keep the old URL. That URL **must keep working**, including anchors. |
| `monitoring/alertmanager-rules.yml` | 3 observability tests and the k8s rules file | Update the tests in the same change. |
| `development/changelog.md` | `.github/workflows/release.yml` (release gate, lines 59, 60, 149), `test_release_workflow.py`, `test_deployment_template_paths.py`, root README | Moving it unguarded breaks the release. Update all of these in the same PR. |
| `ROADMAP.md`, `planning/release-plan.md` | `scripts/check_release_docs.py:95` and its test (requires them to agree), `.github/portfolio/curation.json`, root README | The script must learn the new paths. If release-plan goes to `project/`, it reads two roots. |
| `development/ISSUE-PR-POLICY.md` | `gitflow-compliance.yml` (in a **bot comment shown to PR authors**), `.github/skills/development-policy/SKILL.md` | If it moves to unpublished `project/`, the bot link must be a GitHub URL. |
| `development/branch-naming.md`, `contributing.md`, `commit-validation.md`, `github-branch-protection.md` | PR template, issue template, `copilot-instructions.md`, `setup-branch-protection.sh` | Path updates only. |
| `reference/saga-lifecycle.md` | ~45 code and test files (docstrings) | Keep the path **unchanged**. |
| `reference/time-axes.md` | ~10 code and test files | Keep the path, or update the docstrings. |
| `reference/execution-guarantees.md`, `feature-matrix.md` | `check_feature_matrix.py`, `check_release_docs.py`, `test_deployment_topologies.py` | Keep the paths. |
| `reference/deployment-topologies.md`, `guides/kubernetes.md`, `quickstart.md` | `test_deployment_topologies.py`, deployment READMEs | Update the tests if moved. |
| `guides/cloud-deployment.md`, `multi-region.md`, `ha-postgres-quickref.md`, `configuration.md`, `migrating-from-the-classic-saga.md`, `integrations/cdc.md`, `monitoring/observability-signals.md`, `benchmarks/tenancy-overhead.md`, `patterns/choreography.md` | `sagaz/cli/deploy.py`, `sagaz/core/saga/_saga.py` (a message shown to users), resource READMEs, values.yaml, docstrings | Path updates. User-facing strings in `sagaz/` change wording only, never behaviour. |
| `docs/tour/code/`, `docs/examples/code/` | `test_documentation_examples.py`, snippet includes | Update the test paths. |
| `docs/archive/`, `architecture/adr/`, `cdc/`, `implementation-plans/` | `check_doc_links.py`, `check_doc_imports.py` (skip lists), `test_deployment_template_paths.py` (HISTORICAL_DOCS) | Update the skip lists. |
| Published URLs `/`, `/tour/`, `/examples/` | root README, which is also the PyPI page | Keep them working (redirects). |

---

## 2. Inventory (per document)

Key: **K** keep in place · **M** move · **S** split · **G** merge · **R** rewrite (content wrong or
stale) · **A** archive (into `project/archive/`) · **X** remove (only where shown to be obsolete) ·
**P** goes to `project/` (internal, kept current).
"Pub" means it is built today.

### 2.1 Home, getting started, tour, examples

| Path | Subject | Audience | Pub | Action → destination | Notes |
|---|---|---|---|---|---|
| README.md | Landing page | new users | nav | K, R (landing) | Rewrite as an audience router: what Sagaz is, who it is for, where to start. Drop the inline first saga and link to the tour. |
| quickstart.md | Six concerns in one page | new users | nav | S, R → library/quickstart.md | Keep install, first run and next links. Listeners move to library, the config table to reference, outbox SQL is dropped (it contradicts first-saga-service:59), K8s to infrastructure, Mermaid to library. |
| tour/*.md (10) + tour/code/* | Feature tour, tested snippets | new users | nav | M → library/tour/ | Canonical first saga is `tour/first-saga`. Fix the wording in `run-once.md:20`, `listeners.md:20` and `choreography.md:19`. |
| examples/*.md (4) + examples/code/* | Walkthroughs, catalogue | users | nav | M → library/examples/ | Current. |

### 2.2 guides/

| Path | Subject | Pub | Action → destination | Notes |
|---|---|---|---|---|
| first-saga-service.md | Production path for a saga | nav | S → library/first-saga-service.md; §3 run-once table → reference/execution-guarantees; §7 chooser → library/index.md | Overstated at :68 and :149 (§7). |
| configuration.md | SagaConfig how-to and option tables | nav | S → library/configuration.md (how-to) + reference/configuration.md (tables, merged) | :169-171 claims the outbox is atomic, which is false (§7). |
| local-development.md | `sagaz init/dev` with Compose | nav | M → library/local-development.md | — |
| migrating-from-the-classic-saga.md | Migration guide | nav | M → releases/migrating-from-the-classic-saga.md | Linked from `_saga.py` (user message) and README. |
| pivots-and-forward-recovery.md | Pivots and recovery API | nav | M, R → library/orchestration/pivots-and-forward-recovery.md; theory → concepts/pivots.md | Stale at :204 and :211-216. |
| step-statechart.md | Step charts, resuming compensation | nav | M → library/orchestration/step-statechart.md | Uses `@step(pivot=)` while other pages use `@action`; contains "phase 2" jargon. |
| multi-tenancy.md | Tenants | nav | S → library/orchestration/multi-tenancy.md; RLS roles → infrastructure/; CLI → operations/ | — |
| multi-region.md | Regions | nav | S → library/orchestration/multi-region.md; failover → operations/ | Overstated at :92. |
| mermaid.md | Diagrams | nav | M → library/diagrams.md | Canonical diagram page. |
| unified-saga-log.md | Saga log | nav | S → library/state/unified-saga-log.md; tables, failure rules → reference/; roles → infrastructure/; export, migrate → operations/; status box → project/ | — |
| event-sourcing.md | Event store | nav | M → library/state/event-sourcing.md; events table → reference/saga-lifecycle | Event table is incomplete. Decide whether the event store is "legacy or optional" next to the unified log (open decision D7). |
| saga-replay.md | Replay and time travel | nav | M, R → library/state/saga-replay.md | 5 broken examples, plus a false ComplianceConfig encryption claim. |
| replay-storage-backends.md | Snapshot backends | nav | G, R → library/state/snapshot-storage.md | Calls `health_check()`, which doesn't exist; hybrid example has a logic bug. |
| filesystem-snapshot-storage.md | FS snapshot backend | nav | G into snapshot-storage.md | Broken `snapshot_storage=` usage. |
| kubernetes.md | Kustomize deploy | nav | S → infrastructure/deployment/kubernetes.md; scaling, troubleshooting → operations/ | — |
| cloud-deployment.md | `sagaz deploy` | nav | M → infrastructure/deployment/cloud.md | Image tag `1.9.0` is stale. |
| ha-postgres-quickref.md | HA PostgreSQL | nav | S, R → infrastructure/deployment/ha-postgres.md + operations/runbooks/postgres.md | Partitions tables that no code writes (needs verification); header says v1.1.2. |
| benchmarking.md | Benchmarks | nav | R → operations/performance/benchmarking.md | Cites scripts that don't exist and unsourced numbers. |
| visualization-ui.md | Monitor CORS/auth stub | nav | G into operations/visualization-ui.md | Duplicate. |

### 2.3 patterns/, integrations/

| Path | Pub | Action → destination | Notes |
|---|---|---|---|
| patterns/choreography.md | nav | S → library/choreography/ (one page, or 2–3); theory → concepts/orchestration-and-choreography.md; scaling, metrics, performance → operations/; delivery table → reference/execution-guarantees | Stale at :1065. |
| patterns/consumer-inbox.md | nav | S → library/messaging/consumer-inbox.md; theory → concepts/idempotency.md; maintenance → operations/ | Invalid PG SQL (`DELETE … LIMIT`). |
| patterns/dead-letter-queue.md | nav | M, R → library/messaging/dead-letter-queue.md; recovery → operations/runbooks | Diagram describes a consumer-side DLQ topic; sagaz's DLQ is an outbox row state. |
| patterns/multi-sink-fanout.md | nav | R → library/messaging/listener-fanout.md | Hook names wrong; claims parallel execution, but listeners run sequentially. |
| patterns/optimistic-sending.md | nav | R → library/messaging/optimistic-sending.md | "Zero risk", "~100 ms" and "10x" are false; ConfigMap keys are read by nothing. |
| integrations/webhook-status-tracking.md | nav | M → library/integrations/ | Doesn't say that tracking is in-memory per process. |
| integrations/cdc.md, cdc-debezium.md | nav | M → library/integrations/ (provisioning parts → infrastructure/) | They contradict each other on draining, and document two compose stacks. |
| integrations/schema-registry.md | built, not in nav | M → library/integrations/, add to nav | Envelope list is missing trace_context/lineage/deadline. |

### 2.4 monitoring/, benchmarks/, demonstrations/, coverage/

| Path | Pub | Action → destination | Notes |
|---|---|---|---|
| monitoring/alerting.md | nav | M → operations/alerting.md **plus a redirect from the old URL (anchors kept)** | Most current ops page. |
| monitoring/alertmanager-rules.yml | fixture | M → operations/alertmanager-rules.yml (tests updated), or K | Open decision D4. |
| monitoring/OBSERVABILITY_REFERENCE.md | nav | G, R → reference/metrics.md + operations/observability.md | "Dec 2024"; wrong paths, functions, span names and alerts. |
| monitoring/METRICS_COMPATIBILITY.md | nav | G → reference/metrics.md; the 2.6 rename table → releases/ | Alerts that don't exist. |
| monitoring/observability-signals.md | nav | S → reference/metrics.md (semantics); #734–#737 log → project/ | Stale at :261. |
| monitoring/visualization-ui.md | nav | M → operations/visualization-ui.md (canonical) | — |
| monitoring/fluss-iceberg-analytics.md | nav | S → operations/analytics.md; stack → infrastructure/; release gates → project/ | — |
| benchmarks/*.md + *.json | nav | M → operations/performance/ | tenancy-overhead headline numbers are pre-#405. |
| demonstrations/observability.md | built, not in nav | M → operations/tracing.md, add to nav | Its span model is the correct one. |
| coverage/PRAGMA_ANALYSIS.md | built, not in nav | A | Entirely stale. |

### 2.5 reference/

| Path | Pub | Action | Notes |
|---|---|---|---|
| feature-matrix.md | nav | K | Stale at :140. |
| execution-guarantees.md | nav | K (canonical guarantees page) | The most careful page. Stale at :193. |
| configuration.md | nav | K, G (absorbs guides/configuration tables), R | Documents unused env vars and wrong metric names (§8). |
| choreography-protocol.md | nav | K; protocol-vs-policy section → concepts/ | — |
| saga-lifecycle.md | nav | K (path is pinned by ~45 code files); upgrade section → releases/; "who implements what" → project/ | Stale at :12-18 and :586. |
| time-axes.md | nav | K (path pinned by code); theory → concepts/time-and-ordering.md, normative rules stay | — |
| deployment-topologies.md | nav | M → infrastructure/topologies.md (test updated) | Explanatory, not normative. |
| performance-slo.md | built, not in nav | A | Not an SLO; stale. |

### 2.6 architecture/

| Path | Pub | Action | Notes |
|---|---|---|---|
| README.md | built | R → architecture/index.md | Third ADR index, wrong statuses. |
| overview.md, components.md, dataflow.md | nav | K, **R** | Every path predates `sagaz/core/` (§8). |
| decisions.md | nav | K, trim to ADR-001..010 | Drop the 011+ summaries. |
| adr/README.md + 34 ADRs | README in nav; ADRs built | K (canonical index); add ADRs to nav as a section | Proposed: 026, 028, 044, 045 (open decision D3). |
| diagrams/outbox-flow.md | nav | K | — |
| diagrams/saga-state-machine.md | nav | K, R | Wrong statuses. |
| diagrams/k8s-topology.md | nav | M → infrastructure/ | — |
| idempotency-webhook-behavior.md | nav | M → reference/webhook-idempotency.md | User-facing behaviour, current. |
| adr-dependencies-complete.md | nav | A | Stale snapshot. |
| .adr-update-tracker.md | built | X | It says it is no longer needed. |
| adr-roadmap-dependencies.md, cli-command-order.md | built | A | Stale. |
| cdc/ (10) | built | A | Pre-implementation drafts; describes flags that don't exist. |
| deep-dives/compensation-graph-deep-dive.md | built | A | Banner says "historical"; paths are wrong. |
| future/ (2) | built | A | Superseded by ADR-029/034/013. |
| implementation-plans/ (11) | built | A | All delivered. |

### 2.7 development/, planning/, root

| Path | Pub | Action → destination |
|---|---|---|
| development/contributing.md | nav | M → contributing/index.md |
| development/branch-naming.md + commit-validation.md | nav / built | G → contributing/branches-and-commits.md |
| development/testing.md, makefile.md, engineering-policies.md | nav | M → contributing/ |
| development/mkdocs.md + STRUCTURE.md | nav / excluded | G, R → contributing/documentation.md (states the domain boundaries of this proposal) |
| development/demo-module-template.md | built | M → contributing/demonstrations.md |
| development/changelog.md | nav | M → releases/changelog.md (release.yml and tests updated in the same PR) |
| development/github-branch-protection.md | built | P → project/engineering/branch-protection.md |
| development/ISSUE-PR-POLICY.md | built | P → project/governance/issue-pr-policy.md; short public summary stays in contributing |
| development/VERSIONING_DECISION.md | built | P → project/governance/decisions/versioning-2026-04.md |
| development/GITFLOW_IMPLEMENTATION.md | built | A |
| development/demo-backlog.md | built | P → project/planning/demo-backlog.md (flagged stale) |
| ROADMAP.md | nav | M → releases/roadmap.md (public summary; check_release_docs updated) |
| planning/release-plan.md | built | P → project/planning/release-plan.md (check_release_docs updated) |
| planning/release-dag.md, release-review-next.md | built | A (curation.json updated) |
| planning/{sqlite-backend,storage-migration,visualization-ui}-design.md | built | X (5-line placeholders; features shipped) |
| archive/ (32) | excluded | M → project/archive/legacy-docs/ |

---

## 3. Final domain boundaries

| Domain | Answers | Belongs | Does not belong |
|---|---|---|---|
| `library/` | "How do I do X with Sagaz?" | Tour, examples, task guides, API usage, user-side error handling | Theory beyond a short motivation; normative tables; deployment |
| `concepts/` | "What is the problem and why this design?" | Theory independent of Sagaz, each page with three marked parts: *established theory*, *Sagaz's interpretation*, *limitations*, plus literature | API calls beyond a minimal illustration |
| `infrastructure/` | "What can host it and how do I stand it up?" | `topologies.md` (technology-independent) and `deployment/` (Compose, K8s, cloud, HA Postgres, CDC/lakehouse stacks) | Day-2 operations |
| `operations/` | "How do I run and diagnose it?" | Alerting, observability, tracing, monitor UI, analytics, performance, runbooks | Install steps |
| `architecture/` | "How is Sagaz built internally?" | Overview, components, dataflow, diagrams, ADRs | User how-to |
| `reference/` | "What exactly does it expose and guarantee?" | Guarantees, feature matrix, configuration, metrics, lifecycle tables, protocol, time rules, webhook idempotency | Narrative and issue history |
| `contributing/` | "How do I contribute?" | Public setup, workflow, tests, conventions, docs guide | Internal policy detail, plans |
| `releases/` | "What changed and how do I upgrade?" | Changelog, migration guides, roadmap summary, deprecations | Design detail |
| `project/` (repo root, not published) | Internal engineering memory | Plans, governance, branch protection, investigations, archive | Anything a user needs |

---

## 4. Proposed trees

Pages marked † are created **only by extracting content that already exists** (§2). None is a
placeholder. Pages marked ‡ need new prose and are deferred to phase 4, each behind its own approval.

```text
docs/
├── README.md                      # landing (rewritten router)
├── library/
│   ├── index.md †                 # feature chooser (from first-saga-service §7)
│   ├── quickstart.md
│   ├── tour/ (10 pages + code/)
│   ├── examples/ (4 pages + code/)
│   ├── first-saga-service.md
│   ├── configuration.md
│   ├── local-development.md
│   ├── diagrams.md
│   ├── orchestration/  pivots-and-forward-recovery, step-statechart, multi-tenancy, multi-region
│   ├── choreography/   choreography.md (split from patterns/choreography)
│   ├── messaging/      consumer-inbox, dead-letter-queue, optimistic-sending, listener-fanout
│   ├── state/          unified-saga-log, event-sourcing, saga-replay, snapshot-storage
│   └── integrations/   webhook-status-tracking, cdc, cdc-debezium, schema-registry
├── concepts/                       # phase 4, from extracted theory
│   ├── index.md †
│   ├── orchestration-and-choreography.md †
│   ├── pivots.md †
│   ├── idempotency.md †
│   ├── time-and-ordering.md †
│   ├── sagas-and-compensation.md ‡
│   └── delivery-guarantees.md ‡
├── infrastructure/
│   ├── topologies.md               # from reference/deployment-topologies
│   ├── k8s-topology.md
│   └── deployment/  kubernetes, cloud, ha-postgres
├── operations/
│   ├── alerting.md, alertmanager-rules.yml (D4), observability.md, tracing.md,
│   ├── visualization-ui.md, analytics.md
│   ├── performance/  benchmarking, tenancy-overhead(.md/.json), cdc-outbox(.md/.json)
│   └── runbooks/     postgres.md (from ha-postgres split)
├── architecture/
│   ├── index.md, overview.md, components.md, dataflow.md, decisions.md
│   ├── adr/ (README + accepted ADRs; see D3)
│   └── diagrams/ outbox-flow, saga-state-machine
├── reference/
│   ├── execution-guarantees.md, feature-matrix.md, configuration.md, metrics.md †,
│   ├── saga-lifecycle.md, choreography-protocol.md, time-axes.md, webhook-idempotency.md
│   └── errors.md †                 # exception table from quickstart and first-saga-service
├── contributing/
│   ├── index.md, branches-and-commits.md, testing.md, makefile.md,
│   └── engineering-policies.md, documentation.md, demonstrations.md
└── releases/
    ├── changelog.md, roadmap.md, migrating-from-the-classic-saga.md
    └── metrics-renames-2.6.md †    # from METRICS_COMPATIBILITY

project/                            # NOT published (outside docs_dir)
├── README.md                       # what lives here, and that docs/ is canonical
├── planning/      release-plan.md, demo-backlog.md
├── governance/    issue-pr-policy.md, decisions/versioning-2026-04.md
├── engineering/   branch-protection.md, observability-signals-history.md
├── maintenance/documentation/  migration-map.md (this map, kept as record)
└── archive/       legacy-docs/ (old docs/archive), cdc-design/, implementation-plans/, future/,
                   adr-planning/ (roadmap-dependencies, dependencies-complete, cli-command-order),
                   reports/ (PRAGMA_ANALYSIS, performance-slo, release-dag, release-review-next,
                   GITFLOW_IMPLEMENTATION, compensation-graph-deep-dive)
```

`project/` gets no `design/` or `templates/` folders, because there is nothing to put in them yet. The
exception is ADR-044/045 if you pick "move" in D3.

## 5. Proposed navigation

```text
Home
Library
  Get started:      Quickstart · Tour (overview + 9) · Your first saga service · Local development · Configuration
  Examples:         Overview · Order fulfilment · Wire transfer · Shipped examples
  Orchestration:    Pivots and forward recovery · Step charts · Multi-tenancy · Multi-region · Diagrams
  Choreography:     Choreography
  Messaging:        Consumer inbox · Dead letter queue · Optimistic sending · Listener fan-out
  State & history:  Unified saga log · Event sourcing · Replay · Snapshot storage
  Integrations:     Webhooks · CDC · CDC with Debezium · Schema registry
Concepts            (appears when phase 4 extracts the pages)
Infrastructure      Topologies · Kubernetes topology · Deploy: Kubernetes · Cloud · HA PostgreSQL
Operations          Alerting · Observability · Tracing · Monitor UI · Analytics · Performance (3) · Runbooks
Architecture        Overview · Components · Data flow · Foundational decisions · ADRs (index + list) · Diagrams
Reference           Execution guarantees · Feature matrix · Configuration · Metrics · Errors · Saga lifecycle ·
                    Choreography protocol · Time axes · Webhook idempotency
Contributing        Guide · Branches & commits · Testing · Makefile · Policies · Documentation · Demonstrations
Releases            Changelog · Roadmap · Migrating from the classic Saga · Metric renames (2.6)
```

There are 9 tabs. `navigation.tabs` plus `navigation.sections` already render this shape. Nothing is
more than 3 levels deep.

## 6. Publication boundary and URL compatibility

**Publication boundary**

- `project/` lives **outside `docs_dir`**, so MkDocs cannot publish it. That is stronger than
  `exclude_docs`.
- In `mkdocs.yml`:
  - `exclude_docs` keeps only real leftovers.
  - Set `validation: nav: omitted_files: warn`, so that under `--strict` **any page that is neither
    in the nav nor listed in `not_in_nav` fails the build**. That stops internal pages from leaking
    again.
  - `not_in_nav` stays empty, or holds only intentional orphans.
  - Note on MkDocs semantics: `not_in_nav` does not exclude a page. It only silences the message
    that the page is missing from the nav.
- Links from docs to repo files (source, `.github/`, `project/`) become absolute GitHub URLs
  (`https://github.com/brunolnetto/sagaz/blob/develop/...`). Those are the links that break the build
  today.

**Redirects**

- Option A (recommended): use the `mkdocs-redirects` plugin.
  - It adds one line to `docs/requirements.txt` and is maintained by the MkDocs org.
  - The `redirect_maps` live in `mkdocs.yml`, so they are reviewable and tested by the strict build.
  - The stubs keep the `#anchor` (needed for the alert `runbook_url`s).
- Option B: Read the Docs dashboard redirects. They live outside the repo and can't be reviewed or
  tested. Not recommended.
- Every published page that moves gets a redirect: about 60 entries, generated from the migration
  map.
- The deployed alert URLs `/en/latest/monitoring/alerting/#…` keep working through their redirect.
  The rule files in the repo are also updated to the new URL.
- Unchanged paths: `reference/saga-lifecycle`, `time-axes`, `execution-guarantees`,
  `feature-matrix`, `configuration`, `choreography-protocol`, `architecture/{overview,components,dataflow,decisions,adr/*}`,
  and `README` (`/`).
- Archived and removed pages that are published today (cdc/, implementation-plans, planning, etc.)
  get **no redirect**; they return 404. Alternative: redirect them to the GitHub copy under
  `project/archive/` (decision D5).

## 7. Guarantee claims to correct (phase 4)

| Where | Claim | Problem |
|---|---|---|
| guides/configuration.md:169-171 | Deriving the outbox storage puts saga state and outbox in the same transaction | **False** in the classic layout. unified-saga-log.md:135-137 says so. |
| quickstart.md:172 | `OutboxSagaListener` gives reliable delivery | Same issue. |
| first-saga-service.md:68 | A saga id runs once even across workers | True only with shared storage, not with the in-memory default. |
| first-saga-service.md:149 | "never left half undone" | Compensation can fail (FAILED). |
| tour/run-once.md:20 | A step key does its effect once | Means at most one invocation; otherwise the step is in doubt. |
| multi-region.md:92 | Consumer group, so each request runs once | Consumer groups give at-least-once delivery; dedupe is unverified. |
| tour/choreography.md:19 | emit in the same transaction | Only with `saga_log=`. |
| patterns/optimistic-sending.md:27, 206, 351 | "Zero risk", "no data loss possible" | Duplicates possible. Code checked: it publishes without claiming the row. |
| patterns/multi-sink-fanout.md:5, 232 | Parallel fan-out | Listeners run sequentially (`_notify.py:52`). |
| choreography.md:363, execution-guarantees (ordering) | RabbitMQ ordered per queue with one consumer | `prefetch_count=100`; concurrency unverified. |
| consumer-inbox.md:474 | A failed handler leaves no claim | True only for PG `process_in_transaction`. |
| saga-replay.md:292-301 | Snapshots encrypted via ComplianceConfig | No code path for this found. |
| fluss-iceberg-analytics.md:88, 128 | "nothing lost", "exactly once" | These are release-gate results that rely on PK upserts. Unverified; state the conditions. |

## 8. Code ↔ docs discrepancies (to report as issues, not fix silently)

1. `OUTBOX_OPTIMISTIC` / `OUTBOX_OPTIMISTIC_TIMEOUT_MS` are parsed into `OutboxConfig` and used
   nowhere, so the setting does nothing. Either the docs or the code is wrong.
2. Env vars documented in reference/configuration.md but read by nothing: `LOG_FORMAT`,
   `METRICS_PORT`, `OTEL_ENABLED`, `KAFKA_TOPIC`, `HEALTH_*`, `SAGAZ_LOG_JSON`.
3. The worker entry point starts no metrics server, but the docs and k8s manifests expose 8000.
4. Webhook status tracking is an in-process dict (`fastapi.py:38`: "in-memory for demo"). It is lost
   on restart and not shared between replicas.
5. ha-postgres partitions `saga_executions` / `saga_audit_log`, but no library code writes them.
6. `docs/benchmarking.md` cites `scripts/k8s_cluster_test.py` and
   `scripts/high_throughput_benchmark.py`, which don't exist.
7. Schema-registry `CONTROL_FIELDS` has no `late` field, but `_late.py:122` adds `"late": True`.
   `choreography.stopped` has no control schema yet (#906).
8. Two CDC compose stacks (root `--profile cdc` and `local/cdc/`) are documented as if each were the
   only one.

## 9. Migration sequence (each step a reviewable PR, CI green before the next)

0. **Repair the published site (urgent, independent).**
   - Replace the 15 out-of-tree links with GitHub URLs.
   - Add a `mkdocs build --strict` step to the existing "Lint & Format" job. It installs
     `docs/requirements.txt`, takes seconds, and is deterministic. It adds no new required check.
   - Remove the unused `mike` setting.
1. **Publication boundary.**
   - Create `project/` and move the internal and archive material into it (§2: A, P, X).
   - Update `check_release_docs.py`, `check_doc_links.py` (also scan `project/`, minus the archive),
     `check_doc_imports.py`, `test_deployment_template_paths.py`, `gitflow-compliance.yml`, the skill,
     templates, `copilot-instructions.md` and `curation.json`.
   - Turn on `omitted_files: warn`.
   - Write `project/README.md` and the migration map.
2. **Structural moves with redirects.**
   - Add `mkdocs-redirects`.
   - Move the library, infrastructure, operations, contributing and releases pages, including
     changelog plus `release.yml` and its tests.
   - Update every reference in §1.3 and the new nav.
   - Pure `git mv` plus link rewrites, no content edits, so the diff is reviewable.
3. **Merges and splits of existing content:**
   - visualization ×2;
   - metrics ×3 → reference/metrics + operations/observability;
   - snapshot storage ×2;
   - config tables;
   - quickstart;
   - kubernetes / ha-postgres / unified-saga-log;
   - decisions.md trimmed;
   - errors.md extracted.
4. **Content refinement:**
   - the §7 guarantee fixes;
   - the stale v2.7.0 statements;
   - the broken examples (saga-replay, filesystem snapshot, fan-out);
   - rewriting the architecture overview, components, dataflow and state diagram against the code;
   - extracting the † concept pages.
   The ‡ concept pages and anything new are proposed separately.
5. **Validation:** strict build; nav check; old-URL sweep (fetch every redirect stub from the built
   site); confirm `project/` is absent from `site/`; the docs tests and check scripts; grep for
   remaining `docs/` paths.

Separately: open issues for §8.

## 10. Validation plan (commands)

```bash
mkdocs build --strict -d <scratch>/site            # nav, links, omitted files, redirects
test ! -e <scratch>/site/project && ! grep -rl "project/" <scratch>/site --include=*.html | grep -v github.com
for u in $(old_published_urls); do test -f <scratch>/site/$u/index.html; done   # redirect stubs exist
uv run python scripts/check_doc_links.py && uv run python scripts/check_feature_matrix.py \
  && uv run python scripts/check_release_docs.py && PYTHONPATH=. uv run python scripts/check_doc_imports.py
pytest -q tests/unit/docs tests/unit/test_check_release_docs.py tests/unit/test_release_workflow.py \
  tests/unit/cli/test_deployment_template_paths.py tests/unit/observability tests/unit/test_ci_workflows.py
grep -rn "docs/development/\|docs/guides/\|docs/monitoring/\|docs/patterns/" sagaz scripts tests .github README.md
```

## 11. Risks, ambiguities, decisions for you

- **D1. URL strategy.** (a) Move into the taxonomy folders with redirects (recommended). (b) Keep
  every file where it is and reorganize only the nav. That is cheap, but the filesystem keeps
  contradicting the domains.
- **D2. Redirect mechanism.** `mkdocs-redirects` (recommended) or RTD dashboard redirects.
- **D3. ADRs whose status is still Proposed:**
  - 028 (framework integration) is implemented, so update its status to Accepted.
  - 026 (industry examples) is mostly delivered, so mark it Accepted.
  - 044 (blueprint and role scripts) was delivered by epic #626, so mark it Accepted.
  - 045 (choreography forward recovery) is being implemented now. Options: keep it in
    `docs/architecture/adr/` marked Proposed (recommended, since code and tests link to it), or move
    it to `project/design/proposals/` until #665 closes.
  Rewriting a status is a factual change, so it needs your confirmation.
- **D4.** `alertmanager-rules.yml`: move it with operations/ and update 3 tests, or keep it at
  `docs/monitoring/` as a fixture.
- **D5.** Archived pages that are published today: let them 404 (recommended), or redirect them to
  GitHub.
- **D6.** Removals: `.adr-update-tracker.md` and the three 5-line planning placeholders. Everything
  else is archived, not deleted.
- **D7.** Event store vs unified saga log: which one the docs present as the recommended path. This
  is a product decision, not a docs decision.
- **Scope risk:** phase 2 alone touches about 150 files plus about 30 references in code, tests and
  CI. Code changes are limited to strings and docstrings that cite doc paths; library behaviour
  doesn't change. A new contributor PR that touches `docs/` while this is in flight will conflict,
  so the moves should land quickly, one PR per step.
- **Concepts are thin.** Little pure theory exists today. Two of the seven concept pages need new
  prose (‡), which I will propose separately rather than invent now.
