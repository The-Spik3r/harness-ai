---
story: STORY-013
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-013-shadow-report-script.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: pending
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report — STORY-013: semantic shadow report script

**Commit**: `pending`

## Summary

`scripts/semantic_shadow_report.py` lists requests the semantic tier recorded as `shadow` or `vetoed` with both previews, stored similarity, threshold and would-hold (text or CSV). It reads through a new READ reader `database.list_semantic_shadow_rows(since, until)` (one SELECT, LEFT JOIN on `semantic_match_id`, one row per `request_id` via MAX(id)). Threshold per row = `settings.semantic_threshold(profile)`; `--threshold` overrides; `vetoed` never holds. Unreachable DB: exit 1 with a one-line stderr message.

## Files Changed

| File | Action |
|------|--------|
| `app/db/database.py` | UPDATE (`list_semantic_shadow_rows`) |
| `app/db/models.py` | UPDATE (frozen `SemanticShadowRow`) |
| `scripts/semantic_shadow_report.py` | CREATE |
| `tests/test_semantic_shadow_report.py` | CREATE (21 tests) |
| `tests/test_db_resilience_retry.py` | UPDATE (kind READ, count 47 -> 48) |

## Validation

| Check | Result |
|-------|--------|
| Backend import | OK |
| Targeted tests (shadow_report, db_resilience_retry, semantic_storage, untouched_app) | 238 passed, 0 failed, 0 skipped |
| `--help` | OK |
| Full suite | GitHub CI on push (user decision) |

## Deviations from Plan

None. Only `test_db_resilience_retry.py` lists database functions (grep of `tests/`); `tests/test_db.py` signature snapshot not affected (no existing reader changed).

## Acceptance Criteria

- [x] AC1 listing, previews, window, per-profile threshold: `test_lists_shadow_and_vetoed_rows_with_both_previews`, `test_window_since_until_filters`, `test_default_threshold_is_per_profile`, `test_below_and_blocked_rows_are_not_listed`
- [x] AC2 CSV: `test_csv_to_stdout_and_out_have_the_text_columns`
- [x] AC3 re-test: `test_threshold_retests_stored_similarity`, `test_vetoed_row_never_would_hold_even_at_low_threshold`
- [x] AC4 DB-direct, clear failure: `test_script_never_imports_an_http_client`, `test_unreachable_database_exits_nonzero_with_message`
- [x] No double counting: `test_fallback_chain_counts_once`, `test_chain_straddling_since_counts_once`
