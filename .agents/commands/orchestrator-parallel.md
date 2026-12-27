---
description: Take one PRD end-to-end with PARALLEL stories — isolated worktrees + per-worktree PostgreSQL, fan-out plan+implement, serial fan-in verify+merge+CI, PR marked ready
argument-hint: <PRD-ID | path/to/PRD.md> [--max-parallel N]
---

# Orchestrate a PRD in parallel (isolated worktree + PostgreSQL per story)

**PRD**: $ARGUMENTS

## Mission

Deliver a whole PRD on its epic branch, running several stories **at the same time**
without losing a single quality gate. You are the **orchestrator**: you create the
stories, then run them through isolated sandboxes — one git worktree and one PostgreSQL
container per story — so their plan and implement subagents never share a working tree
or a database. You keep the two things that make the serial run trustworthy: **you verify
every story yourself**, and **CI runs the full suite on every push**.

**The shape — parallel fan-out, serial fan-in:**

```
   plan + implement (expensive, isolated)        verify + merge + CI (cheap, serial)
   ┌─ slot 0: STORY-A  worktree A · PostgreSQL :8100 ─┐
   ├─ slot 1: STORY-B  worktree B · PostgreSQL :8101 ─┤──►  orchestrator verifies ONE at a time,
   ├─ slot 2: STORY-C  worktree C · PostgreSQL :8102 ─┤     merges its branch → epic, regens index,
   └─ slot 3: STORY-D  worktree D · PostgreSQL :8103 ─┘     pushes, reads CI, frees the slot
```

The heavy work (explore, plan, code, targeted tests) happens in parallel in sandboxes.
Everything that protects quality — plan verification, implementation verification, the
merge into the epic, CI — stays **serial and in your hands**. Merges are sequential, so
you still see every integration and still catch errors that cross stories.

**This vs the serial `orchestrator.md`:** use this when the PRD's dependency DAG is *wide*
(several `todo` stories whose `depends_on` are already satisfied — `wt_status.py` tells you).
A PRD that is one long `depends_on` chain gets almost no benefit here; run it serially, and
fix the real cause upstream by slicing stories **vertically** in `create-stories.md` so the
DAG is wider. Parallelism is only ever as wide as the independent stories you feed it.

**Golden Rule — autonomy with one exception**: run start to finish without pausing to report
progress. Stop and ask the user (AskUserQuestion) **only** for a genuine ambiguity the PRD,
the code and a sensible default cannot resolve and where a wrong guess means redoing work.
Everything else: decide, record it, continue.

