---
story: STORY-009
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-009-audit-write-deadline.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: c67e539
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-009: A stalled audit write is journaled after a deadline

## Summary

`app/services/audit_deadline.py` runs an audit insert on a lazy bounded executor and waits at most `AUDIT_WRITE_DEADLINE_SECONDS`. On expiry it raises `AuditWriteStalled`, a `StorageUnavailableError`, so the journal arms of `log_query` and `record(audit_ref=)` handle it unchanged. No SQL or journal change. The deadline stays off by default; 2 s is documented as recommended.

## Files Changed

| File | Change |
|---|---|
| `app/services/audit_deadline.py` | new: `write_with_deadline`, `shutdown` |
| `app/services/audit_logger.py` | the insert goes through the deadline |
| `app/services/action_audit.py` | the `audit_ref` insert goes through the deadline; docstring |
| `app/services/pipeline_executor.py` | `shutdown` drops the audit executor too |
| `app/config.py`, `.env.example` | recommended value 2 |
| `tests/test_audit_write_deadline.py` | new, 22 tests |
| `tests/test_db_resilience_chaos.py` | one added test, 5 runs |

## Validation Results

| Check | Result |
|---|---|
| Backend import | OK |
| Chaos, alone, `harness-pg-wt-1` | 5 of 5; released 2.000 to 2.016 s after step 8; container left running, unpaused |
| Targeted, server A | 642 passed |
| Targeted, server B | 297 passed, 1 skipped (a `skipif` in `test_pipeline_concurrency.py`) |
| Full suite | GitHub CI on push (user decision) |

Server A: `test_audit_write_deadline`, `test_audit_keyed_close`, `test_storage_status`, `test_untouched_app`, `test_audit_logger`, `test_chat_ui_startup_guard`, `test_config`, `test_pipeline_executor`, `test_main`, `test_query_router`.
Server B: `test_action_audit`, `test_db_resilience_release`, `test_pipeline_concurrency`, `test_mcp_audit`, `test_mcp_tools_call`, `test_mcp_gateway`, `test_mcp_upstream_import_graph`, `test_mcp_correlation`, `test_query_pipeline_audit_fields`, `test_two_instance_smoke`, `test_db_resilience_drain`.

## Acceptance Criteria

- [x] Expiry journals (decisions included), warns with user and `write_id`, counts: `test_an_expired_log_query_is_journaled_with_decisions`, `test_an_expired_record_is_journaled`
- [x] Late landing leaves one row, a late `open` never reverts `closed`: `test_a_late_landing_leaves_one_row`, `test_a_late_open_never_reverts_closed`
- [x] MCP pre-forward write is waited for, never journaled: `test_the_mcp_write_waits_and_never_journals`
- [x] Off: caller's thread, no executor; on and healthy: nothing journaled: `test_deadline_off_runs_on_the_callers_thread`, `test_a_healthy_write_journals_nothing`
- [x] Paused server at step 8: `test_a_paused_server_at_step_8_is_released_by_the_deadline`, 5 of 5

## Deviations from Plan

- `audit_deadline.shutdown` takes `wait_for_running` (default False), which `_reset_for_tests` uses.
- The chaos test uses `skipif` on `HARNESS_TEST_PG_CONTAINER`: requesting `_test_server` dynamically tripped the conftest's undeclared-storage guard.
- PRD OD3 and 9.3 still say 5 s is recommended; the code and `.env.example` say 2 (orchestrator decision in the story). The docs stories need to pick this up.

## Open Risks (accepted with the plan)

- If the journal append also fails after an expiry, the request is refused but the abandoned insert may still land as a success, so a retry can be held as a duplicate.
- Other storage calls (for example `mark_audit_log_failed`) have no deadline.
