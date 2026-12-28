---
story: STORY-006
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-006-pipeline-write-ahead.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: 5affe8d
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-006: Write-ahead row before the first real-time release

## Summary

With `AUDIT_STREAM_WRITE_AHEAD` on, a real-time request records one `open` row before its first release, and every row written after it closes that row by `write_id`. A row that cannot be recorded releases nothing: the upstream iterator is closed, the request raises `WriteAheadError`, and `/v1` sends role chunk, `storage_unavailable`, `[DONE]`. Every streamed attempt now closes its upstream iterator, switch on or off.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | `instance_id()`, `WriteAheadError` | `app/db/storage_counters.py`, `app/db/errors.py`, `app/db/database.py` | done |
| 2 | Helpers, four release sites, close, iterator close | `app/services/query_pipeline.py` | done |
| 3 | `[DONE]` after `WriteAheadError` only | `app/routers/v1.py`, `app/services/v1_sse.py` (docstrings) | done |
| 4 | New tests | two new files, `tests/test_chat_state_streaming.py` | done |
| 5 | Call-site counts | seven guard files | done |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| Frontend lint | none in this repository |
| Targeted tests | 4233 passed, 2 skipped, two halves on servers A and B (675 + 793 + 971 + 1794) |
| E2E | `TestClient(app)` `/v1`: success leaves a `closed` row; fail-closed sends the three events |
| Full suite | GitHub CI on push (user decision) |

The first run of the first two halves had 3 failures: two pipeline-only call-site counts the plan did not list, and one wrong assertion in the new chat test. Both files were fixed and re-run (83 passed). No app code changed after that run.

## Deviations from Plan

- `_close_stream` is a module-level function, not inline in `stream_attempt`.
- `database.py` no longer imports `socket`: `instance_id()` was its only use.
- `tests/test_query_pipeline_audit_fields.py` has four counts to raise, not two.
- Added at the orchestrator's request: the journaled-`open` test (second identical prompt answered, one `closed` row after the drain) and the `mark_audit_log_failed` test (row stays `closed`).
- In the two-thread duplicate test the second call fails upstream, so only the closed row can hold the third.
- No app was started on a port: port 8000 is the user's.

## Acceptance Criteria

- [x] `open` row committed or journaled before the first release, F1 fields, once: `test_the_open_row_is_committed_before_the_first_release` (four sites), `test_many_deltas_write_one_open_row`
- [x] Fail closed: `test_a_row_that_cannot_be_recorded_releases_nothing`, `test_a_refused_write_ahead_closes_the_adapters_response`, `test_v1_sends_the_role_chunk_storage_unavailable_and_done`, `test_a_refused_write_ahead_shows_the_audit_unavailable_notice`
- [x] Closed row equals the switch-off row: `test_the_closed_row_equals_the_switch_off_row[success]`
- [x] Failures close the row, earlier chain attempts stay NULL: the differential's fault and chain scripts, `test_a_chain_keeps_an_earlier_attempts_row_outside_the_stream_states`
- [x] Source scan: `test_every_row_after_the_open_one_carries_the_closing_fields` and its mutation check
- [x] Off, buffered, progress-only: `test_no_extra_statement_and_null_columns`

## Left open

- An unexpected exception after the release leaves the row `open`; the sweep marks it `incomplete` (STORY-007).
