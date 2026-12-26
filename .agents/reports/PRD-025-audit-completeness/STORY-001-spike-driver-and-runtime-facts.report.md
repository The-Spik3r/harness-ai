---
story: STORY-001
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-001-spike-driver-and-runtime-facts.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: 7906837
status: COMPLETE
completed: 2026-12-26
---

# Implementation Report — STORY-001: Spike: upsert WHERE, racing keyed inserts, generator close, kill mid-stream

## Summary

Research only. The findings are in `.agents/spikes/PRD-025-driver-and-runtime.md`. STORY-009's design cannot work as
written (the driver holds the GIL), and threads share one transaction through the shared client.

## Tasks Completed

| # | Task | Status |
|---|---|---|
| 1 | Upsert matrix, plus the full-column suffix | done |
| 2 | Racing inserts, GIL heartbeat, shared transaction, out-of-process alternatives | done |
| 3 | Generator close and timeout | done |
| 4 | Kill mid-stream (Windows) | done; Linux not verified |
| 5 | Insert latency | done, under load |
| 6 | Report and cleanup | done |

## Validation Results

| Check | Result |
|---|---|
| Backend import | OK |
| Tests | none run: no code or test file changed. Full suite: GitHub CI on push (user decision) |
| E2E | kill probe: 6/6 killed runs left 0 rows, 1/1 control left 1 row |
| Cleanup | tables dropped on :8100 and :8110; containers running, not paused; own stray stub process stopped |

## Files Changed

`.agents/spikes/PRD-025-driver-and-runtime.md` (new), this report, the archived plan, the story file and the index.

## Deviations from Plan

- Added probes: fetch / rollback / connect GIL cells, the direct `fut.result(timeout=)` run, the out-of-process
  alternatives, the shared-transaction cells, the Anthropic disconnect cell, the commit / execute latency split.
- The Task 2 control (B in a separate process) was also run with a different key.
- `storage_status()` counters and `sys._current_frames()` were not recorded per variant; retry log lines and
  `faulthandler` dumps were used instead.
- The idle-probe side of Task 2 (client idle 5 s or more before A) was not run.

## Acceptance Criteria

- [x] AC1 upsert `WHERE` true / false / no conflict: spike section 1
- [x] AC2 racing keyed inserts: section 2
- [x] AC3 `.close()` and timeouts: section 3
- [x] AC4 kill on Windows, Linux differences (Linux itself not run): section 4
- [x] AC5 verdicts and p50/p95: section 5 and the table
