---
story: STORY-007
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-007-last-resort-failure-row.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: b0d6da0
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-007: Every exit after the upstream call writes a row

**Plan**: `.agents/plans/PRD-025-audit-completeness/completed/STORY-007-last-resort-failure-row.plan.md`
**Epic Branch**: `epic/PRD-025-audit-completeness` (committed on `wt/PRD-025/STORY-007`)
**Commit**: `b0d6da0`

## Summary

`run_conversation` is wrapped by `_with_last_resort`; the body registers a closure that, when an
exception leaves after an upstream call began and the current attempt has no final row, writes one
failure row through `_log_failed_attempt` (closing the `open` row) and lets the same exception
leave. `error_message` is `internal error after the upstream call: <ClassName>`. A released stream
is also charged on an unexpected exception. No switch, no new `log_query` site, no re-indent.

## Exit inventory

Exits after the first upstream call, as `query_pipeline.py` stood at e0ac8b3.

| # | Exit | Row before | Now |
|---|---|---|---|
| E1 | provider/redactor fault, single call | yes | unchanged |
| E2 | provider fault on a chain, `ChainExhausted` | yes, per attempt | unchanged |
| E3 | gate fault on a chain | yes | unchanged |
| E4 | next candidate's `prepare` raises | previous attempt's | unchanged (no call started) |
| E5 | any other exception from the call, event loop, gates | none | arm |
| E6 | `collect`, `dropped_params_for` | none | arm |
| E7 | chain code after an attempt began | none | arm |
| E8 | `WriteAheadError` | none | none: refused |
| E9 | `charge` | none | arm |
| E10 | tool-action evaluation | none | arm |
| E11 | output redaction, `PiiRedactorError` | yes | unchanged |
| E12 | output redaction, other exception; notes | none | arm |
| E13 | failure-row write raises | none | arm, unless the record was refused |
| E14 | success-row write or its arguments raise | none | arm, unless the record was refused |
| E15 | `AuditUnavailableError` / `ActionAuditError` from it | none | none: refused |
| E16 | `action_audit.record` `StorageError` | marked `success=0` | unchanged |
| E17 | decision recording, other exception | `success=1` | unchanged, no second row |
| E18 | embedding, response building | `success=1` | unchanged, no second row |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | pass |
| Frontend lint | not applicable |
| Full suite | GitHub CI on push (user decision) |
| New file | 102 passed |
| Plan's targeted files (two servers) | 404 passed; 229 passed |
| Every other non-MCP test file naming the pipeline (two servers) | 1561 passed, 4 skipped; 1763 passed, 8 skipped |
| Arm disabled (mutation check) | 68 failed, 34 passed in the new file |
| E2E (`/v1` streamed, unmapped mid-stream error) | pass, in the new file |

## Files Changed

| File | Action |
|------|--------|
| `app/services/query_pipeline.py` | UPDATE |
| `tests/test_query_pipeline_last_resort.py` | CREATE |
| `tests/test_query_pipeline_write_ahead.py` | UPDATE (one superseded test) |
| `tests/test_pii_redaction_integration.py` | UPDATE (old name registered) |

## Deviations

- F4 names the literal `internal error after the upstream call`; the class name is appended to it
  (orchestrator decision), which also meets the story's rule.
- AC1 says `success=0` for every exit: exits after the success row (E17, E18) keep that
  `success=1` row and add none (confirmed by the orchestrator).
- No count pin or scanner needed the new arm registered: there is no new `log_query` site.
- `tests/test_query_pipeline.py`, implied by the brief's per-module rule, does not exist.

## Known limits

- The released-text charge covers faults inside the streamed attempt. A fault raised by chain code
  after a released attempt returned (`health.record`) writes the row but charges nothing.
- A write that commits and then raises would get a second row without an `open` row (two faults).
- The arm's row carries no tokens, response or PII fields.

## Acceptance Criteria

- [x] Each exit gets one `success=0` row naming the class — `test_each_exit_after_the_call_leaves_one_row`, `test_a_final_row_write_that_fails_is_retried_as_the_last_resort_row`
- [x] The open row is closed, not duplicated — `test_unmapped_mid_stream_error_closes_the_open_row`
- [x] A chain's second attempt gets its own row — `test_chain_second_attempt_gets_its_own_row`
- [x] A fault in the arm is logged at ERROR and the original propagates — `test_a_failure_in_the_arm_is_logged_and_the_original_leaves`
- [x] No second row on paths that have one — `test_handled_paths_write_no_second_row`, `test_exits_after_the_success_row_add_nothing`, `test_a_refused_record_gets_no_second_row`
