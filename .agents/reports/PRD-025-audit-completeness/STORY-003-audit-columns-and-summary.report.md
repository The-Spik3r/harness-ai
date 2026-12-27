---
story: STORY-003
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-003-audit-columns-and-summary.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: a39c579
status: COMPLETE
completed: 2026-12-26
---

# Implementation Report — STORY-003: Five audit columns, the stream-state index, and the failed-attempts rule

**Plan**: `.agents/plans/PRD-025-audit-completeness/completed/STORY-003-audit-columns-and-summary.plan.md`
**Epic Branch**: `epic/PRD-025-audit-completeness` (worktree branch `wt/PRD-025/STORY-003`)
**Commit**: `a39c579`

## Summary

`audit_logs` gains `stream_state`, `released_at`, `stream_owner`, `reasoning_hash`, `reasoning_chars`
and `idx_audit_logs_stream_state(stream_state, released_at)`. The insert is built from one column
tuple, `_AUDIT_LOG_INSERT_COLUMNS`. `/stats` no longer counts an `open` row as a failed attempt.
Nothing writes a non-NULL value yet.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Schema, added columns, index constant, `AuditLog` | `app/db/models.py` | done |
| 2 | Column tuple, values, mapper, summary JSON, WHERE, `init_db` | `app/db/database.py` | done |
| 3 | New tests | `tests/test_audit_stream_columns.py` | done |
| 4 | Inventory guards | six test files | done |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| Frontend lint | n/a (no frontend, `chat_ui/` untouched) |
| Listed files, half A (server A: `test_db.py`, `test_action_audit.py`, `test_migrate_to_turso_cli.py`) | 345 collected: 344 passed, 1 failed (schema inventory guard, fixed, rerun 1 passed) |
| Listed files, half B (server B: the other 13) | 420 collected: 418 passed, 1 skipped (POSIX file modes), 1 error (smoke flake, below) |
| `tests/test_two_instance_smoke.py` rerun alone | 16/16 passed on A, and on B in 2 of 3 runs |
| Extra files with audit inventories | 137 passed |
| E2E | upgrade path (AC1 test), stats router and two-instance smoke passed |

765 collected in the listed files (345 + 420). Full suite: GitHub CI on push (user decision).

**Smoke flake.** `test_two_instance_smoke.py` sometimes errors with `SQLITE_BUSY: database is locked`
when both instances run `init_db()` at once. It also reproduces on the untouched base commit
(`deed4ad`, exported with `git archive`) on the same server, so this story did not introduce it.

## Files Changed

| File | Action | Lines |
|------|--------|-------|
| `app/db/models.py` | UPDATE | +37/-1 |
| `app/db/database.py` | UPDATE | +57/-24 |
| `tests/test_audit_stream_columns.py` | CREATE | +214 |
| `tests/test_db.py` | UPDATE | guards only |
| `tests/test_db_resilience_write_id.py`, `tests/test_semantic_storage.py`, `tests/test_audit_characterization.py`, `tests/test_migrate_to_turso_cli.py`, `tests/test_action_audit.py` | UPDATE | guards only |

## Deviations from Plan

- Two guards the plan did not list: `test_schema_has_no_ip_or_location_column` (column set) and the
  `ADD COLUMN` slices and column count (53 to 58) in the five upgrade tests of `tests/test_db.py`.
- `test_db.py` stayed whole on one server: the other files together took longer than it did, so
  files were moved to its side instead of splitting it.

## Notes for STORY-015 (docs)

- Rollback 0.7 to 0.6: every 0.7 journal line carries the five keys, `null` included, so 0.6.0
  cannot decode it and leaves the file on disk. Drain the journal before rolling back.
- Under 0.6.0 a leftover `open` row counts as a failed attempt.

## Tests Written

| Test File | Test Cases |
|-----------|------------|
| `tests/test_audit_stream_columns.py` | upgrade and second boot; fresh schema; round trip; all NULL; column tuple; journal round trip, 0.6.0 line, unknown field; open row not a failed attempt; open row never a prior query |

## Acceptance Criteria

- [x] Pre-PRD-025 database gains the five columns and the index; a second boot changes nothing
- [x] The five fields round-trip; a row that sets none stores NULL
- [x] They survive the journal; a 0.6.0 line decodes with `None`
- [x] `open` is not a failed attempt; `incomplete`, `closed` failed and legacy failed are
- [x] `_PRIOR_QUERY_PREDICATES` and `find_duplicate_timestamp` unchanged; an `open` row is never a prior query

## Port to PostgreSQL (orchestrator, 2026-12-27)

The story was written against libSQL. After `main` moved to PostgreSQL (PR #39) it was merged and ported here:
column types (`TEXT COLLATE "C"`, `BIGINT`), `%s` placeholders, the index registered in `_SCHEMA`, and the schema tests
read through `tests/db_catalog.py`. The migration test expects the five columns as NULL when copying an old database.
`tests/test_migrate_to_turso_cli.py` is gone from `main`, so its change was dropped. Counts: 543 passed and 3 skipped
in one part; 355 passed and 6 failed in the other, the six being that migration test, which passes since the fix.
