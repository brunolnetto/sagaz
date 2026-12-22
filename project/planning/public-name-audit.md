# Public class names: audit and 3.0.0 policy

Status: **proposal** (#692). Facts are from `develop` after v2.7.1; each disposition
marked **Decision** needs the maintainer's choice. No public class is renamed by this
document.

## Method

A script imported every public module of `sagaz` (no `_` segment, examples and
demonstrations left out) and listed each class named in a module's `__all__`, with the
modules that export it. That gives 311 exported classes:

| Package | Classes |
|---|---|
| `sagaz.core` | 229 |
| `sagaz.choreography` | 30 |
| `sagaz.versioning` | 11 |
| `sagaz.integrations` | 10 |
| `sagaz.visualization` | 8 |
| `sagaz.analytics` | 7 |
| `sagaz.dry_run` | 6 |
| `sagaz.cli` | 4 |
| `sagaz.testing` | 4 |
| `sagaz.projections` | 2 |

No class is exported under a second name. The candidates come from two searches:

- **One name on two different classes.** Five names are, listed below. A user who
  imports the wrong one gets a type that does not match, or an `except` that never
  fires.
- **Words tied to an era or a pattern:** `Legacy`, `Classic`, `Unified`, `Compat`, `Old`,
  `V2`, `Imperative`, `Base`, `Manager`, `Helper`, `Mixin`. The matches
  (`ComplianceManager`, `StorageManager`, `BaseBroker`, `BaseStorage`,
  `ConnectionManager`, `SagaContextManager`, `SagaVersionedMixin`, …) each name the role
  the class has. None is a candidate.

## Candidates

### `ParallelFailureStrategy` (two enums): a bug, fix in 2.x

| | `sagaz.core.types.ParallelFailureStrategy` | `sagaz.core.strategies.ParallelFailureStrategy` |
|---|---|---|
| Members | `FAIL_FAST`, `WAIT_ALL`, `FAIL_FAST_WITH_GRACE` | the same, with the same values |
| Exported from | `sagaz.core`, `sagaz.core.types` | `sagaz.core.strategies` |
| Used by sagaz | 7 modules | none |

They are two `Enum` classes, so their members do not compare equal. `SagaConfig`
accepts only the first. Passing the second raises
`TypeError: SagaConfig.failure_strategy must be a str or ParallelFailureStrategy, not
ParallelFailureStrategy`, although `docs/architecture/components.md` names
`sagaz.core.strategies` as its home.

**Disposition:** in 2.x, `sagaz.core.strategies` exports the `sagaz.core.types` enum
itself, the same class, and the docs name `sagaz.core.types`. Nothing breaks:
both import paths keep working and now give one type, and pickled members still
load, since they are stored by name and value. Nothing is left for 3.0.0.

### `ConcurrencyError` (two exceptions): fix the catch in 2.x, merge in 3.0.0

| | `sagaz.core.storage.ConcurrencyError` | `sagaz.core.storage.saga_log.ConcurrencyError` |
|---|---|---|
| Base | `StorageError` | `RuntimeError` |
| Raised by sagaz | never | the saga log stores (a stale `expected_version`, an activity already claimed); subclass `NotAwaitingRecoveryError` |
| Caught by sagaz | never | the tracker, unified participant state, forward recovery, the recovery CLI |

`except sagaz.core.storage.ConcurrencyError` looks right and never catches anything.

**Disposition:**
- **2.x:** the log's `ConcurrencyError` also derives from `sagaz.core.storage.ConcurrencyError`. Then both `except` clauses catch a log conflict, and nothing that catches `RuntimeError` today changes.
- **3.0.0:** one class. **Decision:** which name stays canonical. Proposed: the storage one, under `StorageError` like every other storage failure; `sagaz.core.storage.saga_log` re-exports it.

### `MissingDependencyError` (two exceptions): rename the graph one

| | `sagaz.core.exceptions.MissingDependencyError` | `sagaz.core.execution.graph.MissingDependencyError` |
|---|---|---|
| Meaning | an optional package is not installed (`pip install sagaz[...]`) | a step's compensation depends on a step that does not exist |
| Base | `Exception` | `CompensationGraphError` |
| Raised | across the backends and integrations | `_ordering.py`, building the compensation order |

The same name for "install a package" and "fix your saga definition" sends a reader
the wrong way.

**Disposition:**
- **2.x:** the graph error gets the name `UnknownStepDependencyError`. `MissingDependencyError` stays in `sagaz.core.execution.graph` as the same class under its old name, so both names catch it.
- **3.0.0:** the old name leaves that module.

**Decision:** the new name, and whether the old one should warn in 2.x. An alias of an exception class cannot warn on import without a module `__getattr__`.

### `SagaSnapshot` (two classes): rename the event store's, low priority

| | `sagaz.core.SagaSnapshot` (`sagaz.core.replay`) | `sagaz.core.storage.event_store.SagaSnapshot` |
|---|---|---|
| Meaning | a replay snapshot: the saga's state at a step, to run again from (ADR-024) | the state projected from the event store as of a sequence (ADR-033) |
| Used by | `SagaReplay`, the snapshot storages | `SagaEventStore.save_snapshot` / `latest_snapshot`, 6 modules |

They are different concepts, matching `SnapshotKind.REPLAY` and
`SnapshotKind.PROJECTION` in the unified log.

**Decision:**
- **Proposed:** rename the event store's to `ProjectionSnapshot` in 2.x, with `SagaSnapshot` kept in `sagaz.core.storage.event_store` as the same class, and drop the old name in 3.0.0.
- **Alternative:** keep both names; the event store's is only reached by custom `SagaEventStore` implementations. If #696 folds the ADR-033 event store into the log (Decision 4 there), this one may disappear anyway.

### `UnifiedParticipantState`: keep (internal)

It is defined in `sagaz/choreography/state/unified.py` and imported by the engine. It is
in neither `sagaz.choreography.state.__all__` nor `sagaz.choreography.__all__`, and is
named once in `docs/reference/metrics.md`, as an implementation detail. "Unified" is
the ADR-041 term (`storage_layout="unified"`, "the unified saga log"), so the name
already says what it stores on. `SagaLogParticipantState` would not clarify it
materially.

**Disposition:** keep the name. No compatibility impact either way, since it is not public.

### `Saga` (two classes): out of scope

`sagaz.Saga` (`sagaz.core.decorators`) and the deprecated imperative
`sagaz.core.saga.Saga` share a name. Its removal is tracked by #544 and listed in #630.

## Distinctions to keep

These pairs look alike and mean different things. Each name stays:

- `ChoreographedSaga` and `SagaOrchestrator`: two coordination models.
- `SagaEventStore` and `SagaLogStore`: the ADR-033 event store contract, and the
  ADR-041 log contract.
- The unified saga log (ADR-041) and `StorageManager`: a data model, and a facade over
  storages.
- `compensated` and `rolled_back`: a step or participant outcome, and a whole saga's.

## Policy for 3.0.0 and after

- A public class is renamed only for a reason a user would notice: a type mismatch, an
  `except` that misses, a name that sends the reader to the wrong fix. Style alone is no
  reason.
- A rename ships in a 2.x minor release first. The new name is added, the old one is
  kept as the same class, the changelog says which to use, and #630 gets a row. The old
  name goes in 3.0.0.
- A duplicate type that breaks code today (`ParallelFailureStrategy`) is a bug: it is
  fixed in 2.x without waiting for a major release.
- A class outside every `__all__` is internal. Its name changes freely, with no alias
  and no release note.

## Follow-up

- **2.x fixes, no decision needed:** export one `ParallelFailureStrategy` from both
  paths, fix `components.md`; make the log's `ConcurrencyError` derive from the storage
  one.
- **After the decisions:** add `UnknownStepDependencyError` (and maybe
  `ProjectionSnapshot`), with their #630 rows.
