"""Tear down a story's sandbox (worktree + libSQL container), or clean every orphan at once.

Usage (from the repo root):
    PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_down.py <STORY-ID> [--keep-branch] [options]
    PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_down.py --slot <N> [--keep-branch] [options]
    PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_down.py --all [--keep-branch] [options]

    --all          remove EVERY `wt/*` worktree and every `harness-libsql-wt-*` container.
                   This is the crash-recovery / fresh-start sweep the orchestrator runs in preflight.
    --keep-branch  do not delete the story branch (default: delete it when it is fully merged).
    --root DIR     worktree root (default: env HARNESS_WT_ROOT, else `<repo>/../.harness-worktrees`).
    --dry-run      print every git/docker command but run nothing.

Removing a worktree and a merged branch is safe: the work is already on the epic once the
orchestrator merged it. An UNMERGED branch is never deleted unless --all is given (a crash sweep),
and even then only the worktree checkout is removed -- the branch is kept so nothing is lost.
"""

import argparse
import glob
import json
import os
import subprocess
import sys


def repo_root() -> str:
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit("errors: not inside a git repository")
    return out.stdout.strip()


def run(cmd, dry: bool, check: bool = False):
    print("  $", " ".join(cmd))
    if dry:
        return ""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True)
    except FileNotFoundError:
        print(f"  (skipped: '{cmd[0]}' not found)")
        return ""
    if r.stdout.strip():
        print(r.stdout.strip())
    if r.returncode != 0 and r.stderr.strip():
        print(r.stderr.strip())
    if r.returncode != 0 and check:
        sys.exit(f"errors: command failed: {' '.join(cmd)}")
    return r.stdout


def wt_root(arg):
    root = repo_root()
    return os.path.abspath(arg or os.environ.get("HARNESS_WT_ROOT")
                           or os.path.join(os.path.dirname(root), ".harness-worktrees"))


def list_wt_worktrees():
    out = subprocess.run(["git", "worktree", "list", "--porcelain"],
                         capture_output=True, text=True).stdout
    trees, cur = [], {}
    for line in out.splitlines():
        if line.startswith("worktree "):
            cur = {"dir": line[len("worktree "):]}
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch "):].replace("refs/heads/", "")
        elif line == "" and cur:
            trees.append(cur); cur = {}
    if cur:
        trees.append(cur)
    return [t for t in trees if t.get("branch", "").startswith("wt/")]


def branch_merged(branch: str) -> bool:
    out = subprocess.run(["git", "branch", "--merged"], capture_output=True, text=True).stdout
    return any(line.strip().lstrip("* ").strip() == branch for line in out.splitlines())


def teardown_one(wt_dir, branch, slot, keep_branch, dry):
    if slot is not None:
        run(["docker", "rm", "-f", f"harness-libsql-wt-{slot}"], dry)
    if wt_dir and os.path.isdir(wt_dir):
        run(["git", "worktree", "remove", "--force", wt_dir], dry)
    run(["git", "worktree", "prune"], dry)
    if branch and not keep_branch:
        if dry or branch_merged(branch):
            run(["git", "branch", "-D", branch], dry)
        else:
            print(f"  keeping unmerged branch {branch} (not deleting)")


def slot_from_envfile(wt_dir):
    try:
        with open(os.path.join(wt_dir, ".wt-env.json"), encoding="utf-8") as fh:
            return json.load(fh).get("slot")
    except Exception:
        return None


def main() -> int:
    p = argparse.ArgumentParser(add_help=True)
    p.add_argument("story", nargs="?")
    p.add_argument("--slot", type=int)
    p.add_argument("--all", action="store_true")
    p.add_argument("--keep-branch", action="store_true")
    p.add_argument("--root")
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()

    os.chdir(repo_root())
    root = wt_root(a.root)

    if a.all:
        print("== wt_down --all (orphan sweep) ==")
        for t in list_wt_worktrees():
            print(f"-- {t.get('branch')} --")
            teardown_one(t.get("dir"), t.get("branch"), slot_from_envfile(t.get("dir")),
                         keep_branch=True, dry=a.dry_run)  # --all never deletes branches
        # any container with no surviving worktree
        try:
            out = subprocess.run(["docker", "ps", "-a", "--filter", "name=harness-libsql-wt-",
                                  "--format", "{{.Names}}"], capture_output=True, text=True).stdout
        except FileNotFoundError:
            out = ""
        for name in out.split():
            run(["docker", "rm", "-f", name], a.dry_run)
        run(["git", "worktree", "prune"], a.dry_run)
        print("orphan sweep complete")
        return 0

    if a.story:
        wt_dir = os.path.join(root, f"*-{a.story}")
        matches = glob.glob(wt_dir)
        wt_dir = matches[0] if matches else None
        branch = None
        slot = a.slot
        if wt_dir:
            slot = slot if slot is not None else slot_from_envfile(wt_dir)
            for t in list_wt_worktrees():
                if os.path.normpath(t.get("dir", "")) == os.path.normpath(wt_dir):
                    branch = t.get("branch")
        print(f"== wt_down {a.story} (slot {slot}) ==")
        teardown_one(wt_dir, branch, slot, a.keep_branch, a.dry_run)
        return 0

    if a.slot is not None:
        print(f"== wt_down slot {a.slot} ==")
        run(["docker", "rm", "-f", f"harness-libsql-wt-{a.slot}"], a.dry_run)
        run(["git", "worktree", "prune"], a.dry_run)
        return 0

    sys.exit(__doc__)


if __name__ == "__main__":
    sys.exit(main())
