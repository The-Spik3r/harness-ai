---
story: STORY-011
prd: PRD-025
slug: audit-discovery-endpoint
title: "GET /audit/discovery"
type: NEW_CAPABILITY
complexity: small
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: GET /audit/discovery

## Summary

A read route over STORY-010's `mcp_discovery` table: scoped like `GET /audit`, filtered by `user_id`, `method`, `since`, answering `{total, entries}` newest first. One public database function, two schemas, one route, one Caddy token.

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-011-audit-discovery-endpoint.md`
- PRD sections used: §6.8, F6, F8, D11, §10
- Systems affected: `app/db/database.py`, `app/models/schemas.py`, `app/routers/admin.py`, `Caddyfile`, tests

## Where the sibling has nothing to mirror

`GET /audit/actions` (`app/routers/admin.py:160-216`) has **no `since`, no `total` and no `user_id`**, so design point 1 cannot be met by mirroring for the first two. What it does give: scoping, permission check, `limit` bounds, `ORDER BY id DESC`. The other two follow the nearest precedents:

- `total`: as `/audit` (`admin.py:58-60`), every matching row, same filters, not capped by `limit`.
- `since`: inclusive `timestamp >= %s` text compare as `list_semantic_shadow_rows` (`database.py:1779-1781`); accepted forms as `_iso_bound` (`scripts/semantic_shadow_report.py:177-190`). No route parses a time today, so the 422 is new.

## Design Decisions

- **Scoping.** `/audit` and `/audit/actions` do not differ: `read:all` → no scope; else `read:own` → `identity.user_id`; else 403 `Permission denied: audit:read:own` (`admin.py:49-56`, `191-199`). Neither has `user_id`. Per `/audit`'s filter rule (`admin.py:47-49`: ANDed, "another user's id reads as an empty list, not a 403"), an own-scope caller sending another `user_id` gets `{"total": 0, "entries": []}`, 200. Scope and filter are **two separate parameters, two clauses**, so the filter can never replace the scope.
- **One function, one statement.** `list_mcp_discovery(limit=100, scope_user_id=None, user_id=None, method=None, since=None) -> tuple[int, list[McpDiscoveryRow]]`. The count uses `COUNT(*) OVER()` in the same `SELECT`, so total and rows share filters and snapshot and the guard goes 50 → 51 (a separate count function would make 52). `limit >= 1` at the route, so no rows means total 0. Deviates from PRD §10's `-> list`.
- **Ordering.** `ORDER BY id DESC`, the sibling's (`database.py:3668-3671`): the unique id is the order and leaves no tie. Discovery rows are never journaled (D11), so id order is insert order.
- **`method`.** `Literal["tools/list", "prompts/get"]` (`app/routers/mcp.py:201,242`); anything else is FastAPI's 422.
- **`since`.** Date or ISO-8601 timestamp; naive means UTC; an offset is converted to UTC (`_iso_bound` does not convert, do not copy that). Normalise with `parsed.replace(tzinfo=None).isoformat(timespec="seconds") + "Z"`, not `strftime("%Y")`, which does not zero-pad years below 1000 on Linux. Fractions are truncated. `ValueError` or `OverflowError` (also empty string) → `HTTPException(422)` with a fixed message naming `since`, no echo of the input. Parse after the permission check, so 403 wins over a bad `since`.
- **`user_id`** is `Query(None, min_length=1, max_length=128)` as `completion_id` (`admin.py:49`). `limit` reuses `ACTIONS_LIMIT_DEFAULT` / `ACTIONS_LIMIT_MAX` (100, 1-500).
- **Malformed rows.** The sibling does **not** catch: corrupt JSON there is a 500 (`admin.py:220-224`). Here nothing is decoded: `skills` and `servers` are comma-joined strings passed through, so there is no decode to fail. Keep it so: response `method` is plain `str` (not the Literal) and nullable columns are `Optional`. NOT NULL and BIGINT column types cover the rest (`app/db/models.py:326-341`). No try/except.
- **Route order.** No `/audit/{...}` route exists (the only `/audit*` routes are `admin.py:44,160`), so nothing can capture it. Declare it after `/audit/actions` / `_action_entry`.
- **Switches.** The route is always registered and reads no switch: with `MCP_AUDIT_DISCOVERY` off it returns whatever was stored, normally nothing. No existing response or statement changes (D13).
- **Races.** Read only, one statement; no new race.

## Skills In Use

None (`skills: []`; no skill matches a backend read route).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Route + scoping | `app/routers/admin.py:160-216` | inline the same `try authorize` block |
| Literal filter | `app/routers/admin.py:140-148` | restated vocabulary, PRD comment, pinned by a test |
| Query builder | `app/db/database.py:3654-3735` | fixed clause strings, bound values, `_unit_of_work(..., StatementKind.READ, _op)` |
| Row mapper | `app/db/database.py:3618` | `_row_to_*` by column name |
| Schemas | `app/models/schemas.py:359-362,437-441` | `{total, ...}` and `entries` models |
| Tests | `tests/test_admin_actions.py` | `TestClient`, `temp_db`, its `_user` helper, `_fail_if_called` |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/db/database.py` | UPDATE | `_row_to_mcp_discovery`, `list_mcp_discovery` |
| `app/models/schemas.py` | UPDATE | `DiscoveryEntry`, `DiscoveryResponse` |
| `app/routers/admin.py` | UPDATE | route, `DiscoveryMethodFilter`, `_since_bound` |
| `Caddyfile` | UPDATE | add `/audit/discovery` (tokens are exact) |
| `tests/test_admin_discovery.py` | CREATE | route tests |
| `tests/test_db_resilience_retry.py` | UPDATE | register, 50 → 51 |
| `tests/test_caddyfile_routes.py` | UPDATE | `EXPECTED_MATCHER` |

