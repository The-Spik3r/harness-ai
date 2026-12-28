---
story: STORY-012
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-012-audit-visibility.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: bc7153c
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-012: Stream state in GET /audit and the Register

## Summary

`GET /audit` returns `stream_state`, `released_at`, `reasoning_hash`, `reasoning_chars`, and
`stream_owner` for `audit:read:all` only (the key is absent otherwise). `?stream_state=` filters
exactly, ANDed with the scope and the other filters. The Register shows `OPEN` / `INCOMPLETE` beside
`LIVE`, and an open row no longer reads as a fault.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Filter in the audit readers | `app/db/database.py` | ✅ |
| 2 | Fields, serializer, query parameter | `app/models/schemas.py`, `app/routers/admin.py` | ✅ |
| 3 | Verdict, row field, copy, marks | `chat_ui/chat_ui/` | ✅ |
| 4 | Guards | `tests/` | ✅ |
| 5 | Tests and visual check | `tests/test_audit_visibility.py` | ✅ |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | ✅ |
| Full suite | GitHub CI on push (user decision) |
| Targeted, server A (audit, schema, db, retry, invariance, redaction, untouched app) | 487 passed |
| Targeted, server B (admin, register, render, copy, palette, contrast, startup guard) | 655 passed, 1 failed (a test stub without `stream_state`) |
| `tests/test_register.py` after adding the attribute | 213 passed |
| Visual check | ✅ headless Chrome, temporary profile, 360 / 768 / 1440 px, light and dark |

## Visual check

Seeded on server B: a legacy row, `closed`, two `open` (one with a long user and model) and one
swept to `incomplete`. At every width and in both schemes each verdict cell has
`scrollWidth == clientWidth` (120 px). Open rows show `LIVE OPEN` with no verdict word or stamp; the
incomplete row shows `fault LIVE` then `INCOMPLETE` on a second line (35 px in a 36 px row: it fits,
with little air). `closed` and legacy rows show no mark.

**Not met from the plan's step 5:** at 360 px the page scrolls sideways (`scrollWidth` 420). The
elements past the edge are the masthead's view links, which this story does not touch.

The console needed an active user in the database to start (RBAC bootstrap); the plan's steps did
not say so. The run rewrote `chat_ui/reflex.lock`, which was restored.

## Files Changed

`app/db/database.py`, `app/models/schemas.py`, `app/routers/admin.py`,
`chat_ui/chat_ui/{admin_formatting,admin_models,admin_copy}.py`,
`chat_ui/chat_ui/components/register.py`, nine test files, and the new
`tests/test_audit_visibility.py`.

## Deviations from Plan

- `_AttemptLog` is in `tests/test_register.py`, not `tests/test_admin_formatting.py`; a second stub
  there (`_Log`) needed the same attribute.

## Tests Written

| Test File | Test Cases |
|-----------|------------|
| `tests/test_audit_visibility.py` | four fields and nulls; exact filter per state; own scope; 422; `stream_owner` present/absent; OpenAPI |
| `tests/test_admin_formatting.py` | open is not a fault; incomplete/closed/legacy unchanged; row carries the state |
| `tests/test_register.py` | marks are words beside LIVE; cell wraps |
| `tests/test_admin_state.py` | an open row passes no verdict chip |

## Acceptance Criteria

- [x] Entries carry the four fields, null without them
- [x] `?stream_state=` is exact and ANDed; any other value is 422
- [x] `stream_owner` for `audit:read:all`; key absent with `audit:read:own`
- [x] `OPEN` amber and `INCOMPLETE` red beside `LIVE`, legible at 360 px; none on `closed` and legacy rows
