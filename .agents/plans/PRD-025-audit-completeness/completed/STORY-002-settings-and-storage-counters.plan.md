---
story: STORY-002
prd: PRD-025
slug: settings-and-storage-counters
title: "Four audit settings and the four stream/stall counters"
type: NEW_CAPABILITY
complexity: small
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-26
---

# Plan: Four audit settings and the four stream/stall counters

## Summary

Add four settings (two validators, one WARNING) to `app/config.py`, four process-local counters to `app/db/storage_counters.py`, their four fields to `StorageCountersResponse`, and four rows to the console Storage view. Nothing reads the settings or increments the counters yet (STORY-004/005/009/010).

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-002-settings-and-storage-counters.md`
- PRD sections used: §4 (Settings), §9.3, §10 (`GET /storage/status`), D1, D5, D7, D11, D13
- Systems affected: config, storage counters, `/storage/status`, admin Storage view, `.env.example`

## Design Decisions

- Settings (§9.3): `AUDIT_STREAM_WRITE_AHEAD: bool = False`; `AUDIT_STREAM_STALE_SECONDS: int = 3600` (>= 300, no upper bound); `AUDIT_WRITE_DEADLINE_SECONDS: float = 0` (`0` or in [1, 60]); `MCP_AUDIT_DISCOVERY: bool = False`.
- The deadline check is written as `if not (value == 0 or 1 <= value <= 60): raise`. NaN fails both comparisons and `inf` fails the range, so no `isfinite` is needed.
- `MCP_AUDIT_DISCOVERY` without `MCP_ENABLED` is silently ignored, not an error and not a warning (binding).
- `WRITE_AHEAD=true` with `STREAMING_ENABLED=false`: one `logger.warning` naming both variables, from a `mode="after"` model validator that returns `self`.
- Counters (binding): functions `stream_row_opened()`, `stream_row_closed()`, `stream_rows_swept(count: int)`, `audit_write_stalled()`; snapshot and response fields `stream_rows_opened`, `stream_rows_closed`, `stream_rows_swept`, `audit_writes_stalled`. `_reset()` zeroes them.
- `GET /storage/status` stays free of database calls: `storage_status()` (`app/db/database.py:1347-1399`) already returns `storage_counters.snapshot()` and `app/routers/admin.py:292` uses `dataclasses.asdict`. **Neither file changes.** The schema must gain the fields, or pydantic drops them silently.

## Skills In Use

none (`skills: []`; the only skill in `.agents/skills/` is `frontend-design`, and no layout changes here).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Range validator | `app/config.py:810-820` (`READY_DB_TIMEOUT_SECONDS`) | message: name, rule, `got {value}`, meaning, `Example: X=…` |
| Model validator | `app/config.py:1128-1144` | `@model_validator(mode="after")`, returns `self` |
| Counter | `app/db/storage_counters.py:76-97` | module int, `with _lock`, `global`; snapshot copies it |
| Console fact | `chat_ui/chat_ui/admin_formatting.py:629-646` | `StorageFact(label=…, value=format_count(…))` |
| Settings tests | `tests/test_config.py:1718-1747` | `_settings(DATABASE_URL=_LOCAL_URL, …)`, `delenv` for defaults |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/config.py` | UPDATE | four fields, two field validators, one warning validator, a module logger |
| `app/db/storage_counters.py` | UPDATE | four counters |
| `app/models/schemas.py` | UPDATE | `StorageCountersResponse` (`:470-477`) |
| `chat_ui/chat_ui/admin_copy.py` | UPDATE | four labels after `STORAGE_LABEL_TORN` (`:623`) |
| `chat_ui/chat_ui/admin_formatting.py` | UPDATE | import (near `:75`) and four facts |
| `.env.example` | UPDATE | four documented entries |
| `tests/test_config.py`, `tests/test_storage_status.py`, `tests/test_storage_view.py`, `tests/test_copy.py` | UPDATE | new tests and guard registrations |

No change to `docker-compose.yml` / `docker-compose.lb.yml`: both pass `.env` through `env_file`, and `environment:` only pins unrelated keys (`docker-compose.yml:16-21`). `components/storage.py:212` renders the counters list generically. `docs/*` is STORY-015.

## Tasks

### Task 1: Settings
- **File**: `app/config.py`
- **Implement**:
  - `import logging` and `logger = logging.getLogger(__name__)` (the module has none today).
  - The three `AUDIT_*` fields after `AUDIT_BUFFER_MAX_BYTES` (`:531`), and `MCP_AUDIT_DISCOVERY` after `MCP_ALLOWED_ORIGINS` (`:475`), each with a short comment citing PRD-025 §9.3, its decision, and the consuming story.
  - `_validate_audit_stream_stale_seconds` (`value < 300` raises) and `_validate_audit_write_deadline_seconds` (rule above; say `0` is off, recommended `5`).
  - `_warn_write_ahead_without_streaming` model validator.
