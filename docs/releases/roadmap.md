# Sagaz Roadmap

Where Sagaz is and where it goes next. The release ordering, entry conditions
and gates live in the [release plan](https://github.com/brunolnetto/sagaz/blob/develop/project/planning/release-plan.md); this page
summarizes it.

> **Latest release**: v3.2.0 (2027-01-02) | **In development**: v3.3.0, the choreography kernel | **Next**: v3.4.0, the embedding shell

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
| v2.9.0 | 12d | Orchestration resilience | A retry policy for steps, with permanent errors and `retry_after`; compensation retries longer and capped; compensations for steps that started; a `RecoveryWorker` that finishes sagas whose process died; a person deciding before a pivot; trigger limits shared by every replica |
| v2.10.0 | 12e | Choreography retries & joins | Choreography handlers with a retry policy, a wait cap and compensations of a handler that started; a participant that waits for several events of a transaction (`@on_all`), once, durably, within a window |
| v2.11.0 | 12f | Deployment topologies | A template for every topology that needs a service, each with a demonstration that CI runs against it: CDC without Debezium, choreography on Kafka, RabbitMQ and Redpanda, participant state and the unified log in PostgreSQL, a schema registry, partitioned trackers |
| v2.12.0 | 12g | Choreography map, signing & nesting | The map of a choreography across services, with drift and cycles; signed events; a saga as a node of another saga or of a participant; joins in the protocol; listeners off the hot path; trackers that receive only their share on Redis and RabbitMQ |
| v3.0.0 | 13 | Removals | The saga log is the only record of a saga's state (memory, SQLite, PostgreSQL, Redis); classic persistence and what 2.x deprecated are removed; `sagaz migrate unify` moves a 2.x database |
| v3.0.1 | 13b | Stall monitor on the saga log | `SagaStallMonitor` and the webhook status endpoint read the saga log; the documentation follows the writing rules |
| v3.1.0 | 14 | Kernel foundations | Steps within a level run and compensate in a fixed order, the order decorated steps are written in; the first pieces of the deterministic saga kernel (ADR-046); a `pg_logical` change no longer waits for a missed server wakeup |
| v3.2.0 | 15 | Orchestration kernel | `Saga.run()` runs on the deterministic saga kernel by default, with the 3.x engine as an opt-out; the kernel's state rebuilds from the saga log; steps and hooks run on a copy of the context, and hooks can return their changes |

Details for each release are in the [changelog](changelog.md).

## Backlog

- **Python 3.15**: not supported yet. Renovate stays on 3.14.
- **An API reference generated from docstrings** on the documentation site.

The planning history before v2.0 (sprint calendars, alternative schedules) is archived in
[ROADMAP_2026_PLANNING.md](https://github.com/brunolnetto/sagaz/blob/develop/project/archive/legacy-docs/ROADMAP_2026_PLANNING.md).
