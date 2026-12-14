#!/usr/bin/env bash
# Promotion gate (#890): decides whether this run may skip its heavy jobs because develop
# already passed the same tree.
#
# Prints skip=true to $GITHUB_OUTPUT only when all of these hold:
# - the event is a pull request from develop to main in this repository, whose merge ref
#   (HEAD) has the same tree as the pull request's head commit; or a push to main whose
#   merge commit (HEAD) has the same tree as its second parent, the develop commit merged;
# - that develop commit has a successful push run of this same workflow on develop.
# Anything else, an API error or a missing commit included, prints skip=false: the gate fails
# closed and every job runs. The repository must be checked out with fetch-depth 2.
#
# Reads GITHUB_EVENT_NAME, GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_REF, GITHUB_BASE_REF,
# GITHUB_HEAD_REF and, on pull requests, PR_HEAD_SHA and PR_HEAD_REPO; gh needs GH_TOKEN with
# actions: read.

set -uo pipefail

reason=""

develop_commit() {
  case "${GITHUB_EVENT_NAME:-}" in
    pull_request)
      if [[ "${GITHUB_BASE_REF:-}" != main || "${GITHUB_HEAD_REF:-}" != develop ]]; then
        reason="not a develop to main pull request"
        return 1
      fi
      if [[ "${PR_HEAD_REPO:-}" != "${GITHUB_REPOSITORY:-}" ]]; then
        reason="the head branch is not in this repository"
        return 1
      fi
      candidate="${PR_HEAD_SHA:-}"
      ;;
    push)
      if [[ "${GITHUB_REF:-}" != refs/heads/main ]]; then
        reason="not a push to main"
        return 1
      fi
      if ! candidate=$(git rev-parse --verify --quiet 'HEAD^2^{commit}'); then
        reason="the pushed commit is not a merge"
        return 1
      fi
      ;;
    *)
      reason="event ${GITHUB_EVENT_NAME:-unknown}"
      return 1
      ;;
  esac
  if [[ ! "$candidate" =~ ^[0-9a-f]{40}$ ]]; then
    reason="no develop commit to compare with"
    return 1
  fi
}

decide() {
  develop_commit || return 1

  local merged tested
  if ! merged=$(git rev-parse --verify --quiet 'HEAD^{tree}') \
    || ! tested=$(git rev-parse --verify --quiet "${candidate}^{tree}"); then
    reason="cannot read the trees of HEAD and $candidate"
    return 1
  fi
  if [[ "$merged" != "$tested" ]]; then
    reason="the tree of HEAD ($merged) differs from that of $candidate ($tested)"
    return 1
  fi

  local repo="${GITHUB_REPOSITORY:-}" workflow_id run
  if ! workflow_id=$(gh api "repos/$repo/actions/runs/${GITHUB_RUN_ID:-}" --jq '.workflow_id') \
    || [[ ! "$workflow_id" =~ ^[0-9]+$ ]]; then
    reason="cannot read this run's workflow"
    return 1
  fi
  if ! run=$(gh api "repos/$repo/actions/runs?head_sha=$candidate&event=push&status=success&branch=develop&per_page=100" \
    --jq "[.workflow_runs[] | select(.workflow_id == $workflow_id and .head_sha == \"$candidate\"
            and .head_branch == \"develop\" and .event == \"push\" and .conclusion == \"success\")]
          | first | .html_url // empty"); then
    reason="cannot list the runs of $candidate"
    return 1
  fi
  if [[ -z "$run" ]]; then
    reason="no successful push run of this workflow on develop for $candidate"
    return 1
  fi
  reason="tree $merged already passed on develop: $run"
}

if decide; then skip=true; else skip=false; fi
echo "Promotion gate: skip=$skip ($reason)"
echo "skip=$skip" >> "${GITHUB_OUTPUT:-/dev/null}"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  echo "**Promotion gate:** skip=$skip ($reason)" >> "$GITHUB_STEP_SUMMARY"
fi
