"""Schedule a PRD's parallel run: the ready/blocked/in-flight story sets + live isolation state.

Usage (from the repo root):
    PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_status.py <PRD-ID | PRD dir> [--json]

The orchestrator-parallel command (`.agents/commands/orchestrator-parallel.md`)
reads this to pick the next batch. It is READ ONLY: it never creates or removes a
worktree, a branch or a container -- that is `wt_up.py` / `wt_down.py`.

"ready"  = a `todo` story whose every `depends_on` is `done` (merged on the epic).
"blocked"= a `todo` story still waiting on a non-done dependency (the blockers are named).
"active" = a story `in-progress` (a plan exists / work underway).

It also lists the live isolation state so orphans are visible after a crash:
the `wt/...` git worktrees and the `harness-libsql-wt-*` containers. Both are
best-effort: if `git` or `docker` is absent the section is left empty, never an error.

Deterministic, like gen_index.py. Exit code is always 0 (it reports, it does not gate).
"""

import glob
import json
import os
import subprocess
import sys

import frontmatter

DONE = "done"
TODO = "todo"
ACTIVE = "in-progress"


def resolve_prd_dir(arg: str) -> str:
    if os.path.isdir(arg):
        return os.path.normpath(arg)
    matches = glob.glob(os.path.join(".agents", "PRDs", f"{arg}-*"))
    if len(matches) != 1:
        sys.exit(f"errors: cannot resolve PRD {arg!r} (matches: {matches})")
    return matches[0]


def load_stories(prd_name: str):
    files = sorted(glob.glob(os.path.join(".agents", "stories", prd_name, "STORY-*.md")))
    return [frontmatter.load(f).metadata for f in files]


def _run(cmd):
    """Best-effort shell-out; '' on any failure so a missing git/docker is not an error."""
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout
    except Exception:
        return ""


def live_worktrees():
    out = _run(["git", "worktree", "list", "--porcelain"])
    trees, cur = [], {}
    for line in out.splitlines():
        if line.startswith("worktree "):
            cur = {"dir": line[len("worktree "):]}
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch "):].replace("refs/heads/", "")
        elif line == "":
            if cur:
                trees.append(cur)
            cur = {}
    if cur:
        trees.append(cur)
    return [t for t in trees if t.get("branch", "").startswith("wt/")]


def live_containers():
    out = _run(["docker", "ps", "-a", "--filter", "name=harness-libsql-wt-",
                "--format", "{{.Names}}\t{{.Ports}}\t{{.State}}"])
    rows = []
    for line in out.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        rows.append({"name": parts[0],
                     "ports": parts[1] if len(parts) > 1 else "",
                     "state": parts[2] if len(parts) > 2 else ""})
    return rows


def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--json"]
    as_json = "--json" in sys.argv[1:]
    if len(args) != 1:
        sys.exit(__doc__)

    prd_dir = resolve_prd_dir(args[0])
    name = os.path.basename(prd_dir)
    stories = load_stories(name)
    if not stories:
        sys.exit(f"errors: no stories under .agents/stories/{name}/")

    status = {s.get("id"): s.get("status") for s in stories}

    ready, blocked, active, done_ids = [], [], [], []
    for s in stories:
        sid, st = s.get("id"), s.get("status")
        if st == DONE:
            done_ids.append(sid)
        elif st == ACTIVE:
            active.append(sid)
        elif st == TODO:
            waiting = [d for d in (s.get("depends_on") or []) if status.get(d) != DONE]
            if waiting:
                blocked.append({"id": sid, "waiting_on": waiting})
            else:
                ready.append(sid)
        # a 'blocked' status story is surfaced under blocked with no computable blockers
        elif st == "blocked":
            blocked.append({"id": sid, "waiting_on": s.get("depends_on") or ["(status: blocked)"]})

    ready.sort()
    report = {
        "prd": name,
        "counts": {"total": len(stories), "done": len(done_ids),
                   "active": len(active), "ready": len(ready), "blocked": len(blocked)},
        "ready": ready,
        "active": sorted(active),
        "blocked": sorted(blocked, key=lambda b: b["id"]),
        "worktrees": live_worktrees(),
        "containers": live_containers(),
    }

    if as_json:
        print(json.dumps(report, indent=2))
        return 0

    c = report["counts"]
    print(f"PRD: {name}")
    print(f"counts: total={c['total']} done={c['done']} active={c['active']} "
          f"ready={c['ready']} blocked={c['blocked']}")
    print(f"ready (launch next, lowest id first): {', '.join(ready) or '(none)'}")
    print(f"active (in flight): {', '.join(sorted(active)) or '(none)'}")
    if report["blocked"]:
        print("blocked:")
        for b in report["blocked"]:
            print(f"  {b['id']} waits on {', '.join(b['waiting_on'])}")
    print(f"live worktrees (wt/*): {len(report['worktrees'])}")
    for t in report["worktrees"]:
        print(f"  {t.get('branch')}  ->  {t.get('dir')}")
    print(f"live containers (harness-libsql-wt-*): {len(report['containers'])}")
    for ct in report["containers"]:
        print(f"  {ct['name']}  {ct['state']}  {ct['ports']}")
    # A width hint: how parallel this PRD *can* go right now.
    print(f"max parallelism available now: {len(ready)} ready "
          f"(DAG is {'wide' if len(ready) > 1 else 'narrow — mostly a chain'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
