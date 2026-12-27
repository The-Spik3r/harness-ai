---
story: STORY-005
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-005-stale-stream-sweep.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: pending
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-005: The stale-stream sweep, at boot and on the drainer thread

## Summary

`sweep_stale_stream_rows` marks `open` rows released before the cutoff `incomplete`. It runs in `init_db()` (skipping locked rows) and on the journal drainer thread (at most every 60 s, breaker closed), both only with `AUDIT_STREAM_WRITE_AHEAD` on. No schema, setting or route change.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Sweep, constant, cutoff, report, boot call | `app/db/database.py` | ✅ |
| 2 | Drainer tick | `app/db/journal_drainer.py` | ✅ |
| 3 | Register the function (48 → 49) | `tests/test_db_resilience_retry.py` | ✅ |
| 4 | Tests | `tests/test_audit_stale_sweep.py` | ✅ |

## Validation Results

| Check | Result |
|-------|--------|
| App import (with test env variables) | ✅ |
| Frontend lint | not applicable |
| Server A: stale sweep, resilience retry, resilience drain, concurrency | ✅ 137 passed |
| Server B: db, audit stream columns, resilience release, storage status, untouched app, two-instance smoke | ✅ 379 passed |
| Server A: resilience mvp, overlay, write_id | ✅ 65 passed |
| Two-thread tests, 5 runs | ✅ 4/4 each run |
| E2E: app lifespan with a seeded stale row (`TestClient`) | ✅ |
| Full suite | GitHub CI on push (user decision) |

## Deviations from Plan

- The lifespan test sets `RBAC_ENABLED=false`: the lifespan otherwise refuses to start with no user.
- `tests/test_two_instance_smoke.py` and the mvp, overlay and write_id files were run too.

## Tests Written

`tests/test_audit_stale_sweep.py`, 14 tests: the statement (older `open` rows only, idempotent), a close racing the sweep, two sweeps at once, deadlock retry, lost COMMIT answer, log and counter, boot with a locked row, boot with the switch off, the real drainer thread, the app lifespan, and the drainer loop (60 s interval, breaker not closed, failing sweep, switch off).

## Acceptance Criteria

- [x] Only older `open` rows become `incomplete`, the count is returned, a second run returns 0
- [x] Drainer: at most every 60 s, closed breaker only, empty journal, a failure neither kills the thread nor stops draining
- [x] Switch on, `init_db()` sweeps once; off, neither path issues a statement
- [x] One INFO line with the count only and `stream_rows_swept`; nothing on 0

## Known limit

A COMMIT that lands but whose answer is lost makes the retry return 0, so the counter and log under-report. The rows are right.
