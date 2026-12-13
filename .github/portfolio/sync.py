#!/usr/bin/env python3
"""Apply the approved operations of out/sync_plan.json to GitHub.

    python .github/portfolio/sync.py            # dry run: preflight and print what would change
    python .github/portfolio/sync.py --apply    # mutate, then verify

Properties:
- Only operations marked "approved": true in the plan are considered.
- Preflight reads the current GitHub state for every operation before any write. A conflict
  (an existing different parent, an existing milestone, a closed or missing endpoint) aborts
  the whole run before the first mutation.
- Idempotent: an operation whose effect already exists is skipped. Rationale comments carry
  a hidden marker and are never posted twice. Safe to re-run after a partial failure.
- Never removes a relationship, replaces a parent or milestone, or edits an issue body.
- Every operation is logged as one JSON line in out/sync_log.jsonl.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PLAN = HERE / "out" / "sync_plan.json"
LOG = HERE / "out" / "sync_log.jsonl"
PAUSE = 0.7  # seconds between mutations (secondary rate limits)


class GhError(RuntimeError):
    pass


def gh(args: list[str], *, retries: int = 4) -> object:
    for attempt in range(retries):
        p = subprocess.run(["gh", *args], capture_output=True, text=True)
        if p.returncode == 0:
            return json.loads(p.stdout) if p.stdout.strip() else None
        err = p.stderr
        if (
            any(s in err for s in ("rate limit", "secondary rate", "HTTP 502", "HTTP 503"))
            and attempt < retries - 1
        ):
            time.sleep(10 * (attempt + 1))
            continue
        raise GhError(f"gh {' '.join(args[:4])}...: {err.strip()}")
    raise GhError("unreachable")


def log(entry: dict) -> None:
    entry["at"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    with LOG.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--repo", default="brunolnetto/sagaz")
    ap.add_argument("--apply", action="store_true", help="perform the mutations (default: dry run)")
    args = ap.parse_args()
    repo = args.repo
    owner, name = repo.split("/")
    plan = json.loads(PLAN.read_text())
    mode = "apply" if args.apply else "dry_run"

    # ------------------------------------------------------------ current state
    nums: set[int] = set()
    subs = [o for o in plan["sub_issues"] if o["approved"]]
    deps = [o for o in plan["blocked_by"] if o["approved"]]
    mils = [o for o in plan["milestone_proposals"]["items"] if o["approved"]]
    labels = [o for o in plan["labels_to_create"] if o["approved"]]
    comments = [o for o in plan.get("decision_comments", []) if o["approved"]]
    for o in subs:
        nums |= {o["parent"], o["child"]}
    for o in deps:
        nums |= {o["blocker"], o["blocked"]}
    nums |= {o["issue"] for o in mils} | {o["issue"] for o in comments}
    for lab in labels:
        nums |= set(lab["apply_to"])

    state: dict[int, dict] = {}
    q = (
        "query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){issue(number:$n){"
        "number databaseId state milestone{title} labels(first:50){nodes{name}} parent{number} "
        "blockedBy(first:50){nodes{number}} comments(last:100){nodes{body}}}}}"
    )
    for n in sorted(nums):
        d = gh(
            [
                "api",
                "graphql",
                "-f",
                f"query={q}",
                "-f",
                f"o={owner}",
                "-f",
                f"r={name}",
                "-F",
                f"n={n}",
            ]
        )
        i = d["data"]["repository"]["issue"]
        if i is None:
            state[n] = {"missing": True}
            continue
        state[n] = {
            "db": i["databaseId"],
            "open": i["state"] == "OPEN",
            "milestone": (i["milestone"] or {}).get("title"),
            "labels": {x["name"] for x in i["labels"]["nodes"]},
            "parent": (i["parent"] or {}).get("number"),
            "blocked_by": {x["number"] for x in i["blockedBy"]["nodes"]},
            "comments": [c["body"] for c in i["comments"]["nodes"]],
        }
    milestones = {
        m["title"]: m["number"]
        for m in gh(["api", f"repos/{repo}/milestones?state=all&per_page=100"])
    }
    new_ms = [
        m
        for m in plan.get("milestones_to_create", [])
        if m["approved"] and m["title"] not in milestones
    ]
    repo_labels = {
        x["name"] for x in gh(["label", "list", "-R", repo, "-L", "300", "--json", "name"])
    }

    # ------------------------------------------------------------ preflight
    todo, skip, conflicts = [], [], []

    def endpoint_ok(n: int, what: str) -> bool:
        s = state.get(n, {"missing": True})
        if s.get("missing"):
            conflicts.append({"issue": n, "reason": f"{what}: issue does not exist"})
            return False
        if not s["open"]:
            conflicts.append({"issue": n, "reason": f"{what}: issue is closed"})
            return False
        return True

    for o in subs:
        p, c = o["parent"], o["child"]
        if not (endpoint_ok(p, "parent") and endpoint_ok(c, "child")):
            continue
        cur = state[c]["parent"]
        if cur == p:
            skip.append({"op": "add_sub_issue", "parent": p, "child": c, "why": "already present"})
        elif cur is not None:
            conflicts.append(
                {"issue": c, "reason": f"already has parent #{cur}; plan says #{p}; never replaced"}
            )
        else:
            todo.append(
                {"op": "add_sub_issue", "parent": p, "child": c, "child_db": state[c]["db"]}
            )
    for o in deps:
        a, b = o["blocker"], o["blocked"]
        if not (endpoint_ok(a, "blocker") and endpoint_ok(b, "blocked")):
            continue
        marker = f"<!-- portfolio:dep:{a}->{b} -->"
        if a in state[b]["blocked_by"]:
            skip.append(
                {"op": "add_blocked_by", "blocker": a, "blocked": b, "why": "already present"}
            )
        else:
            todo.append(
                {"op": "add_blocked_by", "blocker": a, "blocked": b, "blocker_db": state[a]["db"]}
            )
        if not any(marker in body for body in state[b]["comments"]):
            text = (
                f"Blocked by #{a}. "
                + (f"{o['where']}: " if o.get("where") else "")
                + f'"{o["rationale_comment"]}"'
                + f"\n\nRecorded as a native dependency from the issue-portfolio audit "
                f"(approval: {o['approval']}).\n{marker}"
            )
            todo.append({"op": "comment", "issue": b, "marker": marker, "body": text})
    for o in mils:
        n, title = o["issue"], o["proposed"]
        if not endpoint_ok(n, "milestone target"):
            continue
        if title not in milestones and not any(m["title"] == title for m in new_ms):
            conflicts.append({"issue": n, "reason": f"milestone '{title}' does not exist"})
        elif state[n]["milestone"] == title:
            skip.append({"op": "set_milestone", "issue": n, "why": "already set"})
        elif state[n]["milestone"]:
            conflicts.append(
                {"issue": n, "reason": f"has milestone '{state[n]['milestone']}'; never replaced"}
            )
        else:
            todo.append({"op": "set_milestone", "issue": n, "milestone": title})
    for lab in labels:
        if lab["name"] not in repo_labels:
            todo.append(
                {
                    "op": "create_label",
                    "name": lab["name"],
                    "color": lab["color"],
                    "description": lab["description"],
                }
            )
        for n in lab["apply_to"]:
            if not endpoint_ok(n, "label target"):
                continue
            if lab["name"] in state[n]["labels"]:
                skip.append({"op": "add_label", "issue": n, "why": "already labelled"})
            else:
                todo.append({"op": "add_label", "issue": n, "label": lab["name"]})
    for o in comments:
        n, marker = o["issue"], f"<!-- {o['marker']} -->"
        if not endpoint_ok(n, "comment target"):
            continue
        if any(marker in body for body in state[n]["comments"]):
            skip.append({"op": "comment", "issue": n, "why": "decision comment already posted"})
        else:
            todo.append(
                {"op": "comment", "issue": n, "marker": marker, "body": o["body"] + "\n" + marker}
            )

    for m in new_ms:
        todo.append(
            {"op": "create_milestone", "title": m["title"], "description": m["description"]}
        )
    order = {
        "create_milestone": -1,
        "create_label": 0,
        "add_sub_issue": 1,
        "add_blocked_by": 2,
        "comment": 3,
        "set_milestone": 4,
        "add_label": 5,
    }
    todo.sort(key=lambda t: order[t["op"]])
    summary = {k: sum(1 for t in todo if t["op"] == k) for k in order}
    print(f"mode={mode} to_do={len(todo)} {summary} skipped={len(skip)} conflicts={len(conflicts)}")
    for c in conflicts:
        print("  CONFLICT", c)
    log(
        {
            "event": "preflight",
            "mode": mode,
            "to_do": summary,
            "skipped": len(skip),
            "conflicts": conflicts,
        }
    )
    if conflicts:
        print("aborting: resolve conflicts first (nothing was written)")
        return 2
    if not args.apply:
        for t in todo:
            print(
                "  would",
                {k: v for k, v in t.items() if k not in ("body",)},
                ("| " + t["body"].splitlines()[0][:110]) if "body" in t else "",
            )
        return 0

    # ------------------------------------------------------------ apply
    failed = 0
    for t in todo:
        try:
            if t["op"] == "create_milestone":
                made = gh(
                    [
                        "api",
                        "-X",
                        "POST",
                        f"repos/{repo}/milestones",
                        "-f",
                        f"title={t['title']}",
                        "-f",
                        f"description={t['description']}",
                    ]
                )
                milestones[t["title"]] = made["number"]
            elif t["op"] == "create_label":
                gh(
                    [
                        "api",
                        "-X",
                        "POST",
                        f"repos/{repo}/labels",
                        "-f",
                        f"name={t['name']}",
                        "-f",
                        f"color={t['color']}",
                        "-f",
                        f"description={t['description']}",
                    ]
                )
            elif t["op"] == "add_sub_issue":
                gh(
                    [
                        "api",
                        "-X",
                        "POST",
                        f"repos/{repo}/issues/{t['parent']}/sub_issues",
                        "-F",
                        f"sub_issue_id={t['child_db']}",
                    ]
                )
            elif t["op"] == "add_blocked_by":
                gh(
                    [
                        "api",
                        "-X",
                        "POST",
                        f"repos/{repo}/issues/{t['blocked']}/dependencies/blocked_by",
                        "-F",
                        f"issue_id={t['blocker_db']}",
                    ]
                )
            elif t["op"] == "comment":
                gh(
                    [
                        "api",
                        "-X",
                        "POST",
                        f"repos/{repo}/issues/{t['issue']}/comments",
                        "-f",
                        f"body={t['body']}",
                    ]
                )
            elif t["op"] == "set_milestone":
                gh(
                    [
                        "api",
                        "-X",
                        "PATCH",
                        f"repos/{repo}/issues/{t['issue']}",
                        "-F",
                        f"milestone={milestones[t['milestone']]}",
                    ]
                )
            elif t["op"] == "add_label":
                gh(
                    [
                        "api",
                        "-X",
                        "POST",
                        f"repos/{repo}/issues/{t['issue']}/labels",
                        "-f",
                        f"labels[]={t['label']}",
                    ]
                )
            log({"event": "applied", **{k: v for k, v in t.items() if k != "body"}})
        except GhError as e:
            failed += 1
            log({"event": "failed", "error": str(e), **{k: v for k, v in t.items() if k != "body"}})
            print("  FAILED", t["op"], t.get("issue") or t.get("child") or t.get("blocked"), e)
        time.sleep(PAUSE)
    print(
        f"applied={len(todo) - failed} failed={failed}. Re-run with --apply to retry failures; "
        "then re-run without --apply to verify (expect to_do=0)."
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