## Tasks

### Task 1: database reader
- **File**: `app/db/database.py`, after `insert_mcp_discovery` (`:3771-3810`)
- **Implement**: the signature above; clauses `user_id = %s` (scope), `user_id = %s` (filter), `method = %s`, `timestamp >= %s`, each only when `is not None`. `SELECT *, COUNT(*) OVER() AS total FROM mcp_discovery {where}ORDER BY id DESC LIMIT %s`; return `(rows[0]["total"] if rows else 0, [...])`. Docstring cites PRD-025 D11/F8.
- Register in `tests/test_db_resilience_retry.py`: `"list_mcp_discovery": K.READ` beside `:417`; `:518-519` add the 50 → 51 comment and assert 51.
- **Validate**: run that test file.

### Task 2: schemas and route
- **Files**: `app/models/schemas.py`, `app/routers/admin.py`
- **Implement**: `DiscoveryEntry` with exactly §10's twelve keys (`id`, `timestamp`, `user_id`, `role`, `method`, `skills`, `servers`, `tool_count`, `withheld_count`, `catalogue_digest`, `prompt_name`, `mcp_config_digest`; no `write_id`); `DiscoveryResponse{total: int, entries: List[DiscoveryEntry]}`. `GET /audit/discovery` per Design Decisions, importing `datetime`/`timezone`.
- **Validate**: `python -c "from app.main import app; print('OK')"`

### Task 3: Caddy
- **Files**: `Caddyfile:5`, `tests/test_caddyfile_routes.py:40-41`
- **Implement**: `/audit/discovery` right after `/audit/actions` in both, with a PRD-025 F8 comment in the test.

### Task 4: tests (`tests/test_admin_discovery.py`)
Seed with `database.insert_mcp_discovery` (distinct `write_id`, explicit `timestamp`, `user_id`, `method`).
- `test_read_all_sees_every_user_newest_first` (auditor and admin token; exact entry keys; values pass through)
- `test_total_counts_all_matches_beyond_limit`; `limit` default 100, `0`/`501` → 422
- `test_read_own_never_sees_another_users_row_or_count`: parametrize the full product of `user_id` (none, own, other), `method` (none, each), `since` (none, set), plus `limit=1`; assert entries and `total` against own rows only; other's `user_id` → empty, total 0
- `test_neither_permission_is_refused_as_get_audit` (same body as `GET /audit`, also with a bad `since`); no/wrong token never calls the reader
- `test_filters_are_anded` under read:all
- `test_since_forms`: date, `Z`, offset, naive; boundary second included
- 422: `method=prompts/list`, `method=""`, `since` in (`yesterday`, `""`, `2026-13-01`, `0001-01-01T00:00:00+01:00`), `user_id=""`
- `test_method_filter_pins_the_two_recorded_methods` (`get_args`)
- `test_unexpected_stored_values_still_list`: raw INSERT with an unknown `method`, junk `skills`, every nullable NULL → 200

## End-to-End Tests

- [ ] `TestClient(app)`: with `MCP_ENABLED` and `MCP_AUDIT_DISCOVERY` on, a `tools/list` on `/mcp` then `GET /audit/discovery` shows that row (put it in the new file, mirroring the setup in `tests/test_mcp_discovery.py`)

## Validation

Per the brief (own databases, `WT_PYTHON`, cwd = worktree):

```bash
"$WT_PYTHON" -c "from app.main import app; print('OK')"
"$WT_PYTHON" -m pytest -q -p no:cacheprovider tests/test_admin_discovery.py tests/test_db_resilience_retry.py \
  tests/test_caddyfile_routes.py tests/test_route_reservations.py tests/test_admin_actions.py \
  tests/test_mcp_discovery.py tests/test_untouched_app.py
```

`docs/api.md` is left to STORY-013.

## Risks

- `since` behaviour and the 422 are defined here, not mirrored (see above).
- `COUNT(*) OVER()` scans every matching row per call, as `count_audit_logs` does; acceptable.

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 `{total, entries}`, newest first | 1, 2 | `test_read_all_sees_every_user_newest_first`, `test_total_counts_all_matches_beyond_limit` |
| AC2 own scope, refusal | 2 | `test_read_own_never_sees_another_users_row_or_count`, `test_neither_permission_is_refused_as_get_audit` |
| AC3 filters ANDed, 422 | 1, 2 | `test_filters_are_anded`, `test_since_forms`, 422 cases |
| AC4 balancer matcher | 3 | `tests/test_caddyfile_routes.py` |
