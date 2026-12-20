"""Bring up an isolated sandbox for one story: a git worktree + its own libSQL container.

Usage (from the repo root):
    PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_up.py <STORY-ID> --slot <N> [options]

Options:
    --slot N          parallel slot (0-based). Decides the port and container name. REQUIRED.
    --prd PRD-ID      PRD id; inferred from the story's frontmatter if omitted.
    --epic BRANCH     epic branch to fork the story branch from; default: the story's `epic_branch`.
    --root DIR        where worktrees live; default: env HARNESS_WT_ROOT, else `<repo>/../.harness-worktrees`.
    --base-port P     first host port; default 8100 (leaves 8080 for the everyday `harness-libsql-dev`).
    --image REF       libSQL image; default: the digest-pinned one from tests/conftest.py / README.
    --dry-run         print every git/docker command but run nothing.

What it does (each step safe to repeat):
    1. `git worktree add -b wt/{PRD}/{STORY} <wt_dir> <epic>`  (reuses the branch/worktree if already there);
    2. `docker run -d --name harness-libsql-wt-{slot} -p {base_port+slot}:8080 -e SQLD_NODE=primary <image>`
       (replaces a stale same-named container first), then waits until the server answers;
    3. writes `<wt_dir>/.wt-env.json` and prints the env block the subagent runs with:
       HARNESS_TEST_LIBSQL_URL + DATABASE_URL point at THIS slot's server, so its pytest never
       contends with another slot's. TURSO_AUTH_TOKEN is emptied (local dev server, no auth).

The worktree reuses the primary checkout's `.venv` by absolute path (WT_PYTHON): the repo has no
editable install, so `python -m pytest` run with cwd=<wt_dir> imports the worktree's own code while
the dependencies come from that venv. Nothing is installed per worktree.
"""

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request

import frontmatter

# Digest-pinned libSQL dev image (tests/conftest.py, README "Running Tests").
DEFAULT_IMAGE = ("ghcr.io/tursodatabase/libsql-server@sha256:"
                 "6dd3eb276d9d3604e4a48ac4a999a2e267814732d57d7e94c04ba71482333a67")


def repo_root() -> str:
    out = subprocess.run(["git", "rev-parse", "--show-toplevel"],
                         capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit("errors: not inside a git repository")
    return out.stdout.strip()


def find_story(root: str, story_id: str, prd: str = None):
    import glob
    # Story ids repeat across PRDs (every PRD has a STORY-009), so scope by PRD.
    scope = f"{prd}-*" if prd else "*"
    matches = glob.glob(os.path.join(root, ".agents", "stories", scope, f"{story_id}-*.md"))
    if len(matches) != 1:
        hint = "" if prd else "  (pass --prd PRD-NNN: the id repeats across PRDs)"
        sys.exit(f"errors: cannot resolve {story_id!r} to one story file "
                 f"(matches: {len(matches)}){hint}")
    return matches[0], frontmatter.load(matches[0]).metadata


def venv_python(root: str) -> str:
    win = os.path.join(root, ".venv", "Scripts", "python.exe")
    nix = os.path.join(root, ".venv", "bin", "python")
    return win if os.path.exists(win) else (nix if os.path.exists(nix) else sys.executable)


def run(cmd, dry: bool, check: bool = True):
    print("  $", " ".join(cmd))
    if dry:
        return ""
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.stdout.strip():
        print(r.stdout.strip())
    if r.returncode != 0:
        if check:
            sys.exit(f"errors: command failed ({r.returncode}): {' '.join(cmd)}\n{r.stderr.strip()}")
        print(r.stderr.strip())
    return r.stdout


def branch_exists(name: str) -> bool:
    return subprocess.run(["git", "rev-parse", "--verify", "--quiet", name],
                          capture_output=True).returncode == 0


def wait_ready(url: str, port: int, dry: bool, timeout: int = 40):
    if dry:
        print(f"  (dry-run) would wait for {url} to answer")
        return
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2):
                pass
            try:  # the port is open; confirm the server actually answers HTTP
                urllib.request.urlopen(url, timeout=3)
            except urllib.error.HTTPError:
                pass  # any HTTP status means it is up
            except Exception:
                time.sleep(1)
                continue
            print(f"  libSQL ready at {url}")
            return
        except OSError:
            time.sleep(1)
    sys.exit(f"errors: libSQL container did not become ready at {url} within {timeout}s")


