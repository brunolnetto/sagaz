# Issue portfolio audit — brunolnetto/sagaz

Snapshot: 2026-12-02 (UTC). Schema 1.0.0. Stages A–D are done: discovery, modeling, validation and the dry-run plan. **Nothing has been written to GitHub.**

Numbers below are as of this snapshot. The JSON files next to this report are authoritative, and `python .github/portfolio/build.py` regenerates them. A rebuild from the same snapshot is byte-identical.

## 1. What was inspected (Stage A)

| Source | Scope |
|---|---|
| Issues | All 318 (92 open). Bodies of every open issue; comments on the 11 that discuss scope or dependencies; 31 closed issues that open issues reference |
| Native relations | GraphQL `parent`, `subIssues`, `blockedBy` for every issue; cross-referencing PRs |
| Labels, milestones | 38 labels, 28 milestones. Projects could not be read: the token lacks `read:project` |
| PRs, branches | 444 PRs. The only open PRs are 5 dependency bumps. No open PR or branch targets an open issue |
| Docs | `docs/ROADMAP.md`, `docs/planning/release-plan.md`, `docs/planning/release-dag.md`, issue templates |

**Repository:** sagaz is a Python library for the Saga pattern, covering orchestration (DAG) and choreography, a unified saga log (ADR-041), outbox/inbox, analytics (DuckDB/Flink/Iceberg), observability and a CLI. Work runs on gitflow (`develop` → `main`), one milestone per release: v2.6.1 is in development, v2.7.0 is next, and v3.0.0 holds the removals.

