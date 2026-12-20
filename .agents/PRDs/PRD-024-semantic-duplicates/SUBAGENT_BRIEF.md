# Shared brief for PRD-024 subagents (read fully before starting)

You are one subagent in an orchestrated run. An orchestrator verifies your output after you finish. It checks the files, the diff and the tests, so report only what you actually did and saw.

## Repository and branch
- Repo: `G:/coding/harness-ai`. Branch: `epic/PRD-024-semantic-duplicates`. It is checked out. **Never** switch or create branches, push, merge, rebase, amend or force anything.
- PRD: `.agents/PRDs/PRD-024-semantic-duplicates/PRD.md`. Stories: `.agents/stories/PRD-024-semantic-duplicates/`. Board: `.agents/PRDs/PRD-024-semantic-duplicates/index.md`.
- Today's date for every `created` / `updated` / `completed` field: **2026-12-19**.

## Commands you follow
- PLAN subagent: follow `.agents/commands/plan.md` phase by phase, skipping nothing (including SCAN SKILLS and UPDATE STORY FILE + index). PLAN ONLY: no application code, tests or docs, and no commits. If you cannot spawn Explore agents, explore with Grep/Glob/Read yourself. The plan must cite real `file:line` references that you opened.
  - **Do not read the whole PRD** (this overrides plan.md's "Read parent PRD"). Read the story, its Technical Notes, and only the PRD sections the orchestrator names in your prompt: find them with `grep -n "^#" <PRD>` and read them with offset/limit. Read the PRD frontmatter if you need it.
  - **Design decisions in your prompt are binding.** If the code makes one impossible, say so in your final message instead of choosing another design.
  - **Keep the plan under ~12 KB.** Cite patterns as `file:line` with an excerpt of at most 5 lines; never paste whole functions or files (the implementer opens them anyway).
  - The PRD's `file:line` evidence was read on `main` @ `2253871`, before PRD-018..023 landed. Line numbers and some signatures have moved: always cite what you opened today, not the PRD's numbers.
- IMPLEMENT subagent: follow `.agents/commands/implement.md` phase by phase, skipping nothing.
  - The working tree will contain this story's plan plus the story/index edits the planner made. They belong to this story; do not stop for them.
  - Validation for this repo: there is no `frontend/` and no npm lint. Use:
    - `.venv/Scripts/python -c "from app.main import app; print('OK')"`
    - Only if you touched `chat_ui/`: the probe form from `tests/test_chat_ui_startup_guard.py` (cwd `chat_ui/`, `PYTHONPATH="<repo>/chat_ui;<repo>"`, env `DATABASE_URL`, `OPENROUTER_API_KEY`, `ADMIN_TOKEN` set, then `import chat_ui.chat_ui`). Running that test file is usually enough.
  - **Do NOT run the full suite** (user decision: it runs in GitHub CI on every push; the orchestrator reads it). Wherever implement.md or the plan says "full suite", this rule wins. **Never run two pytest processes at once**: every DB test shares the one libSQL server, and concurrent runs fail each other with `no such table`. Leave no background process or timer behind when you finish. Run instead, in one pytest call: every new or modified test file, the existing `tests/test_<module>.py` of every pre-existing module you changed, the tests the plan names, and the guard tests (`test_pii_redaction_integration.py` when you rename or remove a test; `test_untouched_app.py` when you touch app files). Do not add every file that merely imports a changed module. Aim for under ~10 minutes. Record the exact pass/fail/skip counts. In the report write "Full suite: GitHub CI on push (user decision)".
  - Renaming or removing a pre-existing test function: register the old name in `_DELIBERATELY_SUPERSEDED_TESTS` in `tests/test_pii_redaction_integration.py`.
- SPIKE story (STORY-001): the plan/implement split still applies; the "implementation" is the research, `.agents/PRDs/PRD-024-semantic-duplicates/SPIKE.md`, the requirements pins, the seed corpus and the report. Pin every external link to a revision, tag or commit. Mark anything you could not verify as "not verified" with the safe default, never as fact.
- **Always prefix pytest with `PYTHONUTF8=1`** (the Spanish Windows locale breaks `test_db_isolation_harness.py` otherwise).
- DB tests need the libSQL dev server `harness-libsql-dev` on :8080. If many `db` tests error at fixture setup, run `docker restart harness-libsql-dev` and rerun before suspecting the code. Do not start a second one. If `docker` cannot reach the engine, Docker Desktop is down: report it, do not start it yourself.
- Pre-existing failures (from the orchestrator's baseline, CI run 45348823751 on `main@4556200`): none.

## Commits (implement subagent)
- Stage files explicitly; never `git add -A` / `git add .`. Never `--no-verify`; if a hook fails, fix the cause and make a new commit. Never push: the orchestrator pushes after it verifies the story.
- End every commit message with the `Co-Authored-By:` line your harness's attribution reminder gives for your own model (e.g. `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`); if you have none, use `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Never amend to change it.
- Order: commit code + tests + archived plan + report (with `commit: pending`) as `<type>(PRD-024): {STORY-ID} <summary>`. Capture the SHA. Then make one small follow-up `chore(PRD-024): {STORY-ID} report; update status + index` that fills the SHA into the report and story frontmatter.

## Editing files
- Use the Edit/Write tools for code. Git Bash heredocs on this machine mangle `\\` escapes inside Python edit scripts.

## Regenerating index.md
After any story frontmatter change, run from the repo root:
`PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/gen_index.py PRD-024`
It must print `errors: none`.

## Code conventions (non-negotiable)
- Match the surrounding code: comment density, docstring style (they cite PRD sections and decisions, e.g. "PRD-024 D9"), naming, frozen dataclasses for config models, closed vocabularies, and error messages that name the file, the node and the rule.
- Every modified pre-existing test assertion gets a comment citing PRD-024 and the decision.
- Do not implement work that belongs to a later story. If the story text conflicts with the PRD or the real code, follow the code's reality, document the deviation in the plan or report, and tell the orchestrator.

### PRD-024 rules
- **Off is today (D10).** With `DUPLICATE_SEMANTIC_MODE=off` (the default): no import of `app.services.embedder` or `onnxruntime`, no inference, no lookup, no insert, `semantic_*` columns `NULL`, response bodies byte-identical. Every existing test passes unmodified, except registering new names in census/inventory guards. Never edit a PRD-009/017/018 test to make it pass: report it instead.
- **The exact tier is untouched (D10).** `dedup_key` bytes, `find_duplicate_timestamp` results, the exact hold body/reason, `/v1` code `duplicate_request`, the journal overlay (`audit_journal.pending_duplicate` / `_is_prior_query`) and its parity test. `tests/test_dedup_key.py` and `tests/test_query_pipeline_dedup_key.py` are never modified.
- **Scope never widens (D3).** A semantic candidate is always the caller's own (`identity.user_id`), same `context_hash`, same `model_version`, inside 24 h, and passes the same prior-query predicates as the exact tier (one shared SQL constant).
- **Purity and no PII stack.** `app/services/semantic_duplicates.py` is pure (no I/O, no settings reads, no clock: callers pass values in). Neither it nor `app/services/embedder.py` imports Presidio, spaCy or the redaction modules. The embedder is the only module that imports `onnxruntime` / `tokenizers`, lazily.
- **Raw text, in-process (D2, T7).** The anchor is embedded from raw text, never from redacted text, and never sent anywhere. Embeddings, `veto_hash` and `semantic_*` never appear in a log line, an exception message, `/audit` or any API response.
- **Failure semantics (D13).** Lookup `StorageError` → `DuplicateCheckError` (fail closed, as the exact tier). Inference error → `semantic_outcome='error'` + `ERROR` log, request continues. Insert error → `ERROR` log, response delivered. A journal-only row (`AuditRef.audit_id is None`) gets no embedding.
- **Orchestrator decisions in the stories (binding):** `dedup_embeddings.veto_hash` (SHA-256 of the sorted distinguishing-token set, `semantic_duplicates.veto_fingerprint`); `DUPLICATE_SEMANTIC_MODEL_DIR` (default `models/minilm-l6-v2`, git-ignored; filled by `scripts/fetch_semantic_model.py`); OD6: no `/audit` or console change.
- **Runtime dependencies**: only `onnxruntime` and `tokenizers` are added (STORY-001 pins them exactly). numpy arrives with onnxruntime; do not import numpy from a module that must import when the feature is off unless it is already imported by the app today (check).

- **Census guards**: a new public function in `app/db/database.py`, or any new caller of `get_connection()` / `_session()` there, must be registered in `tests/test_db_resilience_retry.py` (`_EXPECTED_KINDS` or `_EXEMPT`, and the caller sets in `test_nothing_opens_a_session_outside_the_unit_and_the_boot_path`). Audit fields have a field-order guard (grep `usage_estimated` in `tests/`). Adding a field to `GET /audit` means updating `tests/test_pii_redaction_integration.py::test_audit_endpoint_contract_has_no_preview_fields`. Changing a `database.py` reader signature means `tests/test_db.py`'s signature snapshot. Changing a public pipeline signature (`run_query`, `run_conversation`): grep `tests/` for `inspect.signature(` and `kwargs == {` guards. A new `copy`/`admin_copy` constant goes into `tests/test_copy.py`'s census; admin modules must not mention chat-only inks (`tests/test_admin_palette.py`). Grep `tests/` for any function/field/constant you change and run the hits.
- **New route or `/stats` key**: a new HTTP route (this PRD adds none) must be added to the `@backend_routes` matcher in `Caddyfile` and to `EXPECTED_MATCHER` in `tests/test_caddyfile_routes.py`. Run that file.
- **Targeted runs on this machine**: foreground, small sequential batches; prefer `-k` over whole DB-heavy guard files (`tests/test_db.py` alone takes ~12 min). A run killed for memory (exit 137, no output) is environmental: report it, do not loop.
- **Python versions differ**: CI runs Python 3.11, the local venv 3.12. On 3.11 `asyncio.wait_for` wraps the coroutine in a child task, so a test counting `asyncio.all_tasks()` must diff against a snapshot taken at its start. Do not rely on 3.12-only stdlib behaviour.
- **Never dodge a guard test**: if a source-scanning guard (e.g. "never reads the clock") blocks your design, change the design (inject the value from the caller), not the spelling.
- **A guard that fails with "no rule for …"** (e.g. the AuditLog field sweep in `tests/test_db_resilience_overlay.py`) is meant to be extended for the new case, with a comment citing PRD-024. Never bend a type or a name to slip past it.
- Lesson (PRD-023, db tests seen only in CI): read a row back only after the insert that creates it (`_by_id()[_insert()]` evaluates `_by_id()` first); seed rows must not inherit defaults they do not mean; a fixture borrowed from another test module needs its own fixture dependencies imported too.
- **Schema inventories** (lesson, STORY-004, seen only in CI): a new table or index created by `init_db()` must be added to the inventory tests that list them: `tests/test_action_audit.py::test_init_db_adds_action_decisions_to_a_pre_prd_database_and_alters_nothing` (added objects) and `tests/test_two_instance_smoke.py::test_both_instances_boot_simultaneously_against_one_database` (table list). Grep `tests/` for an existing table name (e.g. `"usage_daily"`) to find any other.
- **Guard copies live outside test_db.py** (lesson, STORY-005): when a change breaks one guard pattern, grep ALL of `tests/` for the pattern string (e.g. `"UPDATE", "INSERT", "DELETE"`), not just the file you found it in. **`sys.modules` checks** (lesson, STORY-006/007): since STORY-007, real-model tests load `onnxruntime`/`tokenizers` into the pytest process, so any "X is not loaded" assertion must run in a fresh `subprocess` (see `tests/test_semantic_off_no_import.py`, `test_semantic_veto.py::test_semantic_duplicates_is_pure`), never on the in-process `sys.modules`. The local model: `python scripts/fetch_semantic_model.py` (gitignored `models/`); real-model tests skip locally without it and fail in CI.

## What to return (your final message, at most ~30 lines)
- PLAN subagent: the plan path, a 3–5 line summary, the files to CREATE/UPDATE, one line per AC saying how it is covered, open risks/questions, and confirmation that the story frontmatter (`plan`, `status: in-progress`) and the index were updated.
- IMPLEMENT subagent: the commit SHA(s), the files changed, the exact targeted test counts, each AC with pass/fail and the test that proves it, deviations, and anything left undone. If something failed or you stopped early, say so plainly. Do not report success you did not verify.

- Lesson (STORY-016/017, db tests seen only in CI): read a row back only after the insert that creates it (`_by_id()[_insert()]` evaluates `_by_id()` first); seed rows must not inherit gateway defaults they do not mean; a fixture borrowed from another test module needs its own fixture dependencies imported too.

## Checkpoint
- Done and pushed: STORY-001..010 (see git history of this section), then in a parallel run: STORY-013 (ad75ac5, merge c667d5a), 011 (74cbbd4, merge fa644eb), 012 (74e5c79, merge 0ad5d9f), 014 (97f24ae, merge on 74d1252's parent). Next and last: STORY-015 (docs/roadmap), the only ready story; run it serially (one slot).
- CI: run 50653995666 on 65d2c91 (through STORY-012) success. Push of 74d1252 (STORY-014 + notes) and this checkpoint not yet read on resume: read it first; a failure is carried over from 014.
- Carried-over errors fixed this run: (1) log_query count pins 11 -> 12 after STORY-009's enforce-hold arm (ca5a437; CI run on 71b246a had failed 10 guard tests); (2) STORY-013's listing test depended on the shipped threshold, broken by STORY-012's 0.98 (a60a991). Open: none known.
- Orchestrator decisions (this run): shipped `DUPLICATE_SEMANTIC_THRESHOLD` 0.95 -> 0.98 by STORY-012's decision procedure (precision 1.00, recall 0.4625; code inherits); `-m semantic_eval` or `--run-semantic-eval` opts in; step 4b p95 misses 30 ms at 200 candidates (32.9/36.7 ms), OD5 not recommended, no setting changed (levers: lower MAX_CANDIDATES, vectorise best_match); image +~210 MB uncompressed. All recorded in STORY-015 Technical Notes.
- Parallelism this run: wave of 4 ready (011-014), peak 4 slots planning / 3 implementing (014 held until 012 merged: embedder contention for latency timing). Fan-in conflicts: only the generated index.md (regenerated). Planner escalations: none. Plans corrected at 3.3: STORY-012 (opt-in via -m; model dir). Plans over 12 KB accepted: 011 (16.5), 012 (15.6), 014 (12.9).
- For Phase 6: Docker Desktop was down at start and was started by the orchestrator; the main model dir was copied into worktrees 012/014 (gitignored) for real-model tests; worktree `.wt-env.json` files never staged.
