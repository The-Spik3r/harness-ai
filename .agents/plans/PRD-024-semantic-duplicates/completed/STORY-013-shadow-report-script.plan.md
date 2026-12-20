---
story: STORY-013
prd: PRD-024
slug: shadow-report-script
title: "scripts/semantic_shadow_report.py: would-be holds with both previews, for labelling"
type: NEW_CAPABILITY
complexity: small
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: semantic shadow report

## Summary

A CLI that lists, per request, what the semantic tier recorded as `shadow` or `vetoed`, with the row's and the matched row's `prompt_preview`, the stored similarity, the outcome and "would hold at T". It reads through the app's DB layer via one new READ reader in `app/db/database.py` (a single SELECT, self-join on `semantic_match_id`), re-tests the stored similarity against `--threshold` (default: `settings.semantic_threshold(row.profile)`), and renders text or CSV. Requests are counted once (see Design).

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-013-shadow-report-script.md`
- PRD sections used: Section 4 (Evaluation and operations, F7), user story 4 (Section 5), 6.5 (audit columns), 9.4 (config)
- Systems affected: `app/db/database.py` (one reader), `scripts/`, census guard tests. No pipeline, schema or API change.

## Design Decisions

- **Profile source (settled).** `audit_logs.profile` exists: `app/db/models.py:29` (CREATE TABLE) and `models.py:106-113` (PRD-012 D9: "the profile that ran ... after default resolution"; NULL only for rows written before PRD-012 or before a profile exists). Step 4b rows run after profile resolution, so every `shadow`/`vetoed` row has it (`ingress` at `models.py:119` is the door, not the policy key; do not use it). Threshold per row = `settings.semantic_threshold(profile)` (`app/config.py:1170`, code override else base). A NULL profile falls back to the base threshold (`semantic_threshold("")`). `--threshold X` overrides every row.
- **No double counting (STORY-008 decision).** A fallback chain writes one row per attempt (shared `request_id`, `attempt`: `models.py:49-50`) and all carry the same `semantic_*` values. The reader returns one row per request: keep a row only when its `id` is `MAX(id)` among that `request_id`'s rows that match the outcome filter (correlated subquery over `x.request_id = a.request_id AND x.semantic_outcome IN ('shadow','vetoed')`; no `since`/`until` in the subquery, so a request straddling the boundary is still counted once). `request_id IS NULL` rows (direct calls, pre-PRD-022) are each their own request. The kept row is the final attempt, which is the one whose `prompt_preview` the admin labels.
- **Rows selected.** Only `semantic_outcome IN ('shadow','vetoed')`. `below` rows (STORY-008 also gives them id/similarity) are out of scope by AC; so lowering `--threshold` below what ran cannot surface new rows: document this in `--help` ("re-tests rows the tier already flagged at the configured threshold; raising is exact, lowering is bounded").
- **Would hold.** `outcome == 'shadow' and similarity >= threshold` (`>=` mirrors `semantic_duplicates.py:267`; the stored similarity is rounded to 4 places, the pipeline compared unrounded: note the edge in `--help`). `vetoed` is never "would hold" at any threshold (AC3). A row whose similarity is NULL is shown with `would_hold=no` and counted in the footer, never a crash.
- **Enforce rows.** `blocked` rows are not selected (AC lists shadow/vetoed only); mention in the module docstring.
- **Matched row gone.** `LEFT JOIN`: if `semantic_match_id` has no audit row, the previous preview prints as empty. Previews are already the redacted `prompt_preview` text; embeddings/`veto_hash` are never read (do not `SELECT *`).
- **Window.** `--since`/`--until` are ISO-8601 (`Z` or date-only), compared as text against `timestamp` (stored `...Z` strings, as `find_duplicate_timestamp` does). `since` inclusive, `until` exclusive; both optional. Invalid value: argparse error (exit 2) naming the flag and an example.
- **Exit codes.** `0` ok (even with zero rows, prints "no rows"); `1` database unreachable: catch `StorageError` (`app/db/errors.py`) and print one stderr line naming `DATABASE_URL` and the cause class, no traceback; `2` bad arguments.

## Skills In Use

None (`.agents/skills/` holds only `frontend-design`, not relevant).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Script shape | `scripts/measure_history_latency.py:66-100` | env bootstrap before the first `app.` import (`DATABASE_URL` from `--database-url`/`HARNESS_TEST_LIBSQL_URL`, `OPENROUTER_API_KEY`/`ADMIN_TOKEN` setdefault), then imports with `# noqa: E402`; do not tidy them upward |
| CLI | `scripts/measure_history_latency.py:748-794` | `_build_parser()`, `main(argv) -> int`, `sys.exit(main())`; docstring with Usage block |
| Reader | `app/db/database.py:2080-2092` (`list_audit_logs`) | `_op(conn)` closure + `_unit_of_work("<name>", StatementKind.READ, _op)`, fixed SQL text, bound params only |
| Row access | `app/db/database.py:1955-1975` | `row["col"]` mapping access |
| Threshold | `app/config.py:1170-1174` | per-profile threshold |
| Tests | `tests/test_semantic_storage.py:41-56` | `_audit(**fields)` helper over `insert_audit_log(AuditLog(...))`, fixed timestamps |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/db/database.py` | UPDATE | add `list_semantic_shadow_rows(since, until)` (READ unit), next to `find_semantic_candidates` (~l.1852). Returns a frozen dataclass/list of mappings: `audit_id, timestamp, user_id, profile, outcome, similarity, match_id, prompt_preview, match_preview`. Order `timestamp, id` |
| `app/db/models.py` | UPDATE (optional) | frozen `SemanticShadowRow` dataclass if a dataclass is preferred over dicts (mirror `SemanticCandidate`, `models.py:~700`) |
| `scripts/semantic_shadow_report.py` | CREATE | CLI; pure `_would_hold(row, threshold)` and `_render_*` helpers, `main(argv)` |
| `tests/test_semantic_shadow_report.py` | CREATE | see tasks |
| `tests/test_db_resilience_retry.py` | UPDATE | `_EXPECTED_KINDS["list_semantic_shadow_rows"] = K.READ` (comment: PRD-024 STORY-013), count `47 -> 48` at l.738 and its comment list (l.733-737) |
| `.agents/stories/.../STORY-013-...md`, `index.md` | UPDATE | frontmatter + regenerated index |

Check `tests/test_db.py`'s signature snapshot and grep `tests/` for `find_semantic_candidates` / `"insert_dedup_embedding"` to find any other census listing the new function (e.g. `test_db_resilience_*`); extend each with a PRD-024 comment. The reader uses `_unit_of_work` only, so the `_session()`/`get_connection()` caller sets are unaffected.

## Tasks

### Task 1: the reader
- **File**: `app/db/database.py`. SQL: `SELECT a.id, a.timestamp, a.user_id, a.profile, a.semantic_outcome, a.semantic_similarity, a.semantic_match_id, a.prompt_preview, m.prompt_preview AS match_preview FROM audit_logs a LEFT JOIN audit_logs m ON m.id = a.semantic_match_id WHERE a.semantic_outcome IN ('shadow','vetoed') [AND a.timestamp >= ?] [AND a.timestamp < ?] AND (a.request_id IS NULL OR a.id = (SELECT MAX(x.id) FROM audit_logs x WHERE x.request_id = a.request_id AND x.semantic_outcome IN ('shadow','vetoed'))) ORDER BY a.timestamp, a.id`. Clause fragments are fixed literals; values bound (as `_audit_filter`, `database.py:2034`).
- **Validate**: `... pytest tests/test_db_resilience_retry.py -k "public_functions or every_public_function"`

### Task 2: the script
- **File**: `scripts/semantic_shadow_report.py`. Flags: `--since`, `--until`, `--threshold` (float in (0,1], same rule/message style as `config.py:788-796`), `--csv`, `--out PATH`, `--database-url`. Columns (text and CSV identical): `audit_id, timestamp, user, profile, outcome, similarity, threshold, would_hold, match_id, prompt_preview, match_preview`. Text: one line per row, previews single-line (collapse whitespace) and truncated for the terminal only (CSV keeps the full stored preview); footer `N requests, K would hold at <T>, V vetoed`. CSV via `csv.writer` (quotes/newlines safe); `--out` opens UTF-8 `newline=""`.
- **Mirror**: `scripts/measure_history_latency.py:66-100, 748-794`.

### Task 3: tests (`tests/test_semantic_shadow_report.py`, `temp_db`, import the script with `importlib`/`runpy` after env is set by conftest, call `main([...])`, use `capsys`)
- Rows seeded via `insert_audit_log`; the chain row uses `request_id`/`attempt`.
- Reader tests may live here too (`database.list_semantic_shadow_rows`).

## End-to-End Tests

- [ ] `main(["--since", ...])` over seeded rows prints the expected lines against a real libSQL (no `TestClient`: the script never calls the API; assert no `httpx`/`requests` import in the script source).
- [ ] CSV round trip: `--csv --out tmp_path/x.csv` parsed with `csv.DictReader` equals the text rows' values.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_shadow_report.py tests/test_db_resilience_retry.py tests/test_semantic_storage.py tests/test_untouched_app.py
```
(Add `tests/test_db.py -k signature` if its snapshot lists readers. Run in the worktree prefix the orchestrator gave: `HARNESS_TEST_LIBSQL_URL`/`DATABASE_URL` = `http://127.0.0.1:8102`.) Also run `.venv/Scripts/python scripts/semantic_shadow_report.py --help`.

