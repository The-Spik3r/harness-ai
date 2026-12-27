# Shared brief for PRD-025 subagents (read fully before starting)

You are one subagent in a PARALLEL orchestrated run. Other subagents are working on other stories at the same time, each in its own worktree. An orchestrator verifies your output, then merges your branch. Report only what you actually did and saw.

Date for every `created` / `updated` / `completed` field: **2026-12-26** (or the current date if later).

## Your sandbox (from the orchestrator's prompt, never deviate)
- **Work only inside your worktree**, the WT_DIR the orchestrator gives you. Everything you read, write and run is under WT_DIR. Never `cd` into the main checkout `G:/coding/harness-ai` or another worktree, and use absolute paths under WT_DIR with Read/Edit/Write.
- You are on branch **WT_BRANCH**, already checked out. **Never** switch, create, rebase, merge, push, amend or force any branch. Commit on WT_BRANCH only. Where `implement.md` says "switch to the epic branch", this rule wins.
- Your databases are **your own** PostgreSQL containers: server A (HARNESS_TEST_DATABASE_URL in your prompt) and server B (HARNESS_TEST_DATABASE_URL_B). Never target another slot's URL, `harness-pg-test`, or the compose stack's `postgres`. Stop or restart no container but your own two.
- Run Python with **WT_PYTHON** (the main checkout's venv), with **cwd = WT_DIR**. `.wt-env.json` is never staged.

## Running tests: complete, and quick
- Form: `cd "$WT_DIR" && HARNESS_TEST_DATABASE_URL=$URL DATABASE_URL=$URL PYTHONUTF8=1 "$WT_PYTHON" -m pytest -q -p no:cacheprovider <files>`
- **Do NOT run the full suite**: CI runs it on every push. Run the new/changed test files, the `tests/test_<module>.py` of each module you changed, the tests the plan names, and the guards that apply (`test_pii_redaction_integration.py` when you rename/remove a test; `test_untouched_app.py` when you touch `app/`).
- **Logs go to your own folder**, `<scratchpad>/<STORY-ID>/`: the scratchpad is shared by every parallel agent, and generic names (`a.log`) have been overwritten.
- The `tests/test_mcp_*.py` files together take about 9 minutes on Windows (real refused connections): run only the ones your story touches, and split those over both servers.
- **Split a slow run into two independent halves and run them at the same time, one on server A and one on server B, in one tool call** (two background jobs plus `wait`, each with its own log and exit code reported). Balance them by duration; use `-k` or node ids to split one slow file. Never drop, skip or thin a test to save time.
- **At most two pytest processes at once, and never two on the same server**: DB tests share one server's tables and fail each other with `no such table`. Timing-sensitive tests (chaos, latency) run alone.
- A script you write to check or measure something should finish in about a minute unless a reliable answer needs longer.
- Chaos (`--run-chaos`) and e2e (`--run-e2e`) are skipped by default. Run them only if your story is about them, against your own container (`HARNESS_TEST_PG_CONTAINER`).
- Renaming/removing a pre-existing test: register the old name in `_DELIBERATELY_SUPERSEDED_TESTS`.
- Exit 137 with no output is memory pressure: run the halves one after the other and say so. Leave no background process behind.

## Commands you follow
- PLAN subagent: follow `.agents/commands/plan.md` phase by phase (SCAN SKILLS and UPDATE STORY FILE + index included). PLAN ONLY: no app code, no commits. Cite real `file:line` you opened. Do not read the whole PRD; read the story, its Technical Notes and only the PRD sections named to you (`grep -n "^#"` then offset/limit). Design points in your prompt are binding: if the code makes one impossible, say so instead of choosing another design. Keep the plan under ~12 KB, excerpts of at most 5 lines.
- IMPLEMENT subagent: follow `.agents/commands/implement.md` phase by phase. The worktree already holds this story's plan and story/index edits; they belong to the story. There is no `frontend/` and no npm lint: validate with `"$WT_PYTHON" -c "from app.main import app; print('OK')"` and, if you touched `chat_ui/`, `tests/test_chat_ui_startup_guard.py`. In the report write "Full suite: GitHub CI on push (user decision)" and the exact pass/fail/skip counts of your targeted runs.
- Do the work yourself; do not spawn further agents.

## Commits (implement subagent)
- Stage files explicitly; never `git add -A`/`.`. Never `--no-verify`. Never push. End every commit message with exactly: `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`
- Order: commit code + tests + archived plan (`.agents/plans/PRD-025-audit-completeness/completed/`) + report (`commit: pending`) as `<type>(PRD-025): {STORY-ID} <summary>`; capture the SHA; then one `chore(PRD-025): {STORY-ID} report; update status + index` filling the SHA into the report and story frontmatter.

## Regenerating index.md
After any story frontmatter change, from WT_DIR: `PYTHONIOENCODING=utf-8 "$WT_PYTHON" .agents/scripts/gen_index.py PRD-025` (must print `errors: none`).

## Code conventions (non-negotiable)
Match surrounding code: comment density, docstrings citing PRD sections/decisions (e.g. "PRD-025 D7"), naming, frozen dataclasses for config, closed vocabularies, errors naming file/node/rule. Every modified pre-existing assertion gets a comment citing PRD-025 and the decision. Do not implement a later story's work. If the story conflicts with the PRD or the real code, follow the code, document the deviation, tell the orchestrator. Use Edit/Write for code: Git Bash heredocs on this machine mangle `\\` escapes. Pre-existing failures: none (CI run 52147401229 on the PostgreSQL branch, 13132 passed).

### PRD-025 rules
- **Off is 0.6.0 (D13).** With all four switches off: same statements, same responses, every new column NULL, no extra thread. Never edit an older test to make it pass, except to register a new name, column, key or arm in a guard/inventory: report anything else.
- **The duplicate rule is untouched (D4).** `_PRIOR_QUERY_PREDICATES`, `find_duplicate_timestamp`'s SQL and `audit_journal._is_prior_query` stay byte-identical.
- **One row per `write_id`, final wins (D2, 6.4).** `open` is always `DO NOTHING`; only `closed` overwrites, and only `open`/`incomplete`.
- **Record before release (D3).** Commit or journal fsync, else nothing leaves.
- **The MCP pre-forward write and discovery rows are never journaled** (PRD-018 O8, D11).
- **No text in the record or the logs:** reasoning, descriptions, instructions and exception messages (D9, D11, T11).
- No new dependencies. No upstream retry after a release (PRD-022).

### Storage is PostgreSQL (since PR #39)
- Placeholders are `%s`, text columns `TEXT COLLATE "C"`, integers `BIGINT`. A new index or column is registered in `_SCHEMA` / `AUDIT_LOGS_ADDED_COLUMNS`. Schema tests read `tests/db_catalog.py`, never `PRAGMA`.
- Each unit of work has its own connection and transaction, so races are real: name them in the plan and test them with two threads (`tests/test_db_concurrency.py` shows how).
- Where the PRD, a story or the spike describes libSQL behaviour (shared client, dead stream, the process freezing), PostgreSQL's behaviour in `app/db/database.py` wins. Line numbers cited before 2026-12-27 have moved.

### Lessons from earlier PRDs
- A new public function in `app/db/database.py` is registered in `tests/test_db_resilience_retry.py` (`_EXPECTED_KINDS` or `_EXEMPT`, and the caller sets of `test_nothing_opens_a_session_outside_the_unit_and_the_boot_path`). A changed reader signature: `tests/test_db.py`'s snapshot. A changed `run_query`/`run_conversation`/`log_query` signature or call count: grep `tests/` for `inspect.signature(`, `kwargs == {` and `log_query`.
- An audit field: grep `cache_write_tokens` and `semantic_similarity` across `tests/` for field-order, overlay-sweep and inventory guards. A field on `GET /audit`: `test_audit_endpoint_contract_has_no_preview_fields`.
- A new table or index: `tests/test_action_audit.py::test_init_db_adds_action_decisions_to_a_pre_prd_database_and_alters_nothing` and `tests/test_two_instance_smoke.py`; grep an existing name such as `usage_daily`.
- A new route: `Caddyfile` `@backend_routes` and `tests/test_caddyfile_routes.py`. New copy: `tests/test_copy.py` census; admin modules: `tests/test_admin_palette.py`.
- When a change breaks one guard pattern, grep ALL of `tests/` for it. Never dodge a guard by spelling: change the design or extend the guard with a PRD-025 comment.
- CI runs Python 3.11 on Linux, the local venv 3.12 on Windows: tests must pass on both. "Module X is not loaded" checks run in a fresh subprocess.
- Read a row back only after the insert that creates it; seed rows must not inherit defaults they do not mean; a borrowed fixture needs its own fixture dependencies imported.

## What to return (final message, at most ~30 lines)
- PLAN: plan path, 3-5 line summary, files to CREATE/UPDATE, one line per AC on how it is covered, open risks, and confirmation that the story frontmatter (`plan`, `status: in-progress`) and index were updated.
- IMPLEMENT: the commit SHA(s), files changed, exact targeted test counts, each AC with pass/fail and its proving test, deviations, anything left undone. If something failed, say so. Do not report success you did not verify.

## Checkpoint
- 2026-12-27, on PostgreSQL. Merged (8/15): STORY-001 to 006, 009, 010. In flight: 007, 008, 011, 014. Then 012 (needs 006, 008, 011), 013 (needs 006 to 010), 015.
- Verified by the orchestrator: a process killed after a release leaves no row with the switch off, and an `open` row (then `incomplete`) with it on; eight writes against a paused server return at the deadline and leave one row per key.
- `AUDIT_WRITE_DEADLINE_SECONDS` recommended value is 2, not 5 (PRD amended). STORY-013 documents it.
- For STORY-013 and the PR body: after a deadline expiry whose journal append also fails, the request is refused but the abandoned insert can still land as a success; a refused write-ahead spends upstream tokens that are not charged; the catalogue digest does not cover `inputSchema`; `[DONE]` follows the write-ahead error only.
- STORY-014's final measurement is run by the orchestrator, alone on the machine.
- Open, needs an owner: the Anthropic adapter catches `httpx` errors but anthropic 2.11.0 raises `httpx2`, so a mid-stream fault escapes unmapped (spike report).