- **Validate**: `tests/test_config.py`

### Task 2: Counters and response model
- **File**: `app/db/storage_counters.py`, `app/models/schemas.py`
- **Implement**: four globals, four `CounterSnapshot` int fields defaulting to 0, the four functions (`stream_rows_swept` adds `count`), `snapshot()` and `_reset()` entries (extend its `global` statement). Add four required `int` fields to `StorageCountersResponse`. No caller anywhere else.
- **Validate**: `tests/test_storage_status.py`

### Task 3: Console labels
- **File**: `admin_copy.py`, `admin_formatting.py`
- **Implement**: `STORAGE_LABEL_STREAM_OPENED = "Stream rows opened"`, `STORAGE_LABEL_STREAM_CLOSED = "Stream rows closed"`, `STORAGE_LABEL_STREAM_SWEPT = "Stream rows marked incomplete"`, `STORAGE_LABEL_STALLED = "Audit writes stalled"`; append the four facts after the torn-entries one.
- **Validate**: `tests/test_storage_view.py tests/test_copy.py tests/test_admin_palette.py tests/test_chat_ui_startup_guard.py`

### Task 4: `.env.example`
- **Implement**: each variable with a comment line directly above the assignment, carrying the default and rule: the three `AUDIT_*` after `AUDIT_BUFFER_MAX_BYTES=` (`:345`), `MCP_AUDIT_DISCOVERY=false` after `MCP_ALLOWED_ORIGINS=` (`:301`; say it is ignored unless `MCP_ENABLED`). Leave `_MCP_VARS_IN_ORDER` ("nine") alone.

### Task 5: Tests (each modified assertion or list gets a `PRD-025 STORY-002` comment)
- `tests/test_config.py` (new block at the end): defaults (with `delenv`); stale 299, 0, -1 refused and 300 accepted; deadline -1, 0.5, 60.1, `nan`, `inf`, `-inf` refused and 0, 1, 5, 60 accepted; each message has the variable name and `Example`; warning via `caplog` with streaming off, none with streaming on or write-ahead off; `MCP_AUDIT_DISCOVERY=true` with `MCP_ENABLED=false` constructs; `.env.example` has each of the four with a comment and the default.
- `tests/test_storage_status.py`: add the four names to `_COUNTER_KEYS` (`:46-49`); one test that they are 0 after `_reset()`; one per function (`stream_rows_swept(3)` then `(2)` gives 5); extend the endpoint test (`:175`) to assert the four are 0 (the autouse `_fresh_storage_counters` gives the fresh state; `_forbid_driver` proves no database call).
- `tests/test_storage_view.py`: in `test_counters_and_keyed_rows` (`:108`) pass the four counts and assert their labels.
- `tests/test_copy.py`: add four asserts after `:464` and the four names to the census list after `"STORAGE_LABEL_TORN"` (`:636`).

## End-to-End Tests

- [ ] `TestClient(app).get("/storage/status")` with the admin token: 200, four new keys all 0 (the extended endpoint test).
- [ ] `AUDIT_STREAM_STALE_SECONDS=299 python -c "from app.config import settings"` fails naming the variable; `AUDIT_STREAM_WRITE_AHEAD=true` with streaming off prints the warning and exits 0.
- [ ] Console Storage view shows the four new rows (covered by `tests/test_storage_view.py`).

## Validation

Use `WT_PYTHON`, cwd = worktree, and this slot's libSQL URL (`SUBAGENT_BRIEF.md`).

```bash
"$WT_PYTHON" -c "from app.main import app; print('OK')"
PYTHONUTF8=1 "$WT_PYTHON" -m pytest -q -p no:cacheprovider tests/test_config.py tests/test_storage_status.py tests/test_storage_view.py tests/test_copy.py tests/test_admin_palette.py tests/test_chat_ui_startup_guard.py tests/test_untouched_app.py tests/test_mcp_docs.py tests/test_semantic_docs.py tests/test_providers_docs.py
```

## Risks

- The warning fires when `Settings()` is built at import, before any logging setup; Python's last-resort handler still prints it to stderr. Do not add logging configuration.
- A developer's `.env` or shell could set these variables; default tests use `_env_file=None` and `delenv`.

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 defaults | 1 | `test_config.py::test_audit_completeness_settings_default_off` |
| AC2 refused values | 1 | `test_config.py::test_audit_stream_stale_seconds_below_300_is_a_startup_error`, `::test_audit_write_deadline_out_of_range_is_a_startup_error` |
| AC3 warning, startup continues | 1 | `test_config.py::test_write_ahead_without_streaming_warns_and_starts` |
| AC4 four counters, 0, no DB | 2 | `test_storage_status.py::test_endpoint_returns_every_prd_key_for_the_admin_token` |