## Acceptance Criteria -> Tasks -> Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 one line per shadow/vetoed row, both previews, similarity, outcome, would-hold; window; default per-profile threshold | 1, 2 | `test_lists_shadow_and_vetoed_rows_with_both_previews`, `test_window_since_until_filters`, `test_default_threshold_is_per_profile` (set `PROFILES`/`THRESHOLD_CODE` via monkeypatch on `settings`; a `code` row at 0.96 holds at base 0.95 but not at override 0.97), `test_below_and_blocked_rows_are_not_listed` |
| AC2 `--csv` same columns, stdout or `--out` | 2 | `test_csv_to_stdout_and_out_have_the_text_columns` |
| AC3 `--threshold` re-tests stored similarity; vetoed never holds | 2 | `test_threshold_retests_stored_similarity` (0.951 holds at 0.95, not at 0.96), `test_vetoed_row_never_would_hold_even_at_low_threshold` (similarity 0.99, threshold 0.5) |
| AC4 DB-direct, no API, non-zero + clear message when unreachable | 1, 2 | `test_script_never_imports_an_http_client`; `test_unreachable_database_exits_nonzero_with_message` (monkeypatch `database.list_semantic_shadow_rows` to raise `StorageError`; assert exit 1, stderr names `DATABASE_URL`, no traceback) |
| Double counting (Technical Notes) | 1 | `test_fallback_chain_counts_once` (three rows, one `request_id`, attempts 1-3, same `semantic_*`: one output line, the attempt-3 row's id; a second request without `request_id` still lists), `test_chain_straddling_since_counts_once` |
| Reader census | 1 | `tests/test_db_resilience_retry.py` (count 48, kind READ) |

Plus: unknown/NULL profile uses the base threshold; NULL similarity does not crash; missing matched row prints an empty match preview.

## Risks

- `libsql` driver and `MAX(id)` correlated subquery on a large `audit_logs`: no index on `request_id`/`semantic_outcome` (columns are "not indexed", `models.py:207`). Acceptable for an operator report over a bounded window; do not add an index (schema inventories would change). Mention in the script docstring.
- Windows console encoding for previews: script reconfigures nothing; tests use `PYTHONUTF8=1`; CSV `--out` is UTF-8 explicitly.
