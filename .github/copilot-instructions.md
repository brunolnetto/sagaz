# Sagaz: instructions for AI assistants

Sagaz is a Python library for distributed transactions with the saga pattern:
orchestrated sagas, choreographed participants, a transactional outbox and a unified
saga log. This file stays short on purpose, so that it cannot drift from the code:
read the linked documents for detail.

## Where things are

| Path | What it holds |
|---|---|
| `sagaz/core/` | The orchestration engine: `saga/`, `execution/`, `strategies/`, `storage/` (backends), `outbox/`, `events.py`, `config/`, `tenant/`, `exceptions/` |
| `sagaz/core/storage/saga_log/` | The unified saga log (ADR-041): one transactional log for sagas, participants and the outbox |
| `sagaz/choreography/` | Choreographed participants: `ChoreographyEngine`, `ChoreographedSaga`, the tracker, participant state |
| `sagaz/observability/` | Metrics, tracing and monitoring |
| `sagaz/integrations/` | CDC, Fluss/Iceberg, schema registry, frameworks |
| `sagaz/analytics/`, `sagaz/projections/` | Reports and read models built on the log |
| `sagaz/cli/` | The `sagaz` command line |
| `sagaz/deployment/` | Kubernetes, Helm and local deployment resources |
| `tests/unit/`, `tests/integration/` | Unit tests; integration tests (PostgreSQL, brokers) |
| `docs/` | The documentation site (`mkdocs.yml`) |

Start with `docs/architecture/overview.md`, `docs/architecture/adr/adr-041-unified-saga-log.md`
and `docs/reference/execution-guarantees.md`.

## Commands

The `Makefile` wraps them: `make test`, `make lint`, `make format`, `make typecheck`,
`make coverage`, `make check` (all quality gates). See `make help`.

## Conventions

- **Branches:** `<type>/<topic>`, with type in `feature`, `fix`, `docs`, `refactor`, `test`,
  `chore`, `ci`. Pull requests target `develop`. See `docs/development/branch-naming.md`.
- **Commits:** conventional, `<type>(<scope>): <subject>`, lowercase subject without a full
  stop. The scope is required and comes from `commitlint.config.cjs`. See
  `docs/development/commit-validation.md`.
- **Pull requests:** the template asks for Changes, Motivation and Impact. A PR closes its
  issue with `Closes #<n>`.
- **Tests:** test-driven, unit and integration kept apart. Quality gates (typing budget,
  module size and complexity, the execution-guarantee matrix) run in CI; see
  `docs/development/contributing.md`.

Everything else, including the release process and branch protection, is in
`docs/development/contributing.md` and `docs/development/github-branch-protection.md`.
