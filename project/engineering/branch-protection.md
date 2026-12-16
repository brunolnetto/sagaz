# GitHub Branch Protection

`main` and `develop` are protected so that a pull request merges only when its checks
pass (#894). The rules are applied by `scripts/setup-branch-protection.sh`, the source of
truth for the list below; `tests/unit/test_ci_workflows.py` checks that every required
check is a job that exists.

## The rules

| Setting | `develop` | `main` |
|---|---|---|
| Required status checks | the list below | the list below |
| Branch up to date before merging | yes | no (see below) |
| Pull request reviews | not required | not required |
| Force pushes | blocked | blocked |
| Deletion | blocked | blocked |
| Enforced for administrators | no | no |

**Required checks**, each a job that runs on every pull request under a fixed name:

| Check | Workflow |
|---|---|
| `Unit Tests` | Tests: passes when every Python version of the unit test matrix passed |
| `Coverage Gate (codebase-stats)` | Tests |
| `Integration Tests` | Tests |
| `Lint & Format (Python 3.13)` | Quality Gates |
| `Security Checks` | Quality Gates |
| `CodeQL Analysis` | Quality Gates |
| `Code Complexity` | Quality Gates |
| `Validate Commit Messages` | GitFlow Compliance |
| `Validate Branch Name` | GitFlow Compliance |
| `Validate PR Title Format` | GitFlow Compliance |
| `Validate PR Description` | GitFlow Compliance |
| `Require Issue Reference` | GitFlow Compliance |

A job skipped by its `if:` counts as passed. That is how the promotion gate (#890) lets a
`develop` → `main` pull request skip the jobs `develop` already passed on the same tree,
and how the GitFlow checks skip on bot and promotion pull requests.

**Not required, on purpose:**

- **Matrix jobs** (`Unit Tests (Python 3.x)`): skipped as a whole, a matrix job may report
  its name unexpanded, which would leave the required name pending. `Unit Tests` stands
  for them.
- **Path-filtered workflows** (Lakehouse, Deployment templates): when a pull request does
  not touch their paths the workflow does not run, and its checks would stay pending.
- **Benchmarks**: informative only.

**Why `main` does not require "up to date":** a promotion's head is `develop`, and
`main`'s merge commits never come back to `develop`, so `develop` is never up to date
with `main`. The promotion gate compares trees instead.

**Why administrators are not bound:** the project has one maintainer, so a required review
or a binding rule would leave no way past a broken check. An administrator still has to
ask for it explicitly (`gh pr merge --admin`).

## Applying the rules

```bash
gh auth status                                  # an account with admin rights on the repository
scripts/setup-branch-protection.sh --dry-run    # print the payloads
scripts/setup-branch-protection.sh              # apply them to develop and main
```

The script prints each branch's number of required checks after applying them.

## Changing a required check

Renaming or removing a job listed above leaves the rule waiting for a check that never
reports, and every pull request blocks. Change the job, the list in
`scripts/setup-branch-protection.sh` and the table above in one pull request, and run the
script again after it merges.

## Verifying

```bash
gh api repos/brunolnetto/sagaz/branches/develop/protection \
  -q '.required_status_checks | {strict, contexts}'
```

A pull request whose required checks have not passed shows "Merging is blocked", and
`gh pr merge` refuses it without `--admin`.
