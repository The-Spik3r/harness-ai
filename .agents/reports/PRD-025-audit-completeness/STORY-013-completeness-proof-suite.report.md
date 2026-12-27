---
story: STORY-013
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-013-completeness-proof-suite.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: pending
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-013: Off-is-today replay, kill-mid-stream e2e and the T4 window

## Summary

Tests only; no `app/` change. A replay of nine request types pinned to `origin/main`, a
kill-mid-stream e2e (20 `/v1`, 20 chat sink, plus a switch-off control) and a measurement
of the T4 window on a paused server.

## Files Changed

| File | Action |
|------|--------|
| `tests/test_audit_completeness_off_is_today.py` | CREATE |
| `tests/e2e/test_kill_mid_stream.py` | CREATE |
| `tests/e2e/_kill_chat_child.py` | CREATE |
| `tests/test_audit_t4_window_chaos.py` | CREATE |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| Replay on the extracted `origin/main` tree (`e0ac8b3`) | 9 passed, 1 failed: `test_the_switches_default_to_off`, expected there (`main` has none of the settings) |
| Replay on HEAD | 10 passed |
| Replay, both e2e/chaos files (default, skipped), marker tests, `test_postgres_pin.py`, `test_e2e_live.py`, `test_query_pipeline_audit_fields.py`, `test_query_pipeline_reasoning_evidence.py` | 135 passed, 6 skipped |
| `test_audit_write_ahead_differential.py` | 5 passed |
| `--run-e2e test_kill_mid_stream.py` | 5 passed in 91 s: `/v1` 20 of 20, chat sink 20 of 20, all 40 `incomplete` after the sweep, controls left no row |
| Mutation: write-ahead skipped in `query_pipeline.py` (reverted) | 3 failed ("0 of 20 runs left one open row", both ingresses, and the sweep test), 2 controls passed |
| `--run-chaos test_audit_t4_window_chaos.py`, alone, `harness-pg-wt-0` | 1 passed; container left running, not paused |
| Full suite | GitHub CI on push (user decision) |

The pin was recorded twice on `main`, identical both times. `main` and HEAD issue the same
statements and rows for all nine request types once the five new columns are removed from
the audit INSERT.

## For STORY-015

**T4 window** (recovery of a paused server to the last drained row, 20 journaled rows,
local container, one instance):

| Unpaused after the last append | 0 s | 2.5 s | 5 s | 7.5 s | 10 s |
|---|---|---|---|---|---|
| Window | 6.750 s | 4.609 s | 2.078 s | 0.328 s | 0.313 s |

Min 0.313 s, median 2.078 s, max 6.750 s. It is mostly what is left of the breaker's 10 s
open period; the drain of 20 rows is about 0.3 s. It grows with the backlog (one
transaction per row and a 10 ms yield).

- Recommended `AUDIT_WRITE_DEADLINE_SECONDS` is 2.
- After a deadline expiry whose journal append also fails, the request is refused but the
  abandoned insert can still land as a success.
- A refused write-ahead spends upstream tokens that are not charged.
- The catalogue digest does not cover `inputSchema`.
- `[DONE]` follows the write-ahead error only.
- `reasoning_hash` and `reasoning_chars` have no switch (D9): with every switch off, a
  request that delivers reasoning writes them, unlike `main`. No replayed type delivers
  reasoning.

## Deviations from Plan

- AC1 is equality modulo the five-column INSERT normalisation (the plan's design decision).
- The defaults test covers the three switches that exist. PRD-025 says "four switches";
  Section 9.3 names those three and `AUDIT_STREAM_STALE_SECONDS`.
- `progress-only` streams upstream (PRD-021 D13), so its stub is `stream_upstream`, not
  the buffered call.
- AC2 is proven by the existing differential, which also excludes `timestamp`, `write_id`,
  `request_id` and `completion_id` (minted per run).

## Acceptance Criteria

- [x] Statement list per type equals the pinned `main` list; `mcp_discovery` and the five columns stay empty
- [x] Switch on and off differ only in the excluded columns (existing differential)
- [x] 40 of 40 kills leave one `open` row, `incomplete` after a forced-clock sweep
- [x] Recovery-to-last-drain figure recorded above
