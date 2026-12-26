---
story: STORY-002
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-002-settings-and-storage-counters.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: pending
status: COMPLETE
completed: 2026-12-26
---

# Implementation Report — STORY-002: Four audit settings and the four stream/stall counters

**Plan**: `.agents/plans/PRD-025-audit-completeness/completed/STORY-002-settings-and-storage-counters.plan.md`
**Epic Branch**: `epic/PRD-025-audit-completeness` (committed on `wt/PRD-025/STORY-002`)
**Commit**: `pending`

## Summary

Four settings in `app/config.py` (two range validators, one startup WARNING), four
process-local counters in `app/db/storage_counters.py`, their fields in
`StorageCountersResponse`, four rows in the console Storage view and four entries in
`.env.example`. Nothing reads the settings or calls the counters yet.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Settings | `app/config.py` | done |
| 2 | Counters and response model | `app/db/storage_counters.py`, `app/models/schemas.py` | done |
| 3 | Console labels | `chat_ui/chat_ui/admin_copy.py`, `admin_formatting.py` | done |
| 4 | Documented variables | `.env.example` | done |
| 5 | Tests | four test files | done |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| Tests, server A (config, storage status, mcp/semantic/providers docs, audit journal, admin shell) | 609 passed, 1 skipped |
| Tests, server B (storage view, copy, admin palette, chat UI startup guard, untouched app, admin formatting, schemas) | 217 passed |
| E2E | `/storage/status` through the extended endpoint test; `AUDIT_STREAM_STALE_SECONDS=299` refused by name; write-ahead with streaming off printed the warning and exited 0; Storage view rows through `test_storage_view.py` (no browser run) |
| Full suite | GitHub CI on push (user decision) |

## Deviations from Plan

The validation run also covered `test_audit_journal.py`, `test_admin_shell.py`,
`test_admin_formatting.py` and `test_schemas.py`.

## Tests Written

| Test File | Test Cases |
|-----------|------------|
| `tests/test_config.py` | defaults, stale and deadline refusals and accepted values, write-ahead warning and its absence, discovery without MCP, `.env.example` entries |
| `tests/test_storage_status.py` | four keys in the guard, zero on the endpoint, zero after reset, one count per function, swept adds |
| `tests/test_storage_view.py` | four new rows |
| `tests/test_copy.py` | four labels registered |

## Acceptance Criteria

- [x] Defaults: false, 3600, 0, false
- [x] Out-of-range values refuse startup, naming variable, rule and example
- [x] Write-ahead with streaming off logs a WARNING and startup continues
- [x] `GET /storage/status` carries the four counters, 0, with no database call
