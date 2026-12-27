---
story: STORY-014
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-014-write-ahead-latency.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: pending
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-014: Measure the first-token cost of write-ahead

**Plan**: `.agents/plans/PRD-025-audit-completeness/completed/STORY-014-write-ahead-latency.plan.md`
**Epic Branch**: `epic/PRD-025-audit-completeness` (built on `wt/PRD-025/STORY-014`)
**Commit**: `pending`

## Summary

`scripts/measure_write_ahead_latency.py` drives `run_conversation` with a scripted upstream and a timing sink, with `AUDIT_STREAM_WRITE_AHEAD` off and on interleaved plus one `insert_audit_log` per iteration, in a database of its own on a server it is told to use. It prints raw p50/p95, the added p95, the paired per-iteration difference, the target, the verdict and the host and server facts. No app code changed.

AC2 is open: the final figures are the orchestrator's, below.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | The script | `scripts/measure_write_ahead_latency.py` | done |
| 2 | Tests and `db` registration | `tests/test_measure_write_ahead_latency.py`, `tests/conftest.py` | done |
| 3 | Report, with the figures section pending | this file | done |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| New tests, `test_db_isolation_harness.py`, `test_db_in_network_script.py`, `test_postgres_pin.py` | 79 passed, 0 failed, 0 skipped |
| `-m "not db"` on the new file, with an unreachable server URL | 15 passed, 1 deselected |
| E2E: script against the slot server | exit 0, 15 s, three repetitions, verdict line marked NOT REPRESENTATIVE (`fsync=off`), no leftover database |
| E2E: no flag and no `HARNESS_TEST_DATABASE_URL` | exit 2 |
| Full suite | GitHub CI on push (user decision) |

The check run shows only that the script works: the server had `fsync=off` and other agents were running tests on the machine. Its figures are not recorded here.

Not run: the durable-server run and the in-network run (the orchestrator's). The in-network commands in the script's docstring have not been executed.

## Files Changed

| File | Action |
|------|--------|
| `scripts/measure_write_ahead_latency.py` | CREATE |
| `tests/test_measure_write_ahead_latency.py` | CREATE |
| `tests/conftest.py` | UPDATE (one `_DB_NODEIDS` entry) |

## Deviations from Plan

- The report also prints, per repetition and pooled, the median and p95 of the per-iteration difference (on minus off), as the orchestrator asked. The verdict stays on the PRD's definition.
- The script checks `current_database()` on the URL it built before writing: a `dbname=` in the URL's query would otherwise lead to a database it did not create.
- `DB_BOOTSTRAP_ENABLED=True` is pinned too, so a shell that disables the bootstrap cannot leave the new database without a schema.
- One `on` request runs before the three warm-up iterations, to supply the `open` row the insert arm repeats.
- `tests/test_postgres_pin.py` was added to the targeted run: it scans `scripts/*.py` for the image digest the docstring names.

## Tests Written

`tests/test_measure_write_ahead_latency.py`: nearest-rank percentile; verdict met, missed, boundary, inside and outside the noise, fewer than 50 runs; report facts, raw figures, paired difference, NOT REPRESENTATIVE, ASCII; only a named server is taken; exit 2; import opens no pool; one short `db` run that drops its database.

## Acceptance Criteria

- [x] p50/p95 time to first content chunk on and off over 50 runs each, interleaved, and p50/p95 of one `insert_audit_log` on the same host
- [ ] The report says met or missed against added p95 <= insert p95 + 2 ms, with the raw numbers and the host (waits for the section below)
- [x] The pure helpers pass without a database

## Final figures (orchestrator, machine otherwise idle)

PENDING-ORCHESTRATOR: paste the script's full output here (durable server, fsync=on); verdict: MET | MISSED
