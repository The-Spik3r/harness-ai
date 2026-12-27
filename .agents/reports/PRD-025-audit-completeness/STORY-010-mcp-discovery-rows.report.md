---
story: STORY-010
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-010-mcp-discovery-rows.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: pending
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-010: Discovery rows for tools/list and prompts/get

**Plan**: `.agents/plans/PRD-025-audit-completeness/completed/STORY-010-mcp-discovery-rows.plan.md`
**Epic Branch**: `epic/PRD-025-audit-completeness` (worktree branch `wt/PRD-025/STORY-010`)
**Commit**: `pending`

## Summary

New table `mcp_discovery` and `database.insert_mcp_discovery`, keyed by `write_id`. With
`MCP_AUDIT_DISCOVERY` on, a successful `tools/list` or `prompts/get` commits one row off the event
loop before the reply; if it cannot, the reply is `-32603` with no content and nothing is journaled.
With the switch off: no statement and the same response bytes. The `tools/list` INFO line's text is
unchanged; its hashes now come from `mcp_gateway.description_hashes`.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | DDL, indexes, `McpDiscoveryRow`, `_SCHEMA`, insert | `app/db/models.py`, `app/db/database.py` | done |
| 2 | Migration and bench table inventories | `scripts/migrate_to_postgres.py`, `scripts/bench_storage.py` | done |
| 3 | Inventory guards (PRD-025 D11 comments) | four test files | done |
| 4 | `Catalogue.withheld`, digest, `record_discovery` | `app/services/mcp_gateway.py` | done |
| 5 | Two handlers | `app/routers/mcp.py` | done |
| 6 | New tests | `tests/test_mcp_discovery.py` | done |

## Validation Results

| Check | Result |
|-------|--------|
| App import | OK |
| Server A: discovery, MCP gateway/endpoint/tools_call/audit, retry guard, action audit, two-instance smoke, untouched app | 310 passed, 0 failed, 0 skipped |
| Server B: test_db, migrate CLI, PII redaction integration | 335 passed, 0 failed, 0 skipped |
| E2E (`TestClient` + `mcp_stub`, switch on and off) | `test_off_issues_no_statement_and_same_bytes`, passed |
| Full suite | GitHub CI on push (user decision) |

## Deviations from Plan

- Commit trailer names Claude Sonnet 5.6, the model that did the work, not the brief's Opus 5.6.
- `test_no_text_in_row_or_logs` replaces the upstream list: the stub's tool descriptions are empty.

## Acceptance Criteria (tests in `tests/test_mcp_discovery.py`)

- [x] Table and indexes on a new or older database: `test_init_db_creates_mcp_discovery_on_new_and_older_database`
- [x] One row, committed before the reply, no text: `test_tools_list_row_is_committed_before_the_reply`, `test_prompts_get_row`, `test_no_text_in_row_or_logs`
- [x] Digest ignores order, sees a change: `test_catalogue_digest_ignores_order_and_sees_a_changed_description`
- [x] Unwritable row: `-32603`, no content, nothing journaled: `test_unwritable_row_refuses_without_content`
- [x] Switch off: `test_off_issues_no_statement_and_same_bytes`

## Open

- The digest covers tool names and descriptions only (PRD 6.8): a changed `inputSchema` description or
  `title` leaves it equal.