**Portfolio shape.** 91 open issues are in scope; #77, the Renovate dashboard, is excluded. They break down as:
- 15 epics.
- 1 tracking registry (#630).
- 75 atomic issues. 62 of them were created by a decomposition pass (#697–#758). Each child names its parent, and each parent has a "Child issues" checklist.
- Every open issue except the children already has an "Implementation difficulty — agent triage" section on a T-shirt scale (S/M/L/XL). It is kept as observed data next to the new D/I scale.

## 2. What was discovered

### Findings (detail in `curation.json → findings`)

| ID | Sev. | Finding |
|---|---|---|
| F-01 | high | **No native hierarchy.** All 69 ownership links (13 epics × children, plus #693's 7 workstreams, nested #693 → #696 → #697–#701) exist only in prose. The child checklists are maintained by hand |
| F-02 | high | **The 62 children have no milestone.** v2.6.1 shows 12 open issues but holds 44 (37 atomic); v2.7.0 shows 8 and holds 33. #693 and its workstreams have no milestone at all |
| F-03 | high | **Order inside epics is undocumented.** Each child says "record hard dependencies in the parent issue", and no parent does. The exceptions are #660's prose order and #700's scope |
| F-04 | med | Every child has the same four template acceptance bullets. Scope lines are specific; acceptance contracts are not |
| F-05 | med | **Policy conflict:** #630 says the old CLI spellings are *not* removed in 3.0; #691 removes them |
| F-06 | med | **Two coordination surfaces for 3.0:** #630 (registry, in v3.0.0) and #693 (epic, no milestone), and #693 never mentions #630. Two #630 rows have no open removal owner: `completion_events=` (from #626/#758) and the classic `sagaz.core.saga.Saga` (#544 is closed) |
| F-07 | med | #672 is blocked by #626 because "the public keys live in the choreography map". The map is #627, and its registry is #751. The block holds transitively, but #725 may also need #751 |
| F-08 | low | #665 points at #662, which is closed not_planned. #662 documents its split into #673/#674/#675, so this is only a stale pointer |
| F-09 | low | #614 is titled as a CI flake, but its root cause (PyIceberg rejects equality deletes) also breaks users' `sagaz analytics metrics` |
| F-10 | low | #728 partly overlaps #661, which already made the corpus executable |
| F-11 | low | #693 has no labels, and no label marks epics anywhere |
| F-12 | low | `docs/ROADMAP.md` omits #686/#687/#688 (added to v2.6.1 on 11-29). `docs/planning/release-dag.md` is an April PR graph |
| F-13 | low | The `task.md` issue template applies a label, `task`, that doesn't exist |
| F-14 | info | Issue bodies claim native `blocked_by` "is not available". It is, and 8 open issues use it |
| F-15 | info | v2.6.1 is a patch release carrying 37 atomic issues, including #628, an XL epic on v2.7.0's critical path |

Checks that passed: no duplicate or self-referencing edges, no missing endpoints, a single ownership parent per child, an acyclic ownership forest, and an **acyclic execution graph** both with and without inferred edges. No blocker sits in a later milestone than the work it blocks. No checklist disagrees with a child's state. No open issue is blocked by closed work. The 8 native `blocked_by` links on open issues are each explained by a comment or body text.

## 3. Ownership hierarchy (Stage B)

```
v2.6.1  #628 time axes ─┬─ #746 #747 #748 #749 #750     v2.7.0  #626 protocol ── #755–#758
        #632 tracker    ── #738–#741                            #627 map      ── #751–#754
        #637 signals    ── #733–#737                            #629 join     ── #742–#745
        #660 validation ── #728–#732                            #672 signing  ── #724–#727
        #673 pivot outc.── #719–#723                            #675 resume   ── #715–#718
        #686 inbox      ── #706–#709                            #677 nested   ── #710–#714
        #687 outbox     ── #702–#705
        standalone: #614 #641 #643 #674 #688                    standalone: #665 #676
(none)  #693 3.0 naming ─┬─ #689 #690 #691 #692 #694 #695          v3.0.0  #630 registry
                         └─ #696 ADR-041 cutover ── #697–#701
```

| Root | Title | Kind | Milestone | Leaves | Max D/I | Readiness | Blocked by |
|---|---|---|---|---:|---|---|---|
| #614 | lakehouse release gate is flaky | atomic | v2.6.1 | — | D3/I3 | needs_clarification | — |
| #626 | choreography protocol declared once | epic | v2.7.0 | 4 | D3/I4 | ready | — |
| #627 | map of a choreography | epic | v2.7.0 | 4 | D4/I4 | blocked | #626 |
| #628 | two time axes | epic | v2.6.1 | 5 | D3/I4 | ready | — |
| #629 | join | epic | v2.7.0 | 4 | D3/I3 | blocked | #628 |
| #630 | 3.0 deprecation registry | tracking | v3.0.0 | — | n/a | needs_clarification | #626 |
| #632 | tracker scales | epic | v2.6.1 | 4 | D4/I3 | blocked | #628 |
| #637 | missing alert signals | epic | v2.6.1 | 5 | D3/I2 | ready | — |
| #641 | execution-guarantee matrix | atomic | v2.6.1 | — | D4/I4 | ready | — |
| #643 | read-side auth for visualization | atomic | v2.6.1 | — | D3/I3 | ready | — |
| #660 | invalid definitions and settings | epic | v2.6.1 | 5 | D2/I2 | ready | — |
| #665 | choreography forward recovery | atomic | v2.7.0 | — | D4/I3 | needs_clarification | — |
| #672 | signed choreography events | epic | v2.7.0 | 4 | D3/I5 | blocked | #626 |
| #673 | two pivot outcomes | epic | v2.6.1 | 5 | D3/I4 | ready | — |
| #674 | list sagas stopped after a pivot | atomic | v2.6.1 | — | D3/I2 | blocked | #673 |
| #675 | resume_forward | epic | v2.7.0 | 4 | D3/I3 | blocked | #673 |
| #676 | in-flight handler vs compensation | atomic | v2.7.0 | — | D4/I3 | ready | — |
| #677 | saga as a node | epic | v2.7.0 | 5 | D4/I4 | blocked | #665 |
| #686 | ConsumerInbox suppresses events | epic | v2.6.1 | 4 | D3/I4 | ready | — |
| #687 | atomic orchestrated outbox | epic | v2.6.1 | 4 | D3/I4 | ready | — |
| #688 | ignored saga-log write failures | atomic | v2.6.1 | — | D4/I4 | ready | — |
| #693 | 3.0 naming and compatibility | epic | — | 11 | D4/I5 | ready | — |

The 7 orphans (#614, #641, #643, #665, #674, #676, #688) are legitimate standalone issues. No umbrella is proposed for them, since that would be an invented level. #674, #675 and #673 share an origin (the #662 split) but have different owners.

## 4. Classification (Stage B)

D/I is assigned to **atomic issues only**. Epics carry an aggregate of their leaves. The I5 level is read as "ecosystem commitment" (wire formats, users' persisted data); see HD-09.

| Difficulty | I1 | I2 | I3 | I4 | I5 | Σ |
|---|---:|---:|---:|---:|---:|---:|
| D1 | 0 | 1 | 1 | 0 | 0 | 2 |
| D2 | 0 | 10 | 7 | 2 | 0 | 19 |
| D3 | 0 | 8 | 20 | 14 | 1 | 43 |
| D4 | 0 | 0 | 4 | 6 | 1 | 11 |
| D5 | 0 | 0 | 0 | 0 | 0 | 0 |
| Σ | 0 | 19 | 32 | 22 | 2 | **75** |

- **No D5:** the program-level work is already decomposed into epics.
- **I5 (2):** #700 (retiring classic persistence breaks users' existing databases) and #724 (the signed-envelope wire format other services must read).
- **D4 concentration:** #677 holds three D4s (#710, #711, #713). The others are #698/#700 under #693→#696, plus #641, #665, #676, #688, #741 and #751.
- **Confidence:** of the 75 classifications, 60 are medium, 9 high and 6 low. The 6 low ones (#711, #712, #713, #725, #741, #751) have one-line scopes over open design questions.
- **Recommended decompositions:** #614 (CI gate vs user-facing reader). #641 mixes docs, tests and an evidence validator, but its own text already plans separate PRs, so no split is proposed.

## 5. Relationship graph (Stages B–C)

182 edges (`dependency_graph.json`):

| Kind | Count | Provenance |
|---|---:|---|
| `parent_of` | 69 | explicit (prose on both sides; #693's from its body) |
| `blocks`, native | 8 open (+3 historical, both ends closed) | observed_native. All 8 also have a written rationale |
| `blocks`, written | 5 | 2 high (#697→#700, #698→#700, from #700's scope); 3 medium awaiting a decision |
| `blocks`, inferred | 53 | 50 intra-epic define→implement→validate + #748→#738, #688→#703, #751→#725. **Not used for readiness** |
| non-blocking | 44 | composes_with / integrates_with / evidence / references / related / optional / candidate |

Readiness, critical paths at three evidence levels (weights D1=1, D2=2, D3=3, D4=5, D5=8; relative effort, not time):

| Level | Leaf-level edges* | Critical path | Weight |
|---|---:|---|---:|
| committed (native + written-high) | 108 | #665 → #710 | 10 |
| + written-medium (pending HD-07) | 113 | #641 → #697 → #700 | 13 |
| + inferred | 165 | #665 → #710 → #711 → #713 → #714 | 23 |

\* An epic-level edge A→B is expanded to every leaf of A → every leaf of B, so an epic's block applies to its children.

**The real critical path is the "saga as a node" chain.** #665's semantics are unsettled (needs_clarification), so #677's five children, which hold three D4s, wait on a decision, not on engineering.

**The real bottleneck is #626's protocol children (#755–#758).** They gate the 8 children of #627 and #672 natively, and #742 (written medium). Second is #628 (#746–#750), which gates #629 and #632. Both rankings appear in `portfolio_matrix.json → analysis`.

Startable now: 46 atomic issues on committed edges. Once inferred ordering is respected, 17 are genuine entry points: #641 #643 #676 #688 #689 #690 #691 #692 #694 #695 #702 #706 #719 #728 #733 #746 #755.

### Cross-epic matrix (blocking and selected non-blocking; all 70 rows in `cross_relationship_manifest.json`)

| Source | Target | Relationship | Evidence | Blocking? | Confidence |
|---|---|---|---|---|---|
| #626 | #627 | blocks | native + #626 comment "this issue → #627" | yes | high |
| #626 | #672 | blocks | native + #672 comment "public keys live in the map" | yes | high (target questioned, F-07) |
| #626 | #630 | blocks | native + #626 comment: deprecation ships in 2.7.0 | yes | medium |
| #628 | #629 | blocks | native + #629 "Depends on" | yes | high |
| #628 | #632 | blocks | native + #632 "this issue after #628" | yes | high |
| #665 | #677 | blocks | native + #677 comment (scenario E) | yes | high |
| #673 | #674, #675 | blocks | native + comments (unified layout stores `failed`) | yes | high |
| #626 | #742 | blocks | #742 scope "depend on #626" | pending HD-07 | medium |
| #641 | #697 | blocks | #693: plan "must account for the completed matrix (#641)" | pending HD-07 | medium |
| #688 | #703 | blocks | inferred: outbox LogWrite needs the required-write policy | inferred (HD-10) | medium |
| #751 | #725 | blocks | inferred: key registry lives in the map registry | inferred (HD-04) | low |
| #675 | #665 | composes_with | "Related, not blocking: to be designed together" | no | high |
| #687 | #688 | composes_with | same required-write policy | no | high |
| #690 | #695 | composes_with | "do not implement the same metric change twice" | no | high |
| #722 | #695 | composes_with | inferred: same flow-summary queries, 2.6.1 add vs 3.0 remove | no | medium |
| #641 | #628 #632 #637 #673 #686 #687 #688 | consumes_evidence_from | #641 acceptance criteria | no | high/medium |
| #705, #709 | #641 | provides_evidence_for | child scopes | no | high |
| #614 | #673 | optional_input | "fixing the flake first saves reruns" | no | medium |
| #674 | #643 | candidate_for | "if the listing is later shown in the web UI" | no | medium |

## 6. Decisions that need you (Stage D)

| ID | Decision | My recommendation |
|---|---|---|
| HD-01 | Encode the 50 inferred intra-epic orderings natively? | Manifest only. Better still, you confirm each epic's order and it is then written as high-strength edges |
| HD-02 | Create 69 native sub-issue links (nest #696 under #693)? | Yes. Both sides already declare them |
| HD-03 | Children inherit their epic's milestone; #693 family → v3.0.0? | Yes for children. #693 is your call (its text spreads prep across 2.x) |
| HD-04 | Where does the participant key registry live (#626, #627/#751, or #725)? | Your call |
| HD-05 | Old CLI spellings in 3.0: keep (#630) or remove (#691)? | Your call |
| HD-06 | Make #630 a sub-issue of #693; open removal owners for `completion_events=` and the classic Saga? | Your call |
| HD-07 | Native `blocked_by`: #742←#626, #744←#628, #697←#641 | #742 and #744 yes; #697 your call |
| HD-08 | D/I as GitHub labels? | No. Keep D/I in the manifests and add only an `epic` label |
| HD-09 | I5 = ecosystem commitments only? | Yes |
| HD-10 | #703 blocked by #688? | Probably yes |

## 7. Dry-run sync plan (`sync_plan.json`)

| Operation | Count | Status |
|---|---:|---|
| Add sub-issue (parent ← child) | 69 | needs HD-02 |
| Add `blocked_by`, group A (written, high) | 2: #700←#697, #700←#698 | eligible under the existing convention, with a rationale comment |
| Add `blocked_by`, group B (written, medium) | 3 | needs HD-07 |
| Set milestone on unassigned issues | 57 inherit from an epic | needs HD-03 |
| Create label `epic`, apply to 15 | 1 | needs HD-08 |
| Excluded (inferred `blocks`) | 53 | never synced without a decision |
| Conflicts with existing native relationships | 0 | none |

Never done: removing a relationship, replacing a parent, editing an issue body, closing an issue or a milestone.

## 8. What remains uncertain

- The D/I values of the 62 children rest on scopes of one or two lines. Treat medium/low-confidence entries as provisional until an agent inventories the code for the issue.
- Readiness "ready" on 46 issues means no committed predecessor is open. It does not mean the acceptance contract is adequate (F-04) or that inferred ordering is respected.
- GitHub Projects were not inspected (`read:project` missing). If a project board holds status or priority fields, it is a second source this audit did not reconcile.
- Priority was not assigned. The repository records none beyond milestones, and the mission forbids deriving it from D/I.