**Concurrency (`--max-parallel`, default 4).** Each slot costs one worktree, one PostgreSQL
container, one subagent, and burns usage limits in parallel. On an 8-core / 40 GB dev box
4 is comfortable and 6 is the ceiling. **Lower it for GPU/embedder-heavy stories** (e.g.
PRD-024's in-process embedder): several worktrees each loading an embedding model contend
for the single GPU's VRAM — run those stories at `--max-parallel 1–2` or let them land in
their own wave. The everyday `harness-pg-test` on :5433 is never touched; parallel
containers start at :8100 (`--base-port`).

**Model split** (Agent tool `model` param):

| Role | Model | Why |
|------|-------|-----|
| Orchestrator (you) | session model | PRD-wide context; verifies, merges, fixes carried-over errors |
| Plan subagent | `sonnet` | Explores and writes the plan in its worktree; you supply the hard design decisions |
| Plan subagent, escalated | `opus` | Only for a critical story whose Sonnet plan failed its design points twice |
| Implement subagent | `sonnet` | Executes a verified plan in its worktree |

**Context economy**: everything you read stays in your context for the rest of the session,
and now you juggle several stories at once. Read parts, not wholes: grep/offset-limit over
PRDs, plans, reports; core files of a diff, not the whole diff; filtered CI logs. Checkpoint
and restart every few merged stories (3.9).

---

## Phase 0: PREFLIGHT

### 0.1 Resolve the PRD

| Input | Action |
|-------|--------|
| Path to `PRD.md` | Load directly |
| `PRD-NNN` | Resolve to `.agents/PRDs/PRD-NNN-*/PRD.md` |
| Blank | List `.agents/PRDs/`, ask which PRD |

Read the full PRD. Extract `id`, `slug`, `title`, `status`, `base_branch`, `epic_branch`.

| PRD state | Action |
|-----------|--------|
| `status: done` and every story `done` | STOP: "Nothing to orchestrate" |
| Stories exist under `.agents/stories/{PRD-ID}/` | **Resume**: skip Phase 1 except its push + draft PR. Read the brief and its `## Checkpoint`. Continue scheduling from the first stories not `done` |
| No stories | Full run |

### 0.2 Git state + tooling

```bash
git branch --show-current
git status --short
docker ps >/dev/null && echo "docker ok"
git worktree list
```

| State | Action |
|-------|--------|
| Working tree dirty with changes that belong to no story | STOP: "Stash or commit changes first" |
| Epic branch missing | `git checkout {base_branch} && git pull --ff-only && git checkout -b {epic_branch}` |
| Epic branch exists, not current | `git checkout {epic_branch}` |
| Already on epic branch | Proceed |
| `docker` not usable | STOP: this command needs Docker for per-worktree PostgreSQL |

The **main checkout stays on the epic branch for the whole run** and is where YOU merge,
regen the index, and push. Subagents never touch it — each works in its own worktree.

### 0.3 Orphan sweep (crash recovery)

A previous run may have left worktrees or containers behind. Clear them before starting:

```bash
PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_status.py {PRD-ID}   # shows live worktrees + containers
PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_down.py --all         # removes wt/* worktrees + harness-pg-wt-* containers (keeps unmerged branches)
```

`wt_down.py --all` keeps any unmerged branch (nothing is lost); it only clears checkouts and
containers so slots start clean. If a kept branch holds real work from a crashed run, merge or
delete it by hand before scheduling that story again.

### 0.4 Baseline (from CI)

As in the serial command: the latest CI run of `{base_branch}` is the baseline; list its
failures in the brief as **pre-existing** so no subagent "fixes" them, and use them to tell
carried-over errors from old ones.

```bash
gh run list --branch {base_branch} --workflow CI --limit 1 --json databaseId,conclusion,headSha,createdAt
gh run view {id} --log-failed   # only if it did not succeed
```

---

## Phase 1: CREATE STORIES (orchestrator, not a subagent)

Follow `.agents/commands/create-stories.md` phase by phase yourself (you need the PRD-wide
context). **Slice vertically**: a story should be a thin end-to-end behaviour, not one SDLC
layer — that is what makes the DAG wide enough to parallelize. Collect genuine ambiguities
into **one** AskUserQuestion. Amend the PRD where it was wrong; say so in the commit.

Regenerate and validate the board:

```bash
PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/gen_index.py {PRD-ID}   # must print: errors: none
```

Commit the stories + index + PRD amendments (`docs({PRD-ID}): stories + index`), push the epic,
open a **draft** PR so every later push runs CI:

```bash
git push -u origin {epic_branch}
gh pr create --draft --base {base_branch} --head {epic_branch} --title "Epic/{PRD-ID} {PRD title}" --body-file {scratchpad}/pr_body.md
```

Continue to Phase 2 without pausing.

---

## Phase 2: WRITE THE SUBAGENT BRIEF

Write `.agents/PRDs/{PRD-dir}/SUBAGENT_BRIEF.md` (commit as `docs({PRD-ID}): subagent brief`).
It is the serial brief with the **isolation rules** added. Every subagent prompt tells it to
read the brief first, and carries its slot's environment (from `wt_up.py`).

````markdown
# Shared brief for {PRD-ID} subagents (read fully before starting)

You are one subagent in a PARALLEL orchestrated run. Other subagents are working on other
stories at the same time, each in its own worktree. An orchestrator verifies your output,
then merges your branch. Report only what you actually did and saw.

## Your sandbox (from the orchestrator's prompt — never deviate)
- **Work only inside your worktree**, the WT_DIR the orchestrator gives you. Everything you
  read, write and run is under WT_DIR. Never `cd` into the main checkout or another worktree.
- You are on branch **WT_BRANCH**, already checked out in WT_DIR. **Never** switch, create,
  rebase, merge, push, amend or force any branch. Commit on WT_BRANCH, in WT_DIR, only.
- Your database is **your own** PostgreSQL container. Run every test with the env the orchestrator
  gave you: `HARNESS_TEST_DATABASE_URL` and `DATABASE_URL` point at YOUR port.
  Never target another slot's URL or the shared `harness-pg-test` on :5433.
- Run Python with **WT_PYTHON** (the main checkout's venv), with **cwd = WT_DIR**, so you
  import your worktree's code against the shared dependencies. Example targeted run:
  `cd "$WT_DIR" && HARNESS_TEST_DATABASE_URL=$URL DATABASE_URL=$URL PYTHONUTF8=1 "$WT_PYTHON" -m pytest -q -p no:cacheprovider <files>`

## Commands you follow
- PLAN subagent: follow `.agents/commands/plan.md` phase by phase (SCAN SKILLS and UPDATE STORY
  FILE + index included). PLAN ONLY — no app code, no commits. Cite real `file:line` you opened.
  Do not read the whole PRD; read the story, its Technical Notes, and only the PRD sections the
  orchestrator names. Design points in your prompt are binding. Keep the plan under ~12 KB.
- IMPLEMENT subagent: follow `.agents/commands/implement.md` phase by phase.
  - **Do NOT run the full suite** — CI runs it on every push. Run, in ONE pytest call against
    YOUR PostgreSQL: the new/changed test files, the `tests/test_<module>.py` of each module you
    changed, the tests the plan names, and the guard tests that apply (`test_pii_redaction_integration.py`
    when you rename/remove a test; `test_untouched_app.py` when you touch `app/`). Aim under ~10 min.
    Record exact pass/fail/skip counts. In the report write "Full suite: GitHub CI on push (user decision)".
  - Because your DB is your own, you may run pytest freely — but still never start a second
    pytest **inside your own worktree** at the same time (one PostgreSQL server, one writer).
  - Chaos (`--run-chaos`) and e2e (`--run-e2e`) tests restart the PostgreSQL container. They are
    skipped by default; run them only if your story is about them — they restart YOUR container
    only, which is safe, but never point them at :8080.
  - Renaming/removing a pre-existing test: register the old name in `_DELIBERATELY_SUPERSEDED_TESTS`.
- **Always prefix pytest with `PYTHONUTF8=1`** (Spanish Windows locale).

## Commits (implement subagent)
- Stage files explicitly; never `git add -A`/`.`. Never `--no-verify`. Never push (the orchestrator
  pushes after it verifies and merges). End every commit message with exactly: `{trailer}`
- Order: commit code + tests + archived plan + report (`commit: pending`) as
  `<type>({PRD-ID}): {STORY-ID} <summary>`; capture the SHA; then one `chore({PRD-ID}): {STORY-ID}
  report; update status + index` filling the SHA into the report and story frontmatter.

## Regenerating index.md
After any story frontmatter change, from WT_DIR:
`PYTHONIOENCODING=utf-8 "$WT_PYTHON" .agents/scripts/gen_index.py {PRD-ID}`  (must print `errors: none`).

## Code conventions (non-negotiable)
Match surrounding code: comment density, docstrings citing PRD sections/decisions (e.g. "{PRD-ID} D7"),
naming, frozen dataclasses for config, closed vocabularies, errors naming file/node/rule. Every modified
pre-existing assertion gets a comment citing {PRD-ID} and the decision. Do not implement a later story's
work. If the story conflicts with the PRD or the real code, follow the code, document the deviation, tell
the orchestrator. Pre-existing failures (ignore, do not fix): {list from baseline, or "none"}.
{PRD-specific rules}

## What to return (final message, ≤ ~30 lines)
- PLAN: plan path, 3–5 line summary, files to CREATE/UPDATE, one line per AC on how it is covered,
  open risks, and confirmation that the story frontmatter (`plan`, `status: in-progress`) and index were updated.
- IMPLEMENT: the commit SHA(s), files changed, exact targeted test counts, each AC with pass/fail and
  its proving test, deviations, anything left undone. If something failed, say so. Do not report success you did not verify.
````

`{trailer}` is the commit attribution line from the session's instructions; fall back to `implement.md`'s.

---

## Phase 3: PARALLEL STORY LOOP

You run a scheduler. Keep a table of **slots** `0 .. max-parallel-1`, each either free or
holding one story. Keep pulling ready stories into free slots, and as stories finish, verify
and merge them **one at a time**.

### 3.1 Pick the next batch

```bash
PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_status.py {PRD-ID}
```

`ready` = `todo` stories whose every `depends_on` is `done` (merged). Launch ready stories,
**lowest id first**, into free slots, up to `--max-parallel`. A story whose deps are not all
merged is **not** ready — it waits, which is correct: a dependent story must fork from an epic
that already contains its dependencies. If `ready` is empty but slots are busy, wait for a
finish (3.5) before scheduling more. If `ready` is empty and no slot is busy and `todo`
remain, you have a dependency cycle or a `blocked` story — stop and report it.

### 3.2 Launch a slot (per ready story)

For a **critical** story (a plan that is expensive to change later — a consumed contract,
concurrency/idempotency/retries, a data/persisted format, security, or a cross-module design;
`complexity: large` usually is), write the **design points** yourself first: 3–5 bullets with
the key decisions and the edge cases the plan must cover.

Bring the sandbox up, then launch the plan subagent in the background:

```bash
PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_up.py {STORY-ID} --prd {PRD-ID} --slot {N}
```

It prints the slot's env block (WT_DIR, WT_BRANCH, WT_PYTHON, HARNESS_TEST_DATABASE_URL,
DATABASE_URL, WT_CONTAINER, WT_PORT). Launch the plan subagent (Agent tool, `model: sonnet`,
**run in background** so other slots proceed), pasting that env block into its prompt:

```
Read {brief} fully first. You are the PLAN subagent for {STORY-ID} of {PRD-ID}.
Your sandbox (work ONLY here): {env block from wt_up.py}.
Run /plan on .agents/stories/{PRD-dir}/{STORY-file} by following .agents/commands/plan.md,
writing and committing nothing but the plan + the story/index frontmatter, inside WT_DIR.
PRD sections to read: {headings / decision IDs}. Design points (binding): {bullets, or "none"}.
Orchestrator notes: {decisions from earlier stories that affect it, or "none"}.
```

Mark the slot `planning`.

### 3.3 Verify the plan (orchestrator, serial)

When a plan subagent reports, verify before any code is written — **one plan at a time**, even
if several report together. Do not read the whole plan; grep its AC map + task list, read only
the design sections.

- [ ] Plan exists at `{WT_DIR}/.agents/plans/{PRD-dir}/{STORY-ID}-{slug}.plan.md`, under ~12 KB
- [ ] Every story AC maps to a task **and** a test
- [ ] Critical story: each design point is present, with its edge cases
- [ ] Open 2–3 cited `file:line` refs: real, and say what the plan claims
- [ ] No later-story work pulled in; no owned work dropped; agrees with the PRD and earlier decisions
- [ ] In WT_DIR: story frontmatter `status: in-progress` + `plan:`; `gen_index.py` prints `errors: none`;
      `git -C {WT_DIR} status` shows only plan/story/index changes (no code)

Fix small issues by editing the plan; resume the same agent with SendMessage for bigger ones.
If a critical story's plan still misses its design points after one correction round, **escalate**:
relaunch the planner `model: opus`, same prompt, in the same slot; record it (Phase 6).

### 3.4 Implement (per slot, background)

Launch the implement subagent (Agent tool, `model: sonnet`, run in background) in the same slot:

```
Read {brief} fully first. You are the IMPLEMENT subagent for {STORY-ID} of {PRD-ID}.
Your sandbox (work ONLY here): {env block from wt_up.py}.
Run /implement on {plan path inside WT_DIR} by following .agents/commands/implement.md.
Orchestrator notes: {plan corrections you made, traps, or "none"}.
```

Mark the slot `implementing`.

### 3.5 Verify + merge + push (orchestrator, strictly serial)

When an implement subagent reports, do this for **one slot at a time** — never two merges at
once. In the slot's worktree first:

- [ ] `git -C {WT_DIR} log --oneline -3`: the story commit + the chore SHA commit, right messages + trailer
- [ ] `git -C {WT_DIR} show --stat {sha}`: only this story's files; diff any unexpected file before keeping it
- [ ] `git -C {WT_DIR} status --short` clean
- [ ] Story frontmatter `status: done`, `commit`, `report`, archived `plan`; report exists with exact
      targeted-test counts and every AC marked with its proving test (grep, don't read whole)
- [ ] Read the core of the diff (`git -C {WT_DIR} show {sha} -- <2–3 AC-carrying files>`): it implements
      the ACs and the brief's conventions; `--stat` is enough for the rest
- [ ] **Spot-check** one key behaviour with a small script in the scratchpad against the slot's PostgreSQL

If wrong: resume the same agent with SendMessage listing the exact defects, or fix it yourself in
WT_DIR and commit `fix({PRD-ID}): {STORY-ID} <what>`. Only when the story is truly done, **merge it
into the epic from the main checkout**:

```bash
# in the main checkout (on {epic_branch})
git merge --no-ff {WT_BRANCH} -m "merge({PRD-ID}): {STORY-ID} <summary>"
```

- **Clean merge** → continue.
- **Conflict** (two stories touched the same file — e.g. `run_conversation`, a router): you have the
  PRD-wide context, so resolve it here in the fan-in. `git add` the resolved files, `git commit`. If
  conflicts keep happening between "independent" stories, the slicing was not vertical — note it for Phase 6.

Then regenerate the index on the epic and push:

```bash
PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/gen_index.py {PRD-ID}   # errors: none
git add .agents/PRDs/{PRD-dir}/index.md
git commit -m "chore({PRD-ID}): index after {STORY-ID}" || true
git push
```

Tear the slot down and free it:

```bash
PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/wt_down.py {STORY-ID}
```

Then read the CI run that this push (and any earlier ones) triggered (3.6), and pull the next
ready story (3.1) — a merge may have unblocked one.

### 3.6 Read CI

CI runs while other slots work, so it costs no wall-clock time. After a push, read the latest run
when you next verify a slot (or `gh run watch {id} --exit-status` if nothing else is running):

```bash
gh run list --branch {epic_branch} --workflow CI --limit 1 --json databaseId,status,conclusion,headSha
gh run view {id} --log-failed > "{scratchpad}/ci_{id}.log"   # only on failure; never the raw log
grep -E "FAILED|ERROR|assert" "{scratchpad}/ci_{id}.log" | head -60
```

| CI result | Action |
|-----------|--------|
| Success | Continue |
| Failure also in the baseline (0.4) | Pre-existing; do not fix. Rerun once if it is a timing test |
| New failure | A carried-over error; `headSha` tells you which merge introduced it. Fix the cause now (or register new code in a guard with a PRD-citing comment), rerun the affected test files, commit `fix({PRD-ID}): …`, push, read the next run before merging more |
| Passes in CI, fails locally on Windows (or reverse) | Platform difference: fix for both; record in the brief |

A failure that would block a not-yet-launched dependent story is fixed before that story is launched.

### 3.7 Orchestrator decisions

Whenever you resolve a conflict (story vs PRD vs code), correct a story's text, or accept a
deviation, record it where the next agents read it: a line in the affected later stories'
**Technical Notes** (`Orchestrator decision ({STORY-ID}): …`), amend the PRD if it was wrong, append
a general rule to the brief. Commit these yourself (`docs({PRD-ID}): orchestrator notes after {STORY-ID}`,
explicit staging) on the epic before launching the next subagent, so worktrees forked afterward see them.

### 3.8 Failures during the loop

| Failure | Action |
|---------|--------|
| Subagent hit the usage limit mid-work | Resume with SendMessage ("continue from where you stopped") |
| Subagent hit the limit before writing | Relaunch fresh, same prompt, same slot |
| Subagent stopped on "dirty working tree" for its own story's files | Resume it: those files belong to the story |
| A PostgreSQL container died / tests error at fixture setup in one slot | `wt_down.py --slot {N}` then `wt_up.py {STORY-ID} --prd {PRD-ID} --slot {N}`, resume the agent |
| Merge conflict you cannot resolve safely | Keep the branch, mark the story `blocked`, finish the other slots, raise it in Phase 6 |
| A change appears in a worktree that the agent does not claim | Back it up to the scratchpad, diff vs HEAD, then restore; report in Phase 6 |

### 3.9 Checkpoint and restart

Your context grows with every story you verify and merge. After every **3–4 merged stories** (or
sooner if context is past ~half), and only when no slot is mid-merge:

1. Append/replace a `## Checkpoint` (≤ ~15 lines) at the end of the brief: stories merged, slots in
   flight and their stage, last CI run + state, open carried-over errors, critical stories still ahead
   with design points, planner escalations, and Phase 6 items.
2. Let in-flight slots finish and merge (do not abandon running worktrees), then commit the checkpoint
   (`docs({PRD-ID}): orchestrator checkpoint after {STORY-ID}`) and push.
3. Stop and tell the user, in one line, to run `/clear` then `/orchestrator-parallel {PRD-ID}`. Resume
   (0.1) runs the orphan sweep (0.3) and picks up from the checkpoint.

---

## Phase 4: FINAL CI RUN

When every story is `done`, merged and pushed, and every slot is torn down (`wt_status.py` shows no
live worktrees or `wt-*` containers), the CI run of the last commit is the final suite. Wait for it:

```bash
gh run list --branch {epic_branch} --workflow CI --limit 1 --json databaseId,headSha,status
gh run watch {id} --exit-status > "{scratchpad}/ci_watch.log" 2>&1
```

Confirm `headSha` is the epic HEAD. Triage failures against the baseline exactly as the serial command
does: pre-existing → leave; new → fix the cause (or register in a guard); order-dependent → check it
reproduces without this PRD. Fix, rerun affected files, commit with explicit staging, push, read the new
run. Phase 4 ends on a green run (or one whose only failures are pre-existing).

---

## Phase 5: CLOSE, MARK THE PR READY

1. PRD frontmatter `status: done`, board 100%, `gen_index.py` prints `errors: none`. Commit/push if anything changed (read that CI run).
2. `git status` clean; `git log --oneline {base_branch}..{epic_branch}` lists every story + merge; nothing ahead of `origin/{epic_branch}`.
3. Replace the draft body and mark ready: `gh pr edit {number} --body-file {scratchpad}/pr_body.md`, then `gh pr ready {number}`. Body in the user's language: **Summary**; **What's new** grouped by area, naming files; **Out of scope**; **Validation** (final CI run link/counts/duration, each carried-over error fixed with its commit + the merge that introduced it, each pre-existing failure marked); **Known limitations**; the PR attribution line.
4. **Never merge.** The merge to `{base_branch}` is the user's decision (branch protection: PR + one approval).

---

## Phase 6: OUTPUT

```markdown
## {PRD-ID} orchestrated (parallel)

**Epic Branch**: `{epic_branch}` (pushed) · **PR**: {url}
**Stories**: {done}/{total} done · {N} commits · **peak parallelism**: {max slots busy at once} / {--max-parallel}

### Final suite (CI run {url})
{passed} passed, {skipped} skipped, {failed} failed ({duration})
- Carried-over errors fixed: {list with commits + the merge that introduced each, or "none"}
- Pre-existing failures: {list, or "none"}

### Parallelism
- DAG width over the run (ready stories per wave): {e.g. "4, 3, 2, 1"}
- Merge conflicts resolved in fan-in: {list, or "none"} {note if any pair should have been more vertical}

### Orchestrator decisions
{decisions that changed stories or the PRD, one line each}

### Planner
- Critical stories (design points supplied): {list}
- Plans corrected at 3.3: {n}/{total} · Escalated to Opus: {list, or "none"}

### Things to look at
{unexpected worktree changes, kept-unmerged branches, accepted deviations, limitations, or "none"}

### Next step
Review and merge the PR when approved.
```

---

## Rules (all phases)

- **Parallel work, serial gates.** Plan and implement run in parallel in isolated worktrees. Plan
  verification, implementation verification, the merge into the epic, and CI reading are **one story
  at a time**, by you. Never two merges at once.
- **One worktree + one PostgreSQL container + one port per slot.** Subagents never leave their worktree,
  never touch :8080, never push or merge. The main checkout stays on the epic for the whole run.
- A story is **ready** only when all its `depends_on` are merged (`done`). That gating keeps dependent
  stories forking from an epic that already contains their deps — correctness does not rely on timing.
- `--max-parallel` is a cap, not a target; lower it for GPU/embedder-heavy stories. Nobody runs the full
  suite locally — CI runs it on every push.
- Never merge to `{base_branch}`. Stage files explicitly. Never `--no-verify`, amend or force.
- Talk to the user in their language; command files, code and commits stay in English.
- Read partially; checkpoint and restart every 3–4 merged stories (3.9). Always run the orphan sweep (0.3)
  on a fresh start or resume.
