# Branches and Commits

The sagaz project uses **conventional commits** with **branch naming conventions** and
automated validation to maintain code quality and enforce gitflow compliance. Pull
requests target `develop`.

## Branch Names

### Pattern

`<type>/<topic>`

Where:

- **type** — category of the change (see table below)
- **topic** — short hyphen-separated description

### Allowed Types

| Prefix | Purpose | Example |
|--------|---------|---------|
| `feature/` | New functionality | `feature/saga-replay` |
| `fix/` | Bug fixes | `fix/storage-pool-leak` |
| `docs/` | Documentation updates | `docs/refactor-dev-guides` |
| `refactor/` | Code restructuring without behaviour change | `refactor/outbox-worker` |
| `test/` | Tests only | `test/dag-parallel-ordering` |
| `chore/` | Maintenance (deps, tooling, CI) | `chore/update-commitlint` |
| `ci/` | CI/CD workflow changes | `ci/add-branch-validation` |

### Recommendations

- Use lowercase letters only
- Use hyphens (`-`) to separate words — no underscores, no spaces
- Keep names concise and descriptive
- Scope to a single concern per branch

## Commit Messages

### Conventional Commit Format

All commits must follow this format:

```
<type>(<scope>): <subject>

[optional body]

[optional footer]
```

#### Rules

- **Type**: One of `feat`, `fix`, `docs`, `refactor`, `test`, `perf`, `build`, `ci`, `chore`, `revert`
- **Scope**: One of the approved scopes (see `commitlint.config.cjs`)
- **Subject**: Lowercase, no period, imperative mood; keep it under 72 characters
  (commitlint rejects a header over 100)
- **Body and footer**: lines of at most 100 characters (from
  `@commitlint/config-conventional`); a blank line before the footer is only warned about
- **Empty messages**: NOT allowed and will be rejected

#### Approved Scopes

- `saga` - core saga engine
- `dag` - DAG / parallel execution  
- `outbox` - transactional outbox
- `storage` - storage backends
- `strategies` - failure strategies
- `monitoring` - metrics, logging, tracing
- `cli` - CLI commands
- `execution` - saga execution
- `triggers` - saga triggers
- `visualization` - visualization UI
- `integrations` - external integrations
- `sagaz` - general sagaz changes
- `docs` - documentation
- `ci` - CI/CD workflows
- `deps` - dependency updates
- `tests` - test suite
- `release` - release preparation and versioning
- `changelog` - changelog entries

#### Examples

✅ Good commits:
```
feat(storage): add sqlite backend support
fix(saga): handle concurrent step execution
docs(cli): update installation guide
chore(deps): update pytest to v9.0.0
ci(ci): add commit validation
```

❌ Bad commits:
```
Updated storage module  (no type/scope)
feat(storage): Added SQLite  (uppercase, period)
""  (empty message)
fixed bug  (no scope)
```

## Local Validation

### Install Git Hooks

When you clone or pull the repository, install git hooks:

```bash
npm install
npx husky install
```

Or use the npm script:

```bash
npm run hooks:install
```

### Commit Hook

When you run `git commit`, the `commit-msg` hook will:

1. ✅ Check for empty messages (reject if empty)
2. ✅ Validate type (feat, fix, docs, etc.)
3. ✅ Validate scope (saga, storage, cli, etc.)
4. ✅ Validate subject format (lowercase, no period)

**Example rejection:**

```
❌ COMMIT MESSAGE EMPTY

Your commit message is empty. Please provide a meaningful commit message.

Format: <type>(<scope>): <subject>

Examples:
  feat(storage): add sqlite backend support
  fix(saga): handle concurrent step execution
  docs(cli): update installation instructions
```

### Pre-Push Hook

Before pushing to remote, the `pre-push` hook will:

1. ✅ Validate branch name follows `<type>/<topic>` pattern
2. ✅ Check all commits have non-empty messages
3. ✅ Skip validation for develop/main (CI handles it)

**Example rejection:**

```
❌ INVALID BRANCH NAME: my-feature

Branch names must follow: <type>/<topic>
  - type: feature, fix, docs, refactor, test, chore, ci
  - topic: lowercase letters, numbers, and hyphens only

Examples:
  feature/saga-replay
  fix/storage-pool-leak
  docs/update-dev-guides
```

