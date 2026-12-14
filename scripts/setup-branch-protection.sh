#!/usr/bin/env bash
# Apply the branch protection of docs/development/github-branch-protection.md (#894).
#
# Usage: scripts/setup-branch-protection.sh [--dry-run]
# Needs `gh` authenticated as a repository admin. --dry-run prints the payloads only.
#
# Required checks are jobs that run on every pull request into the branch, under a fixed
# name. A matrix job (its name has ${{ matrix }}) or a path-filtered workflow (Lakehouse,
# Deployment templates) would leave the check pending when skipped, so neither is listed:
# "Unit Tests" is one job that stands for the matrix. tests/unit/test_ci_workflows.py checks
# that every name below is a job that exists.

set -euo pipefail

REPO="${REPO:-brunolnetto/sagaz}"
DRY_RUN=false
[ "${1:-}" = "--dry-run" ] && DRY_RUN=true

REQUIRED_CHECKS=(
  "Unit Tests"
  "Coverage Gate (codebase-stats)"
  "Integration Tests"
  "Lint & Format (Python 3.13)"
  "Security Checks"
  "CodeQL Analysis"
  "Code Complexity"
  "Validate Commit Messages"
  "Validate Branch Name"
  "Validate PR Title Format"
  "Validate PR Description"
  "Require Issue Reference"
)

# strict: the branch must be up to date with its base before merging. On develop that
# closes the stale-base gap. On main it cannot hold: main's merge commits never come back
# to develop, so a promotion from develop is never "up to date" with main.
payload() {
  local strict=$1
  local contexts
  contexts=$(printf '%s\n' "${REQUIRED_CHECKS[@]}" | jq -R . | jq -s .)
  jq -n --argjson strict "$strict" --argjson contexts "$contexts" '{
    required_status_checks: {strict: $strict, contexts: $contexts},
    enforce_admins: false,
    required_pull_request_reviews: null,
    restrictions: null,
    required_linear_history: false,
    allow_force_pushes: false,
    allow_deletions: false,
    required_conversation_resolution: false
  }'
}

protect() {
  local branch=$1 strict=$2
  echo "Protecting $branch (up to date required: $strict)"
  if $DRY_RUN; then
    payload "$strict"
  else
    payload "$strict" | gh api -X PUT "repos/$REPO/branches/$branch/protection" --input - >/dev/null
    gh api "repos/$REPO/branches/$branch/protection" \
      -q '"  checks: \(.required_status_checks.contexts | length), strict: \(.required_status_checks.strict)"'
  fi
}

protect develop true
protect main false
