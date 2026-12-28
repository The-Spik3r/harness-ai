---
story: STORY-005
prd: PRD-025
slug: stale-stream-sweep
title: "The stale-stream sweep, at boot and on the drainer thread"
type: NEW_CAPABILITY
complexity: small
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: the stale-stream sweep

## Summary

One function, `sweep_stale_stream_rows`, marks `open` rows older than the cutoff `incomplete`. It runs in `init_db()` (skipping locked rows) and on the journal drainer thread (every 60 s, breaker closed), both only with `AUDIT_STREAM_WRITE_AHEAD` on. No schema, setting, counter or route change: index, setting and `storage_counters.stream_rows_swept` already exist.

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-005-stale-stream-sweep.md`
- PRD: §6.3, §6.7, F7, D5, D13, §11
- Systems: `app/db/database.py`, `app/db/journal_drainer.py`

## Design Decisions

**Signatures** (`database.py`):
- `STALE_STREAM_ERROR = "stream not closed: the process ended or stalled after release (write-ahead row)"` (F7, verbatim).
- `sweep_stale_stream_rows(cutoff: str, message: str) -> int`: public, ungated (callers hold the switch), `_unit_of_work("sweep_stale_stream_rows", StatementKind.IDEMPOTENT, ...)`.
- `_sweep_stale_stream_rows(conn, cutoff, message, *, skip_locked=False) -> int`: the only place the SQL is written.
- `_stale_stream_cutoff() -> str`: UTC now minus `AUDIT_STREAM_STALE_SECONDS`, in `_TIMESTAMP_FORMAT`.
- `_report_swept(count)`: if `count > 0`, `storage_counters.stream_rows_swept(count)` and one INFO `stale stream sweep marked incomplete rows=%d`. Zero does nothing.

**Statement** (design point 1):
`UPDATE audit_logs SET stream_state='incomplete', error_message=%s WHERE stream_state='open' AND released_at < %s`. Strictly older. Touches nothing else. An `open` row with `released_at` NULL is never matched (STORY-006 must always set it, in `_TIMESTAMP_FORMAT`: the comparison is text).

**Count and retry.** The count is `cursor.rowcount` of the attempt that committed, returned from `fn`; nothing accumulates across attempts. After `OUTCOME_UNKNOWN` on a COMMIT that landed, the retry matches nothing and returns 0: the counter and log **under-report**, never double count. The rows are still right. Accepted; say so in the docstring. `_report_swept` runs outside the unit, after it returns.

**Concurrency** (design point 2; READ COMMITTED):
- Close vs sweep: a sweep that waits on a row lock re-evaluates the `WHERE` on the committed version, so a just-closed row is left alone.
- Two sweeps: the second waits, re-checks, counts 0 for the first's rows. They normally lock in the same order, but that is not guaranteed; a deadlock is aborted by PostgreSQL (40P01, `ROLLED_BACK`, `database.py:669`) and `_unit_of_work` retries it (`database.py:992`): absorbed, not prevented. A close holds one audit row lock, so it cannot form a cycle with a sweep.

**Boot** (design point 3). Inside `init_db()`'s transaction, after the dedup prune, only `if settings.AUDIT_STREAM_WRITE_AHEAD`. It uses `skip_locked=True`: `... WHERE id IN (SELECT id FROM audit_logs WHERE stream_state='open' AND released_at < %s FOR UPDATE SKIP LOCKED)`, mirroring the prune (`database.py:1356-1367`). It never waits for live traffic, so it cannot deadlock with it; a skipped row is caught 60 s later. This is the one variation on the point-1 statement (same predicate). It calls the private helper, not the public function: the boot path never meets `_unit_of_work` (D17; `test_db_resilience_retry.py`). `_report_swept` runs after the `with` block commits.

**Drainer** (design point 4). `_SWEEP_INTERVAL_SECONDS = 60.0`. `_run(journal, stop, clock=time.monotonic)` keeps `last` locally and after each `_tick`, unless `stop.is_set()`, calls `_sweep_if_due(last, clock) -> last`, in this order:
1. switch off → return (no clock read, no statement);
2. `database._storage_breaker.status().state != "closed"` → return. `status()` never moves the breaker; do **not** use `_storage_ready()`, which probes;
3. read clock; less than 60 s since `last` → return;
4. call the sweep inside `try/except Exception`, log `stale stream sweep failed error=<class name>` only; return `now` whether it worked or not.

It is independent of the journal's content. The thread already runs with an unused journal: `start()` is called unconditionally by both lifespans (`app/main.py:42`, `chat_ui/chat_ui/chat_ui.py:345`) and `_run` ticks every 1 s when empty. So no new thread (D13). The first tick sweeps at once. A failed sweep feeds the breaker through `_unit_of_work` (§6.7).

**Off** (design point 5): both call sites test the switch before computing a cutoff.

## Skills In Use

none (the only repo skill, `frontend-design`, does not apply).

## Patterns to Follow

| Category | Source | What to mirror |
|---|---|---|
| Idempotent UPDATE | `app/db/database.py:1805-1823` `mark_audit_log_failed` | inner `_op`, literal kind |
| SKIP LOCKED at boot | `app/db/database.py:1356-1367` | subselect and its comment |
| Never-raising tick | `app/db/journal_drainer.py` `_tick` | class name only in the log |
| Counter | `app/db/storage_counters.py:111` | already written |
| Two threads | `tests/test_db_concurrency.py:56-153` | `held`, `_second`, `_until_someone_waits` |
| Fake stop/clock | `tests/test_db_resilience_drain.py:98-112` | `_FakeStop` |
| Faults | `tests/db_faults.py`, fixture `faulty_db` | `Fault(op="commit", when="after", follows=...)` |

## Files to Change

| File | Action |
|---|---|
| `app/db/database.py` | UPDATE |
| `app/db/journal_drainer.py` | UPDATE |
| `tests/test_audit_stale_sweep.py` | CREATE |
| `tests/test_db_resilience_retry.py` | UPDATE (register) |

## Tasks

### Task 1: the sweep in `database.py`
Add the constant and the four functions above next to `mark_audit_log_failed`; docstrings cite PRD-025 F7, D5, §6.3 and state the under-report rule. In `init_db()`: `swept = 0` before the `with`; the gated `skip_locked=True` call last inside it; `_report_swept(swept)` after it. Add one docstring paragraph. Do not call `get_connection` from any new function.
**Validate**: `"$WT_PYTHON" -c "from app.main import app; print('OK')"`

### Task 2: the drainer tick
`import time`, `from app.config import settings`; constant, `_sweep_if_due`, `_run` change as above (`start()` unchanged: `clock` defaults). Update the module docstring: with the switch on, a statement every 60 s even with an empty journal, and never a breaker probe.
**Validate**: `tests/test_db_resilience_drain.py` passes unmodified.

### Task 3: register the function
`_EXPECTED_KINDS["sweep_stale_stream_rows"] = K.IDEMPOTENT`; count 48 → 49 with a PRD-025 STORY-005 comment. (STORY-004/010 may edit the same count: keep the sum at merge.)

### Task 4: `tests/test_audit_stale_sweep.py`
Set the env defaults as `test_db_concurrency.py` does; import `held`, `_second` from it and `_FakeStop` from the drain tests. Enable the switch with `monkeypatch.setattr(settings, ...)`. Seed through `insert_audit_log`; the held close is a raw `UPDATE ... SET stream_state='closed'` inside `database.get_connection()` (module attribute, so `held` can wrap it; no dependency on STORY-004).

db tests:
- `test_only_older_open_rows_become_incomplete`: older/newer/at-cutoff open, closed, incomplete, legacy; count; other columns unchanged; second run 0.
- `test_a_close_committing_while_the_sweep_waits_stays_closed`: two stale rows; returns 1.
- `test_two_sweeps_at_once_count_each_row_once`: counts sum to the number of rows.
- `test_a_deadlocked_sweep_is_retried`: `DEADLOCK` once on execute prefix `UPDATE audit_logs`.
- `test_a_lost_commit_answer_under_reports_and_never_double_counts`: `CONNECTION_LOST`, commit, `when="after"`; returns 0, rows incomplete, counter 0.
- `test_the_boot_sweeps_once_and_skips_a_locked_row`: `init_db()` returns while the close is held; other row swept; one log line.
- `test_switch_off_boot_issues_no_sweep`: no `UPDATE AUDIT_LOGS` in `faulty_db.calls`; `_stale_stream_cutoff` patched to raise.
- `test_a_sweep_that_changed_rows_logs_the_count_and_counts`: exact message, no error text or user; counter; second run adds neither.
- `test_the_real_drainer_thread_sweeps`: `journal_drainer.start(...)`, seed, poll with a 5 s deadline, `stop()`.

non-db (stub journal with `pending()` returning `[]`, sweep monkeypatched, fake clock):
- `test_the_sweep_runs_at_most_every_60_s_with_an_empty_journal`: clock 0, 1, 59.9, 60, 61 → two calls.
- `test_no_sweep_and_no_probe_while_the_breaker_is_not_closed`: breaker with injected clock, window elapsed; neither probe nor sweep called.
- `test_a_failing_sweep_is_logged_without_parameters_and_draining_goes_on`: secret in the exception absent from `caplog`; `drain_once` (patched) still called each tick.
- `test_switch_off_reads_no_clock_and_sweeps_nothing`: clock and sweep both raise if called.

## End-to-End Tests

- [ ] `TestClient(app)` lifespan with the switch on and a seeded stale row: the row reads `incomplete` (put it in the new file).
- The SIGKILL proof is STORY-013.

## Validation

As in the brief (`SUBAGENT_BRIEF.md`, "Running tests"), with `$WT_PYTHON`, two halves on the two servers:
- A: `test_audit_stale_sweep.py test_db_resilience_retry.py test_db_resilience_drain.py test_db_concurrency.py`
- B: `test_db.py test_audit_stream_columns.py test_db_resilience_release.py test_storage_status.py test_untouched_app.py`
- then `"$WT_PYTHON" -c "from app.main import app; print('OK')"`

## Acceptance Criteria → Tasks → Tests

| AC | Tasks | Test |
|---|---|---|
| AC1 only older open rows, count, idempotent | 1, 3 | `test_only_older_open_rows_become_incomplete` (+ the two-thread and fault tests) |
| AC2 drainer: 60 s, closed breaker, empty journal, failure | 2 | the first three non-db tests, `test_the_real_drainer_thread_sweeps` |
| AC3 boot sweep; off issues nothing | 1, 2 | `test_the_boot_sweeps_once...`, `test_switch_off_boot...`, `test_switch_off_reads_no_clock...` |
| AC4 one INFO line, counter, silence on 0 | 1 | `test_a_sweep_that_changed_rows_logs...` |

## Risks

- Under-report after a lost COMMIT answer (above): accepted.
- A drainer sweep waiting on a lock delays draining, bounded by the statement timeout.
- `scripts/manage_users.py` calls `init_db()`, so with the switch on it sweeps too: same idempotent boot path, intended.
