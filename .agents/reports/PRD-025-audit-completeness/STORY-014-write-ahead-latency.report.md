---
story: STORY-014
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-014-write-ahead-latency.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: 528d926
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-014: Measure the first-token cost of write-ahead

**Plan**: `.agents/plans/PRD-025-audit-completeness/completed/STORY-014-write-ahead-latency.plan.md`
**Epic Branch**: `epic/PRD-025-audit-completeness` (built on `wt/PRD-025/STORY-014`)
**Commit**: `528d926`

## Summary

`scripts/measure_write_ahead_latency.py` drives `run_conversation` with a scripted upstream and a timing sink, with `AUDIT_STREAM_WRITE_AHEAD` off and on interleaved plus one `insert_audit_log` per iteration, in a database of its own on a server it is told to use. It prints raw p50/p95, the added p95, the paired per-iteration difference, the target, the verdict and the host and server facts. No app code changed.

AC2 was closed by the orchestrator's final figures, below.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | The script | `scripts/measure_write_ahead_latency.py` | done |
| 2 | Tests and `db` registration | `tests/test_measure_write_ahead_latency.py`, `tests/conftest.py` | done |
| 3 | Report; the figures section was filled by the orchestrator | this file | done |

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
- [x] The report says met or missed against added p95 <= insert p95 + 2 ms, with the raw numbers and the host (waits for the section below)
- [x] The pure helpers pass without a database

## Final figures (orchestrator, machine otherwise idle)

Taken on 2026-12-27 against a throwaway durable server (`fsync=on`, the pinned `postgres:17.11`), with no other test run on the machine. Verdict: **MET** in-network, which is where Section 11 defines the target; from the Windows host it is missed by 1 ms, inside the noise.

| Run | Runs x reps | Median paired cost | Added p95 (median, min..max) | p95 insert + 2 ms, pooled | Margin (median, min..max) | Verdict |
|---|---|---|---|---|---|---|
| In-network container | 50 x 3 | 29.46 ms | 34.97 ms (32.54..86.15) | 68.03 ms | -15.53 ms (-20.80..-3.04) | MET (inside the noise) |
| In-network container | 200 x 3 | 30.15 ms | 42.59 ms (34.78..61.11) | 64.55 ms | -8.70 ms (-21.26..-7.71) | MET (inside the noise) |
| Windows host, port forward | 50 x 3 | 39.70 ms | 50.86 ms (47.69..51.76) | 49.85 ms | +1.01 ms (-9.46..3.08) | MISSED (inside the noise) |

