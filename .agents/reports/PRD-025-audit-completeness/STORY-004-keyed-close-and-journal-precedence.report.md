---
story: STORY-004
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-004-keyed-close-and-journal-precedence.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: pending
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-004: One row per write_id

## Summary

A keyed `closed` row upserts over its `open` or `incomplete` row. The journal lets a `closed` or decisions-only entry supersede a pending `open` one, the drainer marks the exact entry it drained, and `log_query` passes the stream fields through and counts stream rows. No pipeline caller passes them yet (STORY-006).

## Files Changed

| File | Change |
|---|---|
| `app/db/database.py` | `_CLOSE_KEPT_COLUMNS`, `_ON_WRITE_ID_CLOSE`, suffix choice in `_insert_audit_row` |
| `app/db/audit_journal.py` | `_supersedes`, `_retire`, `_advance`, `mark_drained` by entry, adoption in either order |
| `app/db/journal_drainer.py` | identity-keyed `_held_back`, `mark_drained(entry)` |
| `app/services/audit_logger.py` | six keyword arguments, stream counters |
| `app/services/action_audit.py` | comment only |
| `tests/test_audit_keyed_close.py`, `tests/test_audit_journal_supersede.py` | new |

## Validation Results

| Check | Result |
|---|---|
| Backend import | OK |
| Server A half (12 files) | 336 passed, 1 skipped, 0 failed |
| Server B half (7 files) | 463 passed, 0 failed |
| Two-thread tests, 5 repeats | 2 passed each time |
| Full suite | GitHub CI on push (user decision) |

The `drain_journal_entry` docstring sentence was edited after these runs (text only).

E2E: `log_query` open then close against the real database leaves one row with the same id (`test_log_query_uses_the_given_write_id_and_fields`); `tests/test_integration.py` passes. The app was not started: nothing calls the new arguments yet.

## Deviations from Plan

- Approved change: a decisions-only entry also supersedes a pending `open` entry (see the plan).
- Without a close, the insert statement equals the one built before this story (`_INSERT_AUDIT_LOG_SQL + _ON_WRITE_ID_CONFLICT`); a test pins it for no state and for `open`.

## Acceptance Criteria

- [x] AC1 passthrough, minting, unchanged statement: `test_log_query_uses_the_given_write_id_and_fields`, `test_without_a_close_the_statement_is_todays`
- [x] AC2 PRD 6.4 table: `test_precedence_table`, two race tests
- [x] AC3 five orderings: the five ordering tests in `test_audit_keyed_close.py`
- [x] AC4 journal supersede: append, refused-duplicate, adoption and torn-line tests in `test_audit_journal_supersede.py`
- [x] AC5 drain in flight and held back: `test_a_supersede_while_the_open_is_being_drained`, `test_a_held_back_open_does_not_hold_back_its_superseder`
- [x] AC6 SET list: `test_set_list_is_the_insert_columns_but_three`
