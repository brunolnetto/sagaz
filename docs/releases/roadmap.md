# Sagaz Roadmap

Where Sagaz is and where it goes next. The release ordering, entry conditions
and gates live in the [release plan](https://github.com/brunolnetto/sagaz/blob/develop/project/planning/release-plan.md); this page
summarizes it.

> **Latest release**: v2.8.0 (2026-12-21) | **In development**: v2.9.0, Orchestration Resilience | **Next**: v2.10.0, Choreography Map, Joins, Signing & Nesting

---

## Vision

**"The open-source distributed transaction platform that just works."**

Sagaz competes with AWS Step Functions, Temporal, and Azure Durable Functions by offering:
- ✅ **Transactional consistency**: state, events and consumer deduplication commit in one database transaction ([execution guarantees](../reference/execution-guarantees.md))
- ✅ **Transactional outbox pattern** (they don't have this)
- ✅ **True code-first Python** (not JSON/YAML)
- ✅ **No vendor lock-in**
- ✅ **10x cost advantage**
- ✅ **Sub-10ms latency**

---

## Released

| Version | Wave | Theme | Highlights |
|---------|------|-------|------------|
| v1.5.0 | 0 | Governance & lightweight ops | Compliance (audit trails, retention, encryption), lifecycle hooks, GitFlow governance |
| v1.6.0 | 1 | Storage extensions | Dead letter queue (`sagaz dlq`), SQLite storage and outbox, cross-backend migration |
| v1.7.0 | 1b | StateChart migration, phase 1 | Saga and step lifecycles on `StateChart` (ADR-040), configuration in snapshots |
| v1.8.0 | 2 | Analytics & chaos | `ChaosMonkey`, embedded analytics pipeline (`sagaz[analytics]`), `sagaz monitor` dashboard |
| v1.9.0 | 3 | CLI v2, CDC, tenancy | Multi-tenancy, outbox CDC, cloud deployment CLI |
| v1.10.0 | 4 | Event-driven choreography | Choreographed sagas with delivery guarantees |
| v2.0.0 | 5 | Core extensions | Event sourcing, multi-region routing with data residency |
| v2.1.0 | 6 | Unified saga log | One OLTP model for orchestrated and choreographed sagas (ADR-041) |
| v2.2.0 | 7 | Streaming & historical analytics | Saga log exported to Fluss and tiered to Iceberg, Flink SQL, Prometheus (ADR-013) |
| v2.3.0 | 8 | Maintenance, CDC & ecosystem | Step charts with pivot/taint states, a CDC reader for the saga log export, a Gradio monitor, a schema registry for saga events |
| v2.4.0 | 9 | Developer experience | Retries, durability and run-once saga ids that hold, one failure contract (`SagaFailedError`), documentation that runs, the feature × mode matrix |
| v2.5.0 | 10 | Security & typing | Signed external context storage, dependencies without known advisories, CI gates on mypy, bandit, pip-audit and coverage |
| v2.6.0 | 11 | Mode parity | Orchestrated and choreographed sagas offer the same capabilities; `sagaz.Saga` replaces the classic engine; pivots and forward recovery; an event lineage |
| v2.6.1 | 11b | Distributed correctness & reliability | Two time axes for choreography; the pivot outcomes in the stream, the log, the reports and the CLI; every alert backed by a metric; a tracker that scales; configuration checked where it is written |
| v2.6.2 | 11c | Deployment templates & fixes | `sagaz init` copies templates that exist; templates for five more topologies, each brought up in CI with a saga run through it; a topology reference of the services each needs; a compensated in-flight choreography handler undone; `sagaz.core` without upward imports or cycles |
| v2.7.0 | 12 | Choreography protocol & forward recovery | A choreography declared once, with a checked event graph, enforced roles and versions; resuming or resolving a stopped saga, orchestrated or choreographed, by API or CLI; a saga's events in order from the outbox; snapshots encrypted at rest |
| v2.7.1 | 12b | Saga reliability fixes | A step running at a crash is reported as in doubt; a cancelled saga compensates before it raises `CancelledError`; the RabbitMQ outbox heartbeat takes effect |
| v2.8.0 | 12c | 3.0 preparation | Deprecated CLI spellings and import paths warn; `sagaz migrate unify` reads in batches, checks its copy and can be rerun; the ADR-041 phase 5 cutover and the public class names inventoried, with the decisions 3.0 needs |

Details for each release are in the [changelog](changelog.md).

## In development: v2.9.0, Orchestration Resilience

Orchestrated sagas that recover without a person where they can, and wait for one where
they cannot ([milestone](https://github.com/brunolnetto/sagaz/milestone/32)).

| Theme | Issues |
|-------|--------|
| Retries | A retry policy for steps ([#973](https://github.com/brunolnetto/sagaz/issues/973)), whose first part is a longer, capped backoff for compensations ([#970](https://github.com/brunolnetto/sagaz/issues/970)) |
| Failures and crashes | Compensating a step that started but did not complete ([#968](https://github.com/brunolnetto/sagaz/issues/968)); a worker that resumes interrupted sagas ([#971](https://github.com/brunolnetto/sagaz/issues/971)); waiting for a person before a pivot ([#974](https://github.com/brunolnetto/sagaz/issues/974)) |
| Triggers | A rate limit shared by all replicas ([#972](https://github.com/brunolnetto/sagaz/issues/972)); a concurrency limit that holds under a burst ([#976](https://github.com/brunolnetto/sagaz/issues/976)) |

## Next: v2.10.0, Choreography Map, Joins, Signing & Nesting

Four independent fronts, moved from v2.7.0; each may ship on its own
when it is ready ([milestone](https://github.com/brunolnetto/sagaz/milestone/33)).

| Theme | Issues |
|-------|--------|
| The map | What a choreography looks like across services, and acyclicity ([#627](https://github.com/brunolnetto/sagaz/issues/627)) |
| Joins | A participant that waits for several events ([#629](https://github.com/brunolnetto/sagaz/issues/629)) |
| Signed events | A participant that cannot be impersonated ([#672](https://github.com/brunolnetto/sagaz/issues/672)) |
| Composition | A saga as a node of a choreography or of another saga ([#677](https://github.com/brunolnetto/sagaz/issues/677)) |
| Performance | Step listeners through the bounded dispatch ([#851](https://github.com/brunolnetto/sagaz/issues/851)); each partition's events only, on Redis and RabbitMQ ([#855](https://github.com/brunolnetto/sagaz/issues/855)) |

## Planned: v2.11.0, Deployment Topologies

Each deployment topology with the services it needs and no more, a template, a
demonstration and an end-to-end CI run
([milestone](https://github.com/brunolnetto/sagaz/milestone/34)).

| Theme | Issues |
|-------|--------|
| Topologies | Necessary and sufficient services, templates, demos and end-to-end CI ([#862](https://github.com/brunolnetto/sagaz/issues/862)) |
| Demonstrations | A demonstration per deployment topology ([#865](https://github.com/brunolnetto/sagaz/issues/865)) |
| HA preset | Partitioning SQL that runs and matches sagaz's tables ([#881](https://github.com/brunolnetto/sagaz/issues/881)) |

## Later: v3.0.0, Removals

What 2.x deprecated goes away ([#630](https://github.com/brunolnetto/sagaz/issues/630)): the classic
`sagaz.core.saga.Saga`, the old metric names, the former keyword and option spellings.

## Backlog

- **Python 3.15**: not supported yet. Renovate stays on 3.14.
- **An API reference generated from docstrings** on the documentation site.

The planning history before v2.0 (sprint calendars, alternative schedules) is archived in
[ROADMAP_2026_PLANNING.md](https://github.com/brunolnetto/sagaz/blob/develop/project/archive/legacy-docs/ROADMAP_2026_PLANNING.md).
