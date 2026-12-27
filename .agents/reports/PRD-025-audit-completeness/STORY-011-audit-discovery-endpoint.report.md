---
story: STORY-011
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-011-audit-discovery-endpoint.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: c62e9cf
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-011: GET /audit/discovery

**Plan**: `.agents/plans/PRD-025-audit-completeness/completed/STORY-011-audit-discovery-endpoint.plan.md`
**Epic Branch**: `epic/PRD-025-audit-completeness` (worked on `wt/PRD-025/STORY-011`)
**Commit**: `c62e9cf`

## Summary

`GET /audit/discovery` reads `mcp_discovery`: scoped as `GET /audit`, filtered by `user_id`, `method` and `since` (ANDed), answering `{total, entries}` newest first. `list_mcp_discovery` returns `(total, rows)` from one statement.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Reader and its registration | `app/db/database.py`, `tests/test_db_resilience_retry.py` | done |
| 2 | Schemas and route | `app/models/schemas.py`, `app/routers/admin.py` | done |
| 3 | Balancer matcher | `Caddyfile`, `tests/test_caddyfile_routes.py` | done |
| 4 | Route tests | `tests/test_admin_discovery.py` | done |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import (with env vars set; the worktree has no `.env`) | OK |
| `tests/test_admin_discovery.py` (server A) | 66 passed |
| resilience retry, Caddyfile, route reservations, admin actions, MCP discovery, untouched app, db (server B) | 436 passed |
| `tests/test_admin_shell.py` (server A) | 134 passed |
| Real uvicorn on :8121: `/health` 200, filtered list 200, bad `since` 422, no token 401 | OK |
| Frontend lint | not applicable |
| Full suite | GitHub CI on push (user decision) |

No test was skipped or failed in these runs.

## Deviations from Plan

- The end-to-end test composes a FastAPI app from the MCP and admin routers, not `TestClient(app)`: `app.main` mounts `/mcp` only when `MCP_ENABLED` is set at import. Same setup as `tests/test_mcp_discovery.py`.
- `list_mcp_discovery` returns `tuple[int, list]`, not the PRD Section 10 `-> list` (approved in the plan).

## Tests Written

`tests/test_admin_discovery.py`: shape and order, total beyond `limit`, `limit` bounds, the own-scope product of `user_id` x `method` x `since` x `limit`, refusals, filters ANDed, `since` forms and 422s, unexpected stored values, and `tools/list` to the list end to end.

## Acceptance Criteria

- [x] `audit:read:all` gets `{total, entries}`, newest first
- [x] `audit:read:own` sees only its own rows; neither permission is refused as `GET /audit` is
- [x] `user_id`, `method`, `since` ANDed with the scoping; unknown `method` or malformed `since` is 422
- [x] The balancer matcher reaches the new route (`tests/test_caddyfile_routes.py`)