def main() -> int:
    p = argparse.ArgumentParser(add_help=True)
    p.add_argument("story")
    p.add_argument("--slot", type=int, required=True)
    p.add_argument("--prd")
    p.add_argument("--epic")
    p.add_argument("--root")
    p.add_argument("--base-port", type=int, default=8100)
    p.add_argument("--image", default=DEFAULT_IMAGE)
    p.add_argument("--dry-run", action="store_true")
    a = p.parse_args()

    root = repo_root()
    os.chdir(root)
    story_file, meta = find_story(root, a.story, a.prd)
    prd = a.prd or meta.get("prd")
    epic = a.epic or meta.get("epic_branch")
    if not prd or not epic:
        sys.exit(f"errors: could not read prd/epic_branch from {story_file}")

    wt_root = a.root or os.environ.get("HARNESS_WT_ROOT") \
        or os.path.join(os.path.dirname(root), ".harness-worktrees")
    wt_root = os.path.abspath(wt_root)
    wt_dir = os.path.join(wt_root, f"{prd}-{a.story}")
    branch = f"wt/{prd}/{a.story}"
    port = a.base_port + a.slot
    container = f"harness-libsql-wt-{a.slot}"
    url = f"http://127.0.0.1:{port}"
    pyexe = venv_python(root)

    print(f"== wt_up {a.story} (slot {a.slot}) ==")
    if not a.dry_run:
        os.makedirs(wt_root, exist_ok=True)

    # 1. worktree
    if os.path.isdir(wt_dir):
        print(f"  worktree dir exists, reusing: {wt_dir}")
    elif branch_exists(branch):
        run(["git", "worktree", "add", wt_dir, branch], a.dry_run)
    else:
        run(["git", "worktree", "add", "-b", branch, wt_dir, epic], a.dry_run)

    # 2. container (replace any stale same-named one, then run)
    run(["docker", "rm", "-f", container], a.dry_run, check=False)
    run(["docker", "run", "-d", "--name", container, "-p", f"{port}:8080",
         "-e", "SQLD_NODE=primary", a.image], a.dry_run)
    wait_ready(url, port, a.dry_run)

    # 3. env file + printed block
    env = {
        "story": a.story, "prd": prd, "slot": a.slot,
        "WT_DIR": wt_dir, "WT_BRANCH": branch, "WT_PYTHON": pyexe,
        "WT_CONTAINER": container, "WT_PORT": port,
        "HARNESS_TEST_LIBSQL_URL": url, "DATABASE_URL": url, "TURSO_AUTH_TOKEN": "",
    }
    if not a.dry_run:
        with open(os.path.join(wt_dir, ".wt-env.json"), "w", encoding="utf-8", newline="\n") as fh:
            json.dump(env, fh, indent=2)

    print("--- subagent environment (slot %d) ---" % a.slot)
    print(f"WT_DIR     = {wt_dir}")
    print(f"WT_BRANCH  = {branch}  (forked from {epic}; commit here, never switch branches)")
    print(f"WT_PYTHON  = {pyexe}")
    print(f"HARNESS_TEST_LIBSQL_URL = {url}")
    print(f"DATABASE_URL            = {url}")
    print("TURSO_AUTH_TOKEN        = (empty)")
    print(f"WT_CONTAINER = {container}   WT_PORT = {port}")
    print("pytest prefix (run with cwd = WT_DIR):")
    print(f'  cd "{wt_dir}" && HARNESS_TEST_LIBSQL_URL={url} DATABASE_URL={url} TURSO_AUTH_TOKEN= '
          f'PYTHONUTF8=1 "{pyexe}" -m pytest -q -p no:cacheprovider <targeted test files>')
    return 0


if __name__ == "__main__":
    sys.exit(main())
