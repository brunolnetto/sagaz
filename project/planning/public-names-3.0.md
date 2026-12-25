# Public names at 3.0.0: audit and policy (#692)

Status: **decided** for 3.0.0. Part of the 3.0.0 compatibility closure (#693).

The question for each name is whether it describes a stable concept and a
responsibility, not whether it matches a style. A public class is renamed only when the
audit shows a meaningful semantic improvement; no rename is cosmetic.

## Policy

- **What is public.** A name is public when it is in a package's `__all__`, or a page of
  `docs/` tells users to import it. Anything else, a module whose name starts with `_`
  included, is internal: it may change in any release.
- **Breaking changes happen at a major version.** A public name that should go is
  deprecated first: in a minor release, with a `DeprecationWarning` that names the
  replacement and the major version that removes it, and with an entry in the changelog.
  The next major version removes it. #630 lists what 2.x deprecated for 3.0.
- **Stored data outlives versions.** Removing a name never removes the ability to read
  what an earlier version stored (the pre-2.6.0 `compensated` status still reads as
  `rolled_back`, and 2.x values encrypted with a passphrase still decrypt).
- **Real distinctions keep their names.** `ChoreographedSaga` and `SagaOrchestrator` are
  different coordination models. `SagaEventStore` (ADR-033) and `SagaLogStore`
  (ADR-041) are different contracts. ADR-041's unified saga log is not the
  `StorageManager` façade. `compensated` stays the outcome of a step or a participant,
  while a whole transaction that is undone is `rolled_back`.

## Decisions

| Name | Where | Status | Decision | Why |
|---|---|---|---|---|
| `Saga` | `sagaz` | public | **keep** | The one saga class (#537). |
| `sagaz.core.saga.Saga`, `SagaStep` | `sagaz.core.saga`, `sagaz` | public, deprecated in 2.6.0 | **removed in 3.0** | The classic imperative engine (#544). |
| `SagaResult` | `sagaz`, `sagaz.core.types` | public | **removed in 3.0** | What the classic engine's `execute()` returned. Nothing in 3.0 returns one: `Saga.run()` returns the context and raises `SagaFailedError` (with its `status`). It was not deprecated on its own, because it went with the classic engine. |
| `SagaOrchestrator` | `sagaz` | public | **keep** | It tracks runs of `sagaz.Saga`; `execute_saga` went with the classic engine. |
| `ChoreographedSaga`, `ChoreographyEngine`, `ChoreographyTracker` | `sagaz.choreography` | public | **keep** | Distinct from orchestration on purpose. |
| `SagaStepDefinition` | `sagaz` | public | **keep** | What `@action` builds; used by extensions. |
| `SagaStatus`, `SagaStepStatus`, `ParallelFailureStrategy` | `sagaz` | public | **keep** | Used by `sagaz.Saga`, its listeners and its storage. |
| `SagaEventStore`, `SagaLogStore` | storage packages | public | **keep both** | Different contracts; `SagaLogEventStore` adapts the log to the event-store reader. |
| `StorageManager` | `sagaz.core.storage` | public | **keep** | A façade over the stores of a deployment, not the unified log. Its `saga` store follows the cutover (#700). |
| `SagaStepState` | `sagaz.core.storage` | public | **goes with the classic saga storage** (#700) | A row of the classic `sagas` table. |
| `UnifiedParticipantState` | `sagaz.choreography.state.unified` | internal (not in any `__all__`, not documented as an import) | **rename to `SagaLogParticipantState`, no alias, with #700** | Once the unified layout is the only one, "unified" no longer tells it apart from anything; what it is, is participant state kept in the saga log. Internal, so it needs no deprecation. |
| `InMemoryParticipantState`, `ParticipantState` | `sagaz.choreography.state` | public | **keep** | The extension point of participant state. |
| `compensated` (step and participant outcome) | statuses, `choreography.compensated` | public | **keep** | Means what it says for one step or one participant. Only the whole-transaction `compensated` went (#690, #695). |

## Not in scope

- No generic `UnifiedSaga`: `sagaz.Saga` is the canonical engine.
- Storage classes that the cutover removes (the classic saga storages, the ADR-033 event
  store tables, the classic participant states) are decided by #696 and its children, not
  here.