All six in-network repetitions are under the budget. The switch costs about one durable commit per real-time answer: one `insert_audit_log` has a median of about 36 ms on this disk (Docker Desktop's WSL2 volume), so a server with a faster disk pays less. The figures say nothing about another host.

The container ran the existing application image with this worktree mounted read-only. Full output:

```text
Write-ahead: time to the first content chunk (PRD-025 STORY-014)
host: Windows 11 dev box, in-network container (node adf584f9b224) (Linux 6.18.33.2-microsoft-standard-WSL2, Python 3.11.18)
server: PostgreSQL 17.11 (Debian 17.11-1.pgdg13+2); fsync=on; synchronous_commit=on; full_page_writes=on
runs: 50 per arm x 3 repetitions, interleaved, 3 warm-up iterations discarded; upstream delay 5 ms
settings: DB_BOOTSTRAP_ENABLED=True STREAMING_ENABLED=True USAGE_LIMITS_ENABLED=True USAGE_REQUESTS_PER_MINUTE=*=1000000 USAGE_DAILY_TOKEN_BUDGET=*=1000000000 AUDIT_WRITE_DEADLINE_SECONDS=0 DUPLICATE_SEMANTIC_MODE=off PII_REDACTION_ENABLED=False
off/on = request start to first content chunk; insert = one insert_audit_log
  repetition 1
    off     n=50    p50=   38.73 ms  p95=   41.98 ms  max=   71.93 ms
    on      n=50    p50=   66.40 ms  p95=   76.94 ms  max=  110.96 ms
    insert  n=50    p50=   33.43 ms  p95=   36.01 ms  max=   66.75 ms
    added p95 (p95 on - p95 off) = 34.97 ms; budget (p95 insert + 2) = 38.01 ms
    paired on - off, same iteration: median = 27.74 ms; p95 = 40.13 ms
  repetition 2
    off     n=50    p50=   42.68 ms  p95=   56.05 ms  max=   64.95 ms
    on      n=50    p50=   77.37 ms  p95=   88.58 ms  max=  143.87 ms
    insert  n=50    p50=   37.05 ms  p95=   51.34 ms  max=   65.84 ms
    added p95 (p95 on - p95 off) = 32.54 ms; budget (p95 insert + 2) = 53.34 ms
    paired on - off, same iteration: median = 31.45 ms; p95 = 43.00 ms
  repetition 3
    off     n=50    p50=   42.06 ms  p95=   83.69 ms  max=  193.94 ms
    on      n=50    p50=   77.61 ms  p95=  169.84 ms  max=  221.28 ms
    insert  n=50    p50=   36.25 ms  p95=   99.68 ms  max=  154.89 ms
    added p95 (p95 on - p95 off) = 86.15 ms; budget (p95 insert + 2) = 101.68 ms
    paired on - off, same iteration: median = 32.99 ms; p95 = 81.97 ms
  pooled
    off     n=150   p50=   41.20 ms  p95=   72.74 ms  max=  193.94 ms
    on      n=150   p50=   66.44 ms  p95=  132.92 ms  max=  221.28 ms
    insert  n=150   p50=   35.20 ms  p95=   66.03 ms  max=  154.89 ms
    added p95 (p95 on - p95 off) = 60.18 ms; budget (p95 insert + 2) = 68.03 ms
    paired on - off, same iteration: median = 29.46 ms; p95 = 61.78 ms
added p95 over 3 repetitions: median = 34.97 ms; min = 32.54 ms; max = 86.15 ms
target: added p95 <= insert p95 + 2 ms; margin (added - budget): median = -15.53 ms; min = -20.80 ms; max = -3.04 ms
verdict: MET (inside the noise)
```

```text
Write-ahead: time to the first content chunk (PRD-025 STORY-014)
host: Windows 11 dev box, in-network container (node 859e9ddbb60d) (Linux 6.18.33.2-microsoft-standard-WSL2, Python 3.11.18)
server: PostgreSQL 17.11 (Debian 17.11-1.pgdg13+2); fsync=on; synchronous_commit=on; full_page_writes=on
runs: 200 per arm x 3 repetitions, interleaved, 3 warm-up iterations discarded; upstream delay 5 ms
settings: DB_BOOTSTRAP_ENABLED=True STREAMING_ENABLED=True USAGE_LIMITS_ENABLED=True USAGE_REQUESTS_PER_MINUTE=*=1000000 USAGE_DAILY_TOKEN_BUDGET=*=1000000000 AUDIT_WRITE_DEADLINE_SECONDS=0 DUPLICATE_SEMANTIC_MODE=off PII_REDACTION_ENABLED=False
off/on = request start to first content chunk; insert = one insert_audit_log
  repetition 1
    off     n=200   p50=   41.78 ms  p95=   71.66 ms  max=  138.03 ms
    on      n=200   p50=   66.53 ms  p95=  132.77 ms  max=  378.32 ms
    insert  n=200   p50=   35.58 ms  p95=   66.82 ms  max=  209.76 ms
    added p95 (p95 on - p95 off) = 61.11 ms; budget (p95 insert + 2) = 68.82 ms
    paired on - off, same iteration: median = 29.48 ms; p95 = 74.22 ms
  repetition 2
    off     n=200   p50=   42.34 ms  p95=   66.82 ms  max=  116.59 ms
    on      n=200   p50=   66.50 ms  p95=  109.42 ms  max=  209.77 ms
    insert  n=200   p50=   36.48 ms  p95=   49.29 ms  max=   77.36 ms
    added p95 (p95 on - p95 off) = 42.59 ms; budget (p95 insert + 2) = 51.29 ms
    paired on - off, same iteration: median = 30.78 ms; p95 = 60.86 ms
  repetition 3
    off     n=200   p50=   41.33 ms  p95=   68.10 ms  max=   83.40 ms
    on      n=200   p50=   66.46 ms  p95=  102.89 ms  max=  143.53 ms
    insert  n=200   p50=   35.37 ms  p95=   54.04 ms  max=   87.57 ms
    added p95 (p95 on - p95 off) = 34.78 ms; budget (p95 insert + 2) = 56.04 ms
    paired on - off, same iteration: median = 29.70 ms; p95 = 61.23 ms
  pooled
    off     n=600   p50=   41.83 ms  p95=   71.54 ms  max=  138.03 ms
    on      n=600   p50=   66.51 ms  p95=  114.86 ms  max=  378.32 ms
    insert  n=600   p50=   35.92 ms  p95=   62.55 ms  max=  209.76 ms
    added p95 (p95 on - p95 off) = 43.32 ms; budget (p95 insert + 2) = 64.55 ms
    paired on - off, same iteration: median = 30.15 ms; p95 = 68.79 ms
added p95 over 3 repetitions: median = 42.59 ms; min = 34.78 ms; max = 61.11 ms
target: added p95 <= insert p95 + 2 ms; margin (added - budget): median = -8.70 ms; min = -21.26 ms; max = -7.71 ms
verdict: MET (inside the noise)
```

```text
Write-ahead: time to the first content chunk (PRD-025 STORY-014)
host: Windows 11 dev box, Docker Desktop port forward (node redacted) (Windows 11, Python 3.12.10)
server: PostgreSQL 17.11 (Debian 17.11-1.pgdg13+2); fsync=on; synchronous_commit=on; full_page_writes=on
runs: 50 per arm x 3 repetitions, interleaved, 3 warm-up iterations discarded; upstream delay 5 ms
settings: DB_BOOTSTRAP_ENABLED=True STREAMING_ENABLED=True USAGE_LIMITS_ENABLED=True USAGE_REQUESTS_PER_MINUTE=*=1000000 USAGE_DAILY_TOKEN_BUDGET=*=1000000000 AUDIT_WRITE_DEADLINE_SECONDS=0 DUPLICATE_SEMANTIC_MODE=off PII_REDACTION_ENABLED=False
off/on = request start to first content chunk; insert = one insert_audit_log
  repetition 1
    off     n=50    p50=   45.97 ms  p95=   48.52 ms  max=   74.27 ms
    on      n=50    p50=   88.53 ms  p95=   99.37 ms  max=  132.81 ms
    insert  n=50    p50=   38.50 ms  p95=   47.85 ms  max=   66.36 ms
    added p95 (p95 on - p95 off) = 50.86 ms; budget (p95 insert + 2) = 49.85 ms
    paired on - off, same iteration: median = 42.38 ms; p95 = 53.88 ms
  repetition 2
    off     n=50    p50=   40.77 ms  p95=   63.03 ms  max=   73.69 ms
    on      n=50    p50=   77.47 ms  p95=  110.72 ms  max=  124.37 ms
    insert  n=50    p50=   33.03 ms  p95=   55.14 ms  max=   55.87 ms
    added p95 (p95 on - p95 off) = 47.69 ms; budget (p95 insert + 2) = 57.14 ms
    paired on - off, same iteration: median = 36.89 ms; p95 = 58.54 ms
  repetition 3
    off     n=50    p50=   43.36 ms  p95=   73.77 ms  max=   74.20 ms
    on      n=50    p50=   77.53 ms  p95=  125.53 ms  max=  155.87 ms
    insert  n=50    p50=   35.94 ms  p95=   46.68 ms  max=  132.74 ms
    added p95 (p95 on - p95 off) = 51.76 ms; budget (p95 insert + 2) = 48.68 ms
    paired on - off, same iteration: median = 39.66 ms; p95 = 81.15 ms
  pooled
    off     n=150   p50=   43.54 ms  p95=   63.03 ms  max=   74.27 ms
    on      n=150   p50=   77.59 ms  p95=  110.75 ms  max=  155.87 ms
    insert  n=150   p50=   35.82 ms  p95=   47.85 ms  max=  132.74 ms
    added p95 (p95 on - p95 off) = 47.71 ms; budget (p95 insert + 2) = 49.85 ms
    paired on - off, same iteration: median = 39.70 ms; p95 = 65.99 ms
added p95 over 3 repetitions: median = 50.86 ms; min = 47.69 ms; max = 51.76 ms
target: added p95 <= insert p95 + 2 ms; margin (added - budget): median = 1.01 ms; min = -9.46 ms; max = 3.08 ms
verdict: MISSED (inside the noise)
```
