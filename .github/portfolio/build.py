#!/usr/bin/env python3
"""Build the issue-portfolio audit package from GitHub (read-only) + curation.json.

Usage:
    python .github/portfolio/build.py                 # fetch a fresh snapshot with `gh`, build out/
    python .github/portfolio/build.py --raw DIR       # reuse a snapshot saved by an earlier run
    python .github/portfolio/build.py --save-raw DIR  # fetch and keep the raw snapshot

Never writes to GitHub. Output is deterministic for a given snapshot and curation file.
Exit status 1 when a validation check of severity "error" fails.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

SCHEMA_VERSION = "1.0.0"
HERE = Path(__file__).resolve().parent
OUT = HERE / "out"
DELIVERED_LABEL = "delivered: develop"
D_WEIGHT = {"D1": 1, "D2": 2, "D3": 3, "D4": 5, "D5": 8}
BLOCKING = {"blocks"}
CATEGORY = {
    "blocks": "genuine_prerequisite",
    "reuses": "shared_capability",
    "composes_with": "shared_capability",
    "integrates_with": "shared_capability",
    "extends": "shared_capability",
    "validates_with": "benchmark_or_evidence",
    "benchmarks": "benchmark_or_evidence",
    "provides_evidence_for": "benchmark_or_evidence",
    "consumes_evidence_from": "benchmark_or_evidence",
    "optional_input": "optional_validation_input",
    "candidate_for": "future_integration",
    "references": "architectural_reference",
    "related_to": "architectural_reference",
}

GQL = """query($o:String!,$r:String!,$c:String){repository(owner:$o,name:$r){issues(first:50,after:$c,states:[OPEN,CLOSED]){
pageInfo{hasNextPage endCursor}
nodes{number databaseId parent{number} subIssues(first:100){nodes{number}}
blockedBy(first:50){nodes{number state}}
timelineItems(first:100,itemTypes:[CROSS_REFERENCED_EVENT]){nodes{... on CrossReferencedEvent{source{__typename
 ... on PullRequest{number state baseRefName mergedAt headRefName}}}}}}}}}"""


# ---------------------------------------------------------------- snapshot
def gh_json(args: list[str]) -> object:
    return json.loads(subprocess.check_output(["gh", *args], text=True))


def fetch_snapshot(repo: str) -> dict:
    owner, name = repo.split("/")
    raw = subprocess.check_output(
        ["gh", "api", "--paginate", f"repos/{repo}/issues?state=all&per_page=100"], text=True
    )
    dec, i, items = json.JSONDecoder(), 0, []
    while i < len(raw):
        while i < len(raw) and raw[i].isspace():
            i += 1
        if i >= len(raw):
            break
        obj, i = dec.raw_decode(raw, i)
        items += obj
    issues = [x for x in items if "pull_request" not in x]
    rel, cursor = [], None
    while True:
        args = ["api", "graphql", "-f", f"query={GQL}", "-f", f"o={owner}", "-f", f"r={name}"]
        if cursor:
            args += ["-f", f"c={cursor}"]
        page = gh_json(args)["data"]["repository"]["issues"]
        rel += page["nodes"]
        if not page["pageInfo"]["hasNextPage"]:
            break
        cursor = page["pageInfo"]["endCursor"]
    labels = gh_json(["label", "list", "-R", repo, "-L", "300", "--json", "name,description"])
    milestones = gh_json(["api", f"repos/{repo}/milestones?state=all&per_page=100"])
    return {
        "repo": repo,
        "fetched_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "issues": issues,
        "rel": rel,
        "labels": labels,
        "milestones": milestones,
    }


# ---------------------------------------------------------------- parsing
def sections(body: str) -> list[tuple[str, str]]:
    parts = re.split(r"(?m)^(#+ .*)$", (body or "").replace("\r", ""))
    return [(parts[i].strip(), parts[i + 1]) for i in range(1, len(parts), 2)]


def declared_parent(body: str) -> int | None:
    for head, text in sections(body):
        if re.search(r"parent epic", head, re.I):
            m = re.search(r"Part of #(\d+)", text)
            if m:
                return int(m.group(1))
    return None


def declared_children(body: str) -> list[dict]:
    out = []
    for head, text in sections(body):
        if re.search(r"child issues", head, re.I):
            for m in re.finditer(r"^- \[( |x|X)\] \[?#(\d+)", text, re.M):
                out.append({"number": int(m.group(2)), "checked": m.group(1).lower() == "x"})
    return out


def existing_triage(body: str) -> dict | None:
    for head, text in sections(body):
        if re.search(r"implementation difficulty", head, re.I):
            t = {}
            for key in (
                "Level",
                "Target",
                "Confidence",
                "Aggregate risk",
                "Aggregate implementation risk",
                "Work type",
            ):
                m = re.search(rf"\*\*{key}:\*\*\s*(.+)", text)
                if m:
                    t[key.lower().replace(" ", "_")] = m.group(1).strip()
            return t or None
    return None


def release_note(body: str) -> str | None:
    for head, text in sections(body):
        if head.lower().startswith("## release"):
            return " ".join(text.split())[:400]
    return None


def mentions(body: str) -> list[int]:
    return sorted({int(m) for m in re.findall(r"#(\d{2,4})\b", body or "")})


def version_key(title: str | None) -> tuple:
    m = re.match(r"v(\d+)\.(\d+)\.(\d+)", title or "")
    return tuple(int(x) for x in m.groups()) if m else (999, 0, 0)


# ---------------------------------------------------------------- graph helpers
def find_cycles(nodes: set[int], edges: list[tuple[int, int]]) -> list[list[int]]:
    adj = defaultdict(list)
    for a, b in edges:
        adj[a].append(b)
    color, stack, cycles = {}, [], []

    def dfs(u: int) -> None:
        color[u] = 1
        stack.append(u)
        for v in adj[u]:
            if color.get(v) == 1:
                cycles.append(stack[stack.index(v) :] + [v])
            elif not color.get(v):
                dfs(v)
        stack.pop()
        color[u] = 2

    for n in sorted(nodes):
        if not color.get(n):
            dfs(n)
    return cycles


def longest_path(
    nodes: set[int], edges: set[tuple[int, int]], weight: dict[int, int]
) -> tuple[int, list[int]]:
    adj, indeg = defaultdict(list), {n: 0 for n in nodes}
    for a, b in edges:
        adj[a].append(b)
        indeg[b] += 1
    order, queue = [], sorted(n for n in nodes if indeg[n] == 0)
    while queue:
        u = queue.pop(0)
        order.append(u)
        for v in sorted(adj[u]):
            indeg[v] -= 1
            if indeg[v] == 0:
                queue.append(v)
    best = {n: (weight.get(n, 0), [n]) for n in nodes}
    for u in order:
        for v in adj[u]:
            cand = best[u][0] + weight.get(v, 0)
            if cand > best[v][0]:
                best[v] = (cand, best[u][1] + [v])
    return max(best.values(), key=lambda t: (t[0], -t[1][0])) if best else (0, [])


# ---------------------------------------------------------------- build
def build(snap: dict, cur: dict) -> dict[str, object]:
    ts = snap["fetched_at"]
    repo = snap["repo"]
    issues = {x["number"]: x for x in snap["issues"]}
    rel = {x["number"]: x for x in snap["rel"]}
    excluded = {int(k) for k in cur["excluded"]}
    open_ids = {n for n, x in issues.items() if x["state"] == "open" and n not in excluded}

    def labels(n: int) -> list[str]:
        return sorted(lab["name"] for lab in issues[n]["labels"])

    def ms(n: int) -> str | None:
        return (issues[n].get("milestone") or {}).get("title")

    # ---------- inventory (observed)
    referenced = set()
    for n in open_ids:
        referenced |= set(mentions(issues[n]["body"]))
    inv_ids = sorted(open_ids | excluded | {m for m in referenced if m in issues})
    inventory = []
    for n in inv_ids:
        x, r = issues[n], rel.get(n, {})
        prs = sorted(
            {
                (e["source"]["number"], e["source"]["state"], e["source"].get("baseRefName"))
                for e in (r.get("timelineItems") or {}).get("nodes", [])
                if (e.get("source") or {}).get("__typename") == "PullRequest"
            }
        )
        inventory.append(
            {
                "id": f"{repo}#{n}",
                "number": n,
                "database_id": r.get("databaseId"),
                "title": x["title"],
                "state": x["state"],
                "state_reason": x.get("state_reason"),
                "labels": labels(n),
                "milestone": ms(n),
                "created_at": x["created_at"],
                "updated_at": x["updated_at"],
                "closed_at": x.get("closed_at"),
                "comments": x["comments"],
                "url": x["html_url"],
                "in_scope": n in open_ids,
                "scope_note": cur["excluded"].get(str(n))
                or (None if n in open_ids else "closed; referenced by an open issue"),
                "native": {
                    "parent": (r.get("parent") or {}).get("number"),
                    "sub_issues": [
                        s["number"] for s in (r.get("subIssues") or {}).get("nodes", [])
                    ],
                    "blocked_by": [
                        b["number"] for b in (r.get("blockedBy") or {}).get("nodes", [])
                    ],
                },
                "declared": {
                    "parent": declared_parent(x["body"]),
                    "children": declared_children(x["body"]),
                    "existing_triage": existing_triage(x["body"]),
                    "release_note": release_note(x["body"]),
                    "mentions": mentions(x["body"]),
                },
                "linked_prs": [{"number": p, "state": s, "base": b} for p, s, b in prs],
                "provenance": "observed",
            }
        )
    inv_by = {e["number"]: e for e in inventory}

    # ---------- hierarchy
    parent_of: dict[int, set[int]] = defaultdict(set)  # child -> candidate parents
    decl_src: dict[tuple[int, int], set[str]] = defaultdict(set)
    for n in open_ids:
        e = inv_by[n]
        if e["declared"]["parent"]:
            parent_of[n].add(e["declared"]["parent"])
            decl_src[(e["declared"]["parent"], n)].add("child_body")
        for c in e["declared"]["children"]:
            parent_of[c["number"]].add(n)
            decl_src[(n, c["number"])].add("parent_checklist")
        if e["native"]["parent"]:
            parent_of[n].add(e["native"]["parent"])
            decl_src[(e["native"]["parent"], n)].add("native")
    for p, spec in cur["hierarchy_declarations_not_parseable"].items():
        for c in spec["children"]:
            parent_of[c].add(int(p))
            decl_src[(int(p), c)].add("curated_from_prose")
    parent: dict[int, int] = {}
    hierarchy_conflicts = []
    for c, ps in parent_of.items():
        if len(ps) > 1:
            hierarchy_conflicts.append({"child": c, "parents": sorted(ps)})
        parent[c] = min(ps)
    children: dict[int, list[int]] = defaultdict(list)
    for c, p in parent.items():
        children[p].append(c)
    for p in children:
        children[p].sort()

    tracking = {int(k) for k in cur["node_kinds"]["tracking"]}

    def kind(n: int) -> str:
        if n in excluded:
            return "excluded"
        if n in tracking:
            return "tracking"
        return "epic" if children.get(n) else "atomic"

    def ancestors(n: int) -> list[int]:
        out, seen = [], set()
        while n in parent and parent[n] not in seen:
            n = parent[n]
            seen.add(n)
            out.append(n)
        return out

    def leaves(n: int) -> list[int]:
        if not children.get(n):
            return [n]
        return [leaf for c in children[n] for leaf in leaves(c)]

    assigned = {
        int(k): v for k, v in cur.get("milestone_assignments", {}).items() if not k.startswith("_")
    }

    def effective_milestone(n: int) -> tuple[str | None, str]:
        if ms(n):
            return ms(n), "own"
        if n in assigned:
            return assigned[n], "decided_HD-03"
        for a in ancestors(n):
            if a in issues and ms(a):
                return ms(a), f"inherited_from_#{a}"
        return None, "none"

    hnodes = []
    for n in sorted(open_ids):
        k = kind(n)
        decl_children = {c["number"]: c["checked"] for c in inv_by[n]["declared"]["children"]}
        checklist_drift = [
            {
                "child": c,
                "checked": chk,
                "child_state": issues[c]["state"] if c in issues else "missing",
            }
            for c, chk in decl_children.items()
            if c not in issues or chk != (issues[c]["state"] == "closed")
        ]
        emil = effective_milestone(n)
        hnodes.append(
            {
                "number": n,
                "title": issues[n]["title"],
                "kind": k,
                "parent": parent.get(n),
                "parent_evidence": sorted(decl_src.get((parent.get(n), n), []))
                if n in parent
                else [],
                "native_parent": inv_by[n]["native"]["parent"],
                "children": children.get(n, []),
                "depth": len(ancestors(n)),
                "milestone": ms(n),
                "effective_milestone": emil[0],
                "milestone_source": emil[1],
                "checklist_drift": checklist_drift,
                "children_outside_parent_milestone": [
                    c for c in children.get(n, []) if ms(n) and ms(c) and ms(c) != ms(n)
                ],
            }
        )
    roots = sorted(n for n in open_ids if n not in parent)

    # ---------- edges
    edges = []

    def add_edge(
        src, dst, typ, strength, evsrc, prov, rationale, quote=None, where=None, note=None
    ):
        edges.append(
            {
                "src": src,
                "dst": dst,
                "type": typ,
                "strength": strength,
                "evidence_source": evsrc,
                "provenance": prov,
                "rationale": rationale,
                "quote": quote,
                "where": where,
                "note": note,
                "documented": prov in ("observed_native", "explicit_declaration"),
                "audited_at": ts,
            }
        )

    for c, p in sorted(parent.items()):
        add_edge(
            p,
            c,
            "parent_of",
            "high",
            "issue_body" if "native" not in decl_src[(p, c)] else "native",
            "explicit_declaration",
            "ownership: " + ", ".join(sorted(decl_src[(p, c)])),
        )
    for n in sorted(issues):
        for b in (rel.get(n, {}).get("blockedBy") or {}).get("nodes", []):
            add_edge(
                b["number"],
                n,
                "blocks",
                "high",
                "native",
                "observed_native",
                "native GitHub blocked_by link",
            )
    decisions = {k: v for k, v in cur.get("human_decisions", {}).items() if not k.startswith("_")}
    approved_by = {(a, b): k for k, d in decisions.items() for a, b in d.get("approved_edges", [])}
    for e in cur["explicit_prose_edges"]:
        add_edge(
            e["src"],
            e["dst"],
            e["type"],
            e["strength"],
            e["source"],
            "explicit_declaration",
            e.get("note") or "stated in prose",
            e.get("quote"),
            e.get("where"),
            e.get("note"),
        )
        if e["type"] == "blocks" and (e["src"], e["dst"]) in approved_by:
            edges[-1]["approved_by"] = approved_by[(e["src"], e["dst"])]
    for e in cur["inferred_edges"]:
        add_edge(
            e["src"],
            e["dst"],
            e["type"],
            e["strength"],
            "agent_analysis",
            "agent_inference",
            e["rationale"],
        )
    for epic, pairs in cur["inferred_sequences"].items():
        if epic.startswith("_"):
            continue
        for a, b in pairs:
            add_edge(
                a,
                b,
                "blocks",
                "medium",
                "agent_analysis",
                "agent_inference",
                f"inferred define->implement->validate order inside epic #{epic}",
            )

    # merge duplicates: a native edge and the prose edge that explains it become one edge
    merged: dict[tuple[int, int, str], dict] = {}
    rank = {"observed_native": 0, "explicit_declaration": 1, "agent_inference": 2}
    duplicates = []
    for e in edges:
        key = (e["src"], e["dst"], e["type"])
        if key in merged:
            m = merged[key]
            same_prov = m["provenance"] == e["provenance"]
            if same_prov:
                duplicates.append(
                    {
                        "src": e["src"],
                        "dst": e["dst"],
                        "type": e["type"],
                        "provenance": e["provenance"],
                    }
                )
            m.setdefault("corroborated_by", []).append(
                {
                    k: e[k]
                    for k in ("provenance", "evidence_source", "strength", "quote", "where")
                    if e.get(k)
                }
            )
            if rank[e["provenance"]] < rank[m["provenance"]]:
                for k in ("provenance", "evidence_source", "documented"):
                    m[k] = e[k]
            if e["strength"] == "high":
                m["strength"] = "high"
            continue
        merged[key] = dict(e)
    edges = list(merged.values())
    native_pairs = {
        (b["number"], n)
        for n in issues
        for b in (rel.get(n, {}).get("blockedBy") or {}).get("nodes", [])
    }
    native_parent_pairs = {
        (inv_by[n]["native"]["parent"], n) for n in inv_by if inv_by[n]["native"]["parent"]
    }

    def is_open(n: int) -> bool:
        return n in issues and issues[n]["state"] == "open"

    def delivered(n: int) -> bool:
        return n in issues and DELIVERED_LABEL in labels(n)

    for i, e in enumerate(sorted(edges, key=lambda e: (e["type"], e["src"], e["dst"]))):
        e["id"] = f"E{i + 1:03d}"
        both_open = is_open(e["src"]) and is_open(e["dst"])
        documented_high = (
            e["provenance"] in ("observed_native", "explicit_declaration")
            and e["strength"] == "high"
        )
        if e["type"] == "parent_of":
            e["native_present"] = (e["src"], e["dst"]) in native_parent_pairs
            e["sync"] = (
                "present"
                if e["native_present"]
                else ("eligible" if both_open else "excluded_closed_endpoint")
            )
        elif e["type"] == "blocks":
            e["native_present"] = (e["src"], e["dst"]) in native_pairs
            if e["native_present"]:
                e["sync"] = "present"
            elif not both_open or delivered(e["src"]):
                e["sync"] = "excluded_closed_or_delivered_endpoint"
            elif documented_high or e.get("approved_by"):
                e["sync"] = "eligible"
            elif e["provenance"] == "explicit_declaration":
                e["sync"] = "requires_human_approval"
            else:
                e["sync"] = "excluded_inferred"
        else:
            e["native_present"] = False
            e["sync"] = "not_syncable_type"
        e["category"] = (
            "ownership"
            if e["type"] == "parent_of"
            else CATEGORY.get(e["type"], "architectural_reference")
        )
    edges.sort(key=lambda e: e["id"])

    # ---------- classification
    cls = cur["classification"]
    classification = []
    for n in sorted(open_ids | excluded):
        k = kind(n)
        tri = inv_by[n]["declared"]["existing_triage"]
        entry = {"number": n, "kind": k, "existing_triage": tri, "provenance": "agent_inference"}
        if k == "atomic":
            c = cls.get(str(n))
            if c:
                entry.update(
                    {
                        "difficulty": c["d"],
                        "impact": c["i"],
                        "work_types": c["types"],
                        "confidence": c["conf"],
                        "domain": c["domain"],
                        "component": c["component"],
                        "risk": c["risk"],
                        "basis": c["basis"],
                        "status": "classified",
                    }
                )
                if len(c["types"]) > 2 or c.get("decompose"):
                    entry["decomposition_note"] = (
                        c.get("decompose") or "Several independent work types."
                    )
                if c.get("overlap_with_delivered"):
                    entry["overlap_with_delivered"] = c["overlap_with_delivered"]
            else:
                entry.update(
                    {"status": "unresolved", "basis": "no classification recorded in curation.json"}
                )
        elif k == "epic":
            lv = [cls[str(x)] for x in leaves(n) if str(x) in cls]
            dmax = max((c["d"] for c in lv), default=None)
            imax = max((c["i"] for c in lv), default=None)
            entry.update(
                {
                    "status": "aggregate",
                    "aggregate": {
                        "leaves": len(leaves(n)),
                        "max_difficulty": dmax,
                        "max_impact": imax,
                        "difficulty_weight_sum": sum(D_WEIGHT[c["d"]] for c in lv),
                        "domains": sorted({c["domain"] for c in lv}),
                    },
                    "basis": "Epics are not scored on D/I; the figures aggregate their leaves.",
                }
            )
        else:
            entry.update(
                {
                    "status": "not_applicable",
                    "basis": cur["node_kinds"]["tracking"].get(str(n))
                    or cur["excluded"].get(str(n)),
                }
            )
        classification.append(entry)
    cls_by = {c["number"]: c for c in classification}

    # ---------- readiness
    blocks_in: dict[int, list[dict]] = defaultdict(list)
    for e in edges:
        if e["type"] in BLOCKING:
            blocks_in[e["dst"]].append(e)
    flags = {int(k): v for k, v in cur["readiness_flags"].items()}

    def committed(e: dict) -> bool:
        """A blocks edge that readiness honours: native, or written down with high strength."""
        return (
            e["provenance"] == "observed_native"
            or bool(e.get("approved_by"))
            or (e["provenance"] == "explicit_declaration" and e["strength"] == "high")
        )

    readiness: dict[int, dict] = {}

    def atomic_state(n: int) -> dict:
        reasons, caveats, evidence = [], [], []
        own = [e for e in blocks_in[n] if committed(e)]
        inh = [(a, e) for a in ancestors(n) for e in blocks_in[a] if committed(e)]
        pending = sorted(
            {
                e["src"]
                for x in [n, *ancestors(n)]
                for e in blocks_in[x]
                if e["provenance"] == "explicit_declaration"
                and not committed(e)
                and is_open(e["src"])
            }
        )
        open_blockers = [
            {"blocker": e["src"], "edge": e["id"], "via": "self", "strength": e["strength"]}
            for e in own
            if is_open(e["src"]) and not delivered(e["src"])
        ]
        open_blockers += [
            {
                "blocker": e["src"],
                "edge": e["id"],
                "via": f"ancestor_#{a}",
                "strength": e["strength"],
            }
            for a, e in inh
            if is_open(e["src"]) and not delivered(e["src"])
        ]
        seen_b, dedup = set(), []
        for b in open_blockers:
            if b["blocker"] not in seen_b:
                seen_b.add(b["blocker"])
                dedup.append(b)
        open_blockers = dedup
        inferred_open = [
            e["src"]
            for e in blocks_in[n]
            if e["provenance"] == "agent_inference" and is_open(e["src"])
        ]
        prs = inv_by[n]["linked_prs"]
        open_prs = [p for p in prs if p["state"] == "OPEN"]
        merged_prs = [p["number"] for p in prs if p["state"] == "MERGED"]
        if merged_prs:
            evidence.append(
                {
                    "kind": "merged_pr_cross_reference",
                    "prs": merged_prs,
                    "note": "A cross-reference only; it does not establish delivery of this issue's scope.",
                }
            )
        if issues[n]["state"] == "closed":
            state = "completed" if issues[n].get("state_reason") == "completed" else "not_planned"
        elif delivered(n):
            state = "validation_pending"
            reasons.append("labelled 'delivered: develop' but still open")
        elif n in flags:
            state = flags[n]["state"]
            reasons.append(flags[n]["why"])
        elif open_blockers:
            state = "blocked"
            reasons.append(
                "open predecessor(s): "
                + ", ".join(f"#{b['blocker']} ({b['via']})" for b in open_blockers)
            )
        elif open_prs:
            state = "in_review"
            reasons.append("open PR(s): " + ", ".join(f"#{p['number']}" for p in open_prs))
        else:
            state = "ready"
            reasons.append("no open explicit or native predecessor")
        if state == "ready" or state == "blocked":
            if pending:
                caveats.append(
                    {
                        "code": "PENDING_DECISION_PREDECESSOR",
                        "issues": pending,
                        "detail": "A written but medium-strength prerequisite awaiting human approval.",
                    }
                )
            if inferred_open:
                caveats.append(
                    {"code": "INFERRED_PREDECESSOR_OPEN", "issues": sorted(inferred_open)}
                )
            if inv_by[n]["declared"]["parent"] and 697 <= n <= 758:
                caveats.append(
                    {
                        "code": "ACCEPTANCE_GENERIC",
                        "detail": "The acceptance criteria are template bullets (finding F-04).",
                    }
                )
            c = cls.get(str(n), {})
            if c.get("conf") == "low":
                caveats.append({"code": "LOW_SCOPE_CONFIDENCE"})
            if c.get("overlap_with_delivered"):
                caveats.append(
                    {"code": "OVERLAPS_DELIVERED", "issues": [c["overlap_with_delivered"]]}
                )
        return {
            "number": n,
            "kind": kind(n),
            "state": state,
            "github_state": issues[n]["state"],
            "reasons": reasons,
            "open_blockers": open_blockers,
            "caveats": caveats,
            "evidence": evidence,
            "derived": True,
            "derived_at": ts,
        }

    for n in sorted(open_ids):
        if kind(n) in ("atomic", "tracking"):
            readiness[n] = atomic_state(n)
    # epics bottom-up
    epics = sorted(
        (n for n in open_ids if kind(n) == "epic"),
        key=lambda x: -max((len(ancestors(l)) for l in leaves(x)), default=0),
    )
    for n in sorted(
        epics, key=lambda x: max(len(ancestors(c)) for c in leaves(x)) - len(ancestors(x))
    ):
        base = atomic_state(n)
        kids = [readiness[c]["state"] for c in children[n] if c in readiness]
        counts = {s: kids.count(s) for s in sorted(set(kids))}
        if base["open_blockers"]:
            state = "blocked"
        elif any(s in ("in_progress", "in_review") for s in kids):
            state = "in_progress"
        elif all(s == "completed" for s in kids) and kids:
            state = "validation_pending"
        elif any(s == "ready" for s in kids):
            state = "ready"
        elif all(s == "blocked" for s in kids):
            state = "blocked"
        else:
            state = "needs_clarification"
        base.update(
            {
                "state": state,
                "children_states": counts,
                "reasons": base["reasons"]
                if base["open_blockers"]
                else [f"aggregated from {len(kids)} children"],
            }
        )
        readiness[n] = base

    # ---------- portfolio analysis
    atomic = [n for n in sorted(open_ids) if kind(n) == "atomic"]
    grid = {
        d: {i: 0 for i in ("I1", "I2", "I3", "I4", "I5")} for d in ("D1", "D2", "D3", "D4", "D5")
    }
    for n in atomic:
        c = cls_by[n]
        if c["status"] == "classified":
            grid[c["difficulty"]][c["impact"]] += 1
    domain_counts, state_counts, ms_counts = defaultdict(int), defaultdict(int), defaultdict(int)
    for n in atomic:
        domain_counts[cls_by[n].get("domain", "unclassified")] += 1
        state_counts[readiness[n]["state"]] += 1
        ms_counts[effective_milestone(n)[0] or "(none)"] += 1

    leaf_nodes = {n for n in open_ids if kind(n) in ("atomic", "tracking")}
    weight = {n: D_WEIGHT.get(cls.get(str(n), {}).get("d"), 0) for n in leaf_nodes}

    def expanded(level: int) -> set[tuple[int, int]]:
        """level 0: committed edges; 1: + written edges awaiting a decision; 2: + agent inferences."""
        out = set()
        for e in edges:
            if e["type"] not in BLOCKING or not (is_open(e["src"]) and is_open(e["dst"])):
                continue
            tier = 0 if committed(e) else (1 if e["provenance"] == "explicit_declaration" else 2)
            if tier > level:
                continue
            for a in leaves(e["src"]):
                for b in leaves(e["dst"]):
                    if a in leaf_nodes and b in leaf_nodes and a != b:
                        out.add((a, b))
        return out

    analysis = {}
    for label, inc in (("committed", 0), ("plus_pending_decisions", 1), ("plus_inferred", 2)):
        ex = expanded(inc)
        cyc = find_cycles(leaf_nodes, sorted(ex))
        if cyc:
            analysis[label] = {"error": "cycle", "cycles": cyc}
            continue
        length, path = longest_path(leaf_nodes, ex, weight)
        succ = defaultdict(set)
        for a, b in ex:
            succ[a].add(b)

        def reach(u, seen=None):
            seen = seen if seen is not None else set()
            for v in succ[u]:
                if v not in seen:
                    seen.add(v)
                    reach(v, seen)
            return seen

        fan = sorted(((len(reach(n)), n) for n in leaf_nodes), reverse=True)
        preds = {b for _, b in ex}
        analysis[label] = {
            "critical_path": {
                "weight": length,
                "issues": path,
                "weights": "D1=1 D2=2 D3=3 D4=5 D5=8 (relative effort, not time)",
            },
            "bottlenecks": [
                {
                    "issue": n,
                    "transitive_dependents": k,
                    "difficulty": cls.get(str(n), {}).get("d"),
                    "impact": cls.get(str(n), {}).get("i"),
                }
                for k, n in fan[:10]
                if k
            ],
            "startable_now": sorted(
                n
                for n in leaf_nodes
                if n not in preds and readiness.get(n, {}).get("state") == "ready"
            ),
            "edges": len(ex),
        }
    hard = defaultdict(list)
    for n in atomic:
        if cls.get(str(n), {}).get("d") in ("D4", "D5"):
            root = (ancestors(n) or [n])[-1]
            hard[root].append(n)
    cross = []
    root_of = {n: (ancestors(n) or [n])[-1] for n in open_ids}
    for e in edges:
        if e["type"] == "parent_of" or not (e["src"] in open_ids and e["dst"] in open_ids):
            continue
        rs, rd = root_of[e["src"]], root_of[e["dst"]]
        ds = cls.get(str(e["src"]), {}).get("domain")
        dd = cls.get(str(e["dst"]), {}).get("domain")
        if rs != rd or (ds and dd and ds != dd):
            cross.append(
                {
                    "edge": e["id"],
                    "source": e["src"],
                    "target": e["dst"],
                    "relationship": e["type"],
                    "category": e["category"],
                    "blocking": e["type"] in BLOCKING,
                    "confidence": e["strength"],
                    "provenance": e["provenance"],
                    "evidence": e.get("where") or e["evidence_source"],
                    "source_initiative": rs,
                    "target_initiative": rd,
                    "boundary": "epic" if rs != rd else "domain",
                    "sync": e["sync"],
                }
            )

    portfolio = {
        "schema_version": SCHEMA_VERSION,
        "generated_from_snapshot": ts,
        "difficulty_impact_matrix": {
            "unit": "atomic open issues",
            "count": len(atomic),
            "rows": grid,
        },
        "hierarchy_nodes": {
            "epics": len(epics),
            "tracking": sorted(tracking & open_ids),
            "roots": roots,
        },
        "by_domain": dict(sorted(domain_counts.items())),
        "by_readiness": dict(sorted(state_counts.items())),
        "by_effective_milestone": dict(sorted(ms_counts.items())),
        "high_difficulty_concentration": {
            f"#{k}": v for k, v in sorted(hard.items(), key=lambda kv: -len(kv[1]))
        },
        "analysis": analysis,
        "external_dependencies": [
            {
                "issue": 614,
                "dependency": "PyIceberg equality-delete support (apache/iceberg#6568)",
                "evidence": "#614 comment 2026-11-22",
            }
        ],
        "decisions_requiring_approval": cur["human_decisions_pending"],
    }

    # ---------- validation
    checks = []

    def check(cid, severity, ok, detail, items=None):
        checks.append(
            {
                "id": cid,
                "severity": severity,
                "status": "pass" if ok else "fail",
                "detail": detail,
                "items": items or [],
            }
        )

    missing = [e["id"] for e in edges if e["src"] not in issues or e["dst"] not in issues]
    check(
        "V01-missing-endpoints",
        "error",
        not missing,
        "Every edge endpoint exists as an issue.",
        missing,
    )
    check(
        "V02-duplicate-edges",
        "error",
        not duplicates,
        "No duplicate edge with the same provenance.",
        duplicates,
    )
    selfref = [e["id"] for e in edges if e["src"] == e["dst"]]
    check("V03-self-references", "error", not selfref, "No edge points at its own source.", selfref)
    check(
        "V04-single-ownership-parent",
        "error",
        not hierarchy_conflicts,
        "Every child has exactly one ownership parent.",
        hierarchy_conflicts,
    )
    own_cycles = find_cycles(set(issues), [(p, c) for c, p in parent.items()])
    check(
        "V05-ownership-acyclic",
        "error",
        not own_cycles,
        "The ownership hierarchy is a forest.",
        own_cycles,
    )
    ex_edges = [
        (e["src"], e["dst"])
        for e in edges
        if e["type"] in BLOCKING and e["provenance"] != "agent_inference"
    ]
    # (V06 checks every written edge, committed or pending)
    c1 = find_cycles(set(issues), ex_edges)
    check(
        "V06-execution-dag-explicit",
        "error",
        not c1,
        "The native and explicit blocks graph is acyclic.",
        c1,
    )
    all_edges = [(e["src"], e["dst"]) for e in edges if e["type"] in BLOCKING]
    c2 = find_cycles(set(issues), all_edges)
    check(
        "V07-execution-dag-with-inferred",
        "warning",
        not c2,
        "Adding inferred edges keeps the graph acyclic.",
        c2,
    )
    unexplained = [
        e["id"]
        for e in edges
        if e["type"] == "blocks"
        and e["provenance"] == "observed_native"
        and (is_open(e["src"]) or is_open(e["dst"]))
        and not any(c["provenance"] == "explicit_declaration" for c in e.get("corroborated_by", []))
    ]
    check(
        "V08-native-edges-explained",
        "warning",
        not unexplained,
        "Every native blocked_by has a written rationale (issue-dependency convention).",
        unexplained,
    )
    missing_native = [e["id"] for e in edges if e["sync"] == "eligible" and e["type"] == "blocks"]
    check(
        "V09-explicit-blockers-native",
        "warning",
        not missing_native,
        "Every high-strength written blocker exists as a native link.",
        missing_native,
    )
    to_closed = [
        {
            "edge": e["id"],
            "src": e["src"],
            "src_state": issues[e["src"]]["state"],
            "src_reason": issues[e["src"]].get("state_reason"),
        }
        for e in edges
        if e["type"] in BLOCKING
        and e["src"] in issues
        and is_open(e["dst"])
        and not is_open(e["src"])
    ]
    check(
        "V10-blockers-on-closed-work",
        "warning",
        not to_closed,
        "No open issue is blocked by closed work.",
        to_closed,
    )
    ms_violations = []
    for e in edges:
        if e["type"] in BLOCKING and is_open(e["src"]) and is_open(e["dst"]):
            a, b = effective_milestone(e["src"])[0], effective_milestone(e["dst"])[0]
            if a and b and version_key(a) > version_key(b):
                ms_violations.append(
                    {
                        "edge": e["id"],
                        "blocker": e["src"],
                        "blocker_ms": a,
                        "blocked": e["dst"],
                        "blocked_ms": b,
                    }
                )
    check(
        "V11-milestone-order",
        "warning",
        not ms_violations,
        "No blocker sits in a later milestone than the work it blocks.",
        ms_violations,
    )
    no_ms = sorted(n for n in open_ids if kind(n) != "excluded" and not ms(n))
    check(
        "V12-milestone-coverage",
        "warning",
        not no_ms,
        "Every open in-scope issue has a milestone.",
        no_ms,
    )
    orphans = sorted(n for n in open_ids if kind(n) == "atomic" and n not in parent)
    check(
        "V13-orphans",
        "info",
        True,
        "Atomic issues with no ownership parent (allowed; listed).",
        orphans,
    )
    drift = [{"parent": h["number"], **d} for h in hnodes for d in h["checklist_drift"]]
    check(
        "V14-checklist-sync",
        "warning",
        not drift,
        "Parent checklists match their children's states.",
        drift,
    )
    no_native_parent = [
        e["id"] for e in edges if e["type"] == "parent_of" and not e["native_present"]
    ]
    check(
        "V15-hierarchy-native",
        "warning",
        not no_native_parent,
        "Every ownership link exists as a native sub-issue.",
        [f"{len(no_native_parent)} links"],
    )
    unresolved = sorted(c["number"] for c in classification if c["status"] == "unresolved")
    check(
        "V16-classification-coverage",
        "error",
        not unresolved,
        "Every open atomic issue is classified or explicitly unresolved.",
        unresolved,
    )
    d5_atomic = [n for n in atomic if cls_by[n].get("difficulty") == "D5"]
    check(
        "V17-d5-reserved", "warning", not d5_atomic, "D5 is not used on atomic issues.", d5_atomic
    )
    referenced_closed_np = sorted(
        m
        for m in referenced
        if m in issues
        and issues[m]["state"] == "closed"
        and issues[m].get("state_reason") == "not_planned"
    )
    check(
        "V18-references-to-not-planned",
        "info",
        True,
        "Closed not_planned issues still referenced by open ones (check the resolution is documented).",
        referenced_closed_np,
    )
    errors = sum(1 for c in checks if c["status"] == "fail" and c["severity"] == "error")

    validation = {
        "schema_version": SCHEMA_VERSION,
        "generated_from_snapshot": ts,
        "summary": {
            "checks": len(checks),
            "failed_errors": errors,
            "failed_warnings": sum(
                1 for c in checks if c["status"] == "fail" and c["severity"] == "warning"
            ),
        },
        "checks": checks,
    }

    # ---------- sync plan (dry run; nothing applied)
    def ok(hd: str) -> bool:
        return decisions.get(hd, {}).get("decision") in (
            "approved",
            "partially_approved",
            "epic_label_only",
        )

    sub_issue_ops = [
        {
            "op": "add_sub_issue",
            "parent": e["src"],
            "child": e["dst"],
            "child_database_id": inv_by[e["dst"]]["database_id"],
            "edge": e["id"],
            "approval": "HD-02",
            "approved": ok("HD-02"),
        }
        for e in edges
        if e["type"] == "parent_of" and e["sync"] == "eligible"
    ]
    dep_ops = [
        {
            "op": "add_blocked_by",
            "blocked": e["dst"],
            "blocker": e["src"],
            "blocker_database_id": inv_by.get(e["src"], {}).get("database_id"),
            "edge": e["id"],
            "strength": e["strength"],
            "group": ("B_human_approved" if e.get("approved_by") else "A_documented_high")
            if e["sync"] == "eligible"
            else "B_needs_decision",
            "approval": e.get("approved_by")
            or ("convention:issue-dependency" if e["sync"] == "eligible" else "HD-07"),
            "approved": e["sync"] == "eligible",
            "where": e.get("where"),
            "rationale_comment": e.get("quote") or e["rationale"],
        }
        for e in edges
        if e["type"] == "blocks" and e["sync"] in ("eligible", "requires_human_approval")
    ]
    sync_plan = {
        "schema_version": SCHEMA_VERSION,
        "generated_from_snapshot": ts,
        "mode": "dry_run",
        "applied": False,
        "labels_to_create": [
            {
                "name": "epic",
                "color": "5319e7",
                "description": "Coordination issue; work happens in its sub-issues",
                "approval": "HD-08",
                "approved": ok("HD-08"),
                "apply_to": sorted(epics),
            }
        ],
        "classification_labels": {
            "proposed": False,
            "reason": "Keep D/I in the manifests unless HD-08 says otherwise.",
        },
        "sub_issues": sub_issue_ops,
        "blocked_by": dep_ops,
        "milestones_to_create": [
            dict(m, approved=ok(m["approval"])) for m in cur.get("milestones_to_create", [])
        ],
        "milestone_proposals": {
            "approval": "HD-03",
            "items": [
                {
                    "issue": n,
                    "proposed": effective_milestone(n)[0],
                    "source": effective_milestone(n)[1],
                    "approved": ok("HD-03"),
                }
                for n in sorted(open_ids)
                if not ms(n) and effective_milestone(n)[0]
            ],
        },
        "conflicting_existing_relationships": [],
        "decision_comments": [dict(c, approved=True) for c in cur.get("decision_comments", [])],
        "excluded_from_sync": [
            {
                "edge": e["id"],
                "src": e["src"],
                "dst": e["dst"],
                "type": e["type"],
                "reason": e["sync"],
            }
            for e in edges
            if e["sync"] in ("excluded_inferred", "excluded_closed_or_delivered_endpoint")
        ],
        "never": [
            "remove an existing relationship",
            "replace an existing parent",
            "edit an issue body",
            "close an issue or a milestone",
        ],
    }

    return {
        "issue_inventory.json": {
            "schema_version": SCHEMA_VERSION,
            "repository": repo,
            "snapshot_at": ts,
            "counts": {
                "issues_total": len(issues),
                "open_in_scope": len(open_ids),
                "excluded": sorted(excluded),
                "inventoried": len(inventory),
            },
            "issues": inventory,
        },
        "classification_manifest.json": {
            "schema_version": SCHEMA_VERSION,
            "generated_from_snapshot": ts,
            "scales": cur["scales"],
            "entries": classification,
        },
        "ownership_hierarchy.json": {
            "schema_version": SCHEMA_VERSION,
            "generated_from_snapshot": ts,
            "roots": roots,
            "conflicts": hierarchy_conflicts,
            "nodes": hnodes,
        },
        "dependency_graph.json": {
            "schema_version": SCHEMA_VERSION,
            "generated_from_snapshot": ts,
            "direction": "src blocks dst == dst blocked_by src; src parent_of dst",
            "nodes": sorted(open_ids | {e["src"] for e in edges} | {e["dst"] for e in edges}),
            "edges": edges,
        },
        "cross_relationship_manifest.json": {
            "schema_version": SCHEMA_VERSION,
            "generated_from_snapshot": ts,
            "relationships": cross,
        },
        "execution_readiness.json": {
            "schema_version": SCHEMA_VERSION,
            "generated_from_snapshot": ts,
            "note": "A derived projection. GitHub's open/closed state stays authoritative.",
            "states": [readiness[n] for n in sorted(readiness)],
        },
        "portfolio_matrix.json": portfolio,
        "validation_report.json": validation,
        "sync_plan.json": sync_plan,
    }, errors


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--repo", default="brunolnetto/sagaz")
    ap.add_argument(
        "--raw", type=Path, help="load the snapshot from this directory instead of GitHub"
    )
    ap.add_argument("--save-raw", type=Path, help="save the fetched snapshot here")
    args = ap.parse_args()
    if args.raw:
        snap = json.loads((args.raw / "snapshot.json").read_text())
    else:
        snap = fetch_snapshot(args.repo)
        if args.save_raw:
            args.save_raw.mkdir(parents=True, exist_ok=True)
            (args.save_raw / "snapshot.json").write_text(json.dumps(snap))
    cur = json.loads((HERE / "curation.json").read_text())
    outputs, errors = build(snap, cur)
    OUT.mkdir(exist_ok=True)
    for name, data in outputs.items():
        (OUT / name).write_text(
            json.dumps(data, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
        )
    v = outputs["validation_report.json"]["summary"]
    print(
        f"wrote {len(outputs)} files to {OUT}; checks={v['checks']} errors={v['failed_errors']} warnings={v['failed_warnings']}"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
