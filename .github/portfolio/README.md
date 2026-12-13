# Issue portfolio model

A machine-readable model of the open issue backlog: ownership, typed relationships, classification and derived readiness. Agents and scripts read it instead of re-deriving the backlog from issue prose.

```
python .github/portfolio/build.py                 # fetch from GitHub (read-only), rebuild out/
python .github/portfolio/build.py --raw DIR       # rebuild from a saved snapshot (deterministic)
python .github/portfolio/build.py --save-raw DIR  # fetch and keep the snapshot
```

The build exits with status 1 when a validation check of severity `error` fails: a cycle, a missing endpoint, two ownership parents, or an unclassified open issue.

## Layers

| Layer | Where | Who writes it |
|---|---|---|
| Observed | GitHub (issues, native `blocked_by`, sub-issues, milestones, PR cross-references) | People and agents, through the normal workflow |
| Explicit declarations | Issue bodies and comments, parsed by `build.py` (`Part of #N`, `### Child issues`) or quoted in `curation.json → explicit_prose_edges` | Issue authors |
| Agent inferences | `curation.json → classification, inferred_edges, inferred_sequences, findings` | Agents. Each entry carries a rationale and a strength |
| Human decisions | `curation.json → human_decisions_pending`. Once answered, record them as decisions (provenance `human_approved`) | The maintainer |
| Derived | `out/*.json` | `build.py` only. Never edit by hand |

`schema.json` describes every output file. Edge direction is always `src blocks dst`, which means `dst` is `blocked_by` `src`.

## Rules the model enforces

- **Ownership vs execution.** A parent owns its children. It does not order them. Readiness, however, treats an epic's native blocker as applying to all of its children (`via: ancestor_#N`).
- **Readiness uses committed edges only.** That means native links, plus written blockers of high strength. Written blockers of medium strength appear as the caveat `PENDING_DECISION_PREDECESSOR`; inferred ones as `INFERRED_PREDECESSOR_OPEN`.
- **What gets synced.** Only `blocks` and `parent_of` edges are ever synced to GitHub, and only when they are written down and strong (`sync: eligible`) or a human approves them. Inferred edges are never synced.
- **Delivered work is never a blocker.** An issue labelled `delivered: develop` counts as satisfied, following the repository's convention. A merged PR that only cross-references an issue is recorded as evidence, never as completion.

## Agents over this model

Each agent reads `out/`, cites edge IDs and quotes, and writes only recommendations. Mutations go through the sync plan and need approval.

| Agent | Reads | Produces |
|---|---|---|
| Portfolio | `portfolio_matrix.json`, `execution_readiness.json` | Critical path per evidence level, bottlenecks, D4+ concentration, milestone load |
| Issue diagnostic | `dependency_graph.json` for one issue | Why it is blocked: each open blocker with its edge, quote, and whether it comes from an ancestor |
| Readiness | `execution_readiness.json`, `classification_manifest.json` | Whether an issue is actionable now, with its caveats. Refuses `needs_clarification` issues |
| Delivery | inventory `linked_prs`, `gh pr`/`gh run` | Maps PRs, CI runs and the `delivered: develop` label to issues. Proposes `validation_pending` or `completed` with the evidence |
| Consistency | `validation_report.json`, `curation.json` | New findings: checklist drift, missing native links, milestone gaps, stale references, scope drift against issue text |
| Monitoring | GitHub events (below) | Rebuilds, diffs against the previous build, reports what changed |

### Event-driven recomputation

| GitHub event | Effect |
|---|---|
| `issues` opened, edited, closed or reopened; `milestoned`; `labeled` | Rebuild. Diff readiness and validation. An issue whose new body names a parent or child it didn't before becomes a consistency finding |
| Sub-issue or dependency added or removed | Rebuild. If V06 (cycle) fails, report it and do not "fix" it |
| `pull_request` merged into `develop` | Delivery agent: does the PR deliver an issue (convention: comment, label, close)? Recompute the dependents that become ready |
| `issue_comment` containing "Blocked by", "Related, not blocking" or "Decision" | Consistency agent proposes a curation entry (explicit_prose_edges or human decisions) |
| Daily schedule | Full rebuild from a fresh snapshot; stale-issue and drift report |

A rebuild is cheap (two paginated API reads) and deterministic, so the monitor can diff `out/` between runs. Every change in derived state then traces back to a change in GitHub or in `curation.json`.

## Not here yet

- **The sync script** (`sync.py`, dry-run by default, `--apply` to mutate). It is written only after the decisions in `curation.json → human_decisions_pending` are answered. `out/sync_plan.json` is its input.
- **GitHub Projects fields.** The current token lacks `read:project`.