### Prepare Commit Message Hook

If your commit message is empty, the `prepare-commit-msg` hook adds a template comment to guide you:

```
# ============================================================================
# Commit Message Template
# ============================================================================
# <type>(<scope>): <subject>
#
# Allowed types: feat, fix, docs, refactor, test, perf, build, ci, chore, revert
# Scope examples: saga, dag, outbox, storage, cli, monitoring, etc.
#
# Examples:
#   feat(storage): add sqlite backend
#   fix(saga): handle concurrent execution
#   docs(cli): update installation guide
```

## CI Validation

The `GitFlow Compliance` workflow (`.github/workflows/gitflow-compliance.yml`) runs on
every pull request:

- **Validate Branch Name** rejects a head branch that does not match `<type>/<topic>`
  (`^(feature|fix|docs|refactor|test|chore|ci)/[a-z0-9][a-z0-9-]*$`).
- **Validate Commit Messages** runs commitlint (type, scope, subject format) on the
  pull request's commits and rejects empty commit messages.
- **Validate PR Title Format** checks the title against the conventional commit format.
- **Validate PR Description** requires the `## Changes`, `## Motivation` and `## Impact`
  sections, and **Require Issue Reference** an issue reference where the pull request's
  type needs one.

Bot pull requests (Dependabot, Renovate) skip these checks.

A failed validation blocks the merge until you fix it.

## GitHub Branch Protection Rules

`develop` and `main` are protected so that a pull request merges only when its required
checks pass. The rules are applied by
[`scripts/setup-branch-protection.sh`](https://github.com/brunolnetto/sagaz/blob/develop/scripts/setup-branch-protection.sh),
the source of truth, and explained in
[branch-protection.md](https://github.com/brunolnetto/sagaz/blob/develop/project/engineering/branch-protection.md):

- **Required status checks** on both branches:
  - tests: `Unit Tests`, `Coverage Gate (codebase-stats)`, `Integration Tests`;
  - quality: `Lint & Format (Python 3.13)`, `Security Checks`, `CodeQL Analysis`,
    `Code Complexity`;
  - conventions: `Validate Commit Messages`, `Validate Branch Name`,
    `Validate PR Title Format`, `Validate PR Description`, `Require Issue Reference`.
- **Branch up to date before merging:** required on `develop`, not on `main` (a
  promotion from `develop` is never up to date with `main`).
- **Pull request reviews:** not required. **Force pushes and deletion:** blocked.
- **Administrators:** not bound by the rules (`gh pr merge --admin`).

## Troubleshooting

### "Husky hooks not working"

If hooks aren't running on commit:

```bash
# Reinstall husky
npm run hooks:install

# Or manually:
npx husky install

# Verify hooks are installed
ls -la .husky/
```

### "My commit was rejected"

Check the error message. Common issues:

1. **Empty message** - Add a message with type and scope
2. **Invalid type** - Use one from: feat, fix, docs, refactor, test, perf, build, ci, chore, revert
3. **Invalid scope** - Check the approved scopes list above
4. **Invalid subject** - Keep lowercase, no trailing period, header at most 100 chars

### "Pre-push hook rejects my branch"

Example error:
```
❌ INVALID BRANCH NAME: my-feature
```

**Solution:** Delete and recreate with correct name:
```bash
git checkout -b feature/my-feature
git push origin feature/my-feature
```

### "Renovate bot commits blocked"

Renovate is configured to use `chore(deps): update ...` format. If PRs still have empty messages:

1. **Check renovate.json** is configured with `commitMessagePrefix`, `commitMessageAction`, `commitMessageTopic`
2. **Verify renovate settings** on GitHub (Settings → Integrations → Renovate)
3. **Manually add commit messages** if renovate generates empty ones

## Disabling Hooks (Not Recommended)

If you need to bypass hooks temporarily:

```bash
# Skip pre-commit hook
git commit --no-verify

# Skip pre-push hook
git push --no-verify
```

**Warning:** This bypasses validation. Only use if absolutely necessary and get review before merging.

## References

- [Conventional Commits](https://www.conventionalcommits.org/)
- [commitlint Documentation](https://commitlint.js.org/)
- [Husky](https://husky.dev/)
- [GitHub Branch Protection](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches)
