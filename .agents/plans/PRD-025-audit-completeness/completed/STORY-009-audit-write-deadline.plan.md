---
story: STORY-009
prd: PRD-025
slug: audit-write-deadline
title: A stalled audit write is journaled after a deadline
type: ENHANCEMENT
complexity: medium
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: A stalled audit write is journaled after a deadline

## Summary

A new helper, `app/services/audit_deadline.py`, runs one audit insert on a lazy bounded executor and waits at most `AUDIT_WRITE_DEADLINE_SECONDS`. On expiry it raises a `StorageUnavailableError` subclass, so the existing journal arms of `log_query` and `record(audit_ref=…)` handle it unchanged. The late landing is already harmless through the `write_id` keys; no SQL or journal change.

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-009-audit-write-deadline.md`
- PRD sections used: §6.4, §6.6, §6.7, F3, D7, OD3, OD4, T7, T8
- Systems: services (audit), config, lifespan shutdown

## Design Decisions

- **Helper.** `write_with_deadline(write: Callable[[], T], *, write_id: str, user_id: str) -> T`; `class AuditWriteStalled(StorageUnavailableError)` raised with `retry_after_seconds=1`. Deadline `0`: `return write()` first thing, no lock, no executor. Else get-or-create the executor (`max_workers=settings.PIPELINE_MAX_WORKERS`, `thread_name_prefix="audit-write"`) and `submit` **under one lock**, so `shutdown()` cannot fall between them. Wait with `concurrent.futures.wait([fut], timeout)` (not `result(timeout)`, so a `TimeoutError` raised by the write is never read as expiry); done → `fut.result()`, which returns or raises as today.
- **Callers.** `log_query` (`audit_logger.py:254`) and only the `audit_ref` insert in `record` (`action_audit.py:383`). The `mcp=` branch (`:364-368`) and the no-ref branch (`:378`) stay direct calls. No `copy_context`: `app/` has no contextvars or thread-locals.
- **Expiry.** `fut.cancel()`; `storage_counters.audit_write_stalled()` once; `WARNING "audit write stalled past deadline: user_id=%s write_id=%s seconds=%s"`; raise. The arm then journals (with decisions), logs its own "journaled" WARNING and returns `AuditRef(None, write_id)` / `[]`. The breaker is not told (OD4). A failed append raises `AuditUnavailableError` as today (the stall is already counted).
- **Insert finishes between timeout and cancel.** `cancel()` returns False and **expiry still wins**: no `done()` re-check, one path. Either is right: the row is in the database under `write_id`, the drain's keyed insert is a no-op, and decisions (which ride in the entry, since the pipeline skips `record` for a null `audit_id`, `query_pipeline.py:2100`) are linked to the id the drain reads back. The cost of this choice is `audit_id: null` on a committed row (O2 already allows it) and no semantic-tier embedding for it.
- **Abandoned call's exception.** When `cancel()` is False, `fut.add_done_callback(...)` (runs at once if already done): `fut.exception()`, and if not None `WARNING "abandoned audit write failed: write_id=%s error=%s"` with `type(exc).__name__` only. Nothing is raised elsewhere. The call itself may still tell the breaker its own failure through `_unit_of_work`; that is the call reporting, not the expiry.
- **Late landing**, per row kind (the abandoned thread runs only the insert: it journals and counts nothing):

| Write | Late commit before drain | After drain | Why |
|---|---|---|---|
| plain | drain: `DO NOTHING`, reads id, inserts decisions keyed | late: `DO NOTHING` | `_ON_WRITE_ID_CONFLICT`, `_keyed_row_id` |
| `open` | drain no-op | late no-op; never reverts `closed` | `open` is always `DO NOTHING` |
| `closed` | late overwrites `open`/`incomplete`; drain no-op | late no-op (WHERE excludes `closed`), `SELECT id` | `_ON_WRITE_ID_CLOSE` (`database.py:1466`) |
| decisions-only | drain: each `write_id:i` `DO NOTHING` | same for late | `_insert_action_decision_rows` |

  Expired `open` then `closed` journaled: `_supersedes` (`audit_journal.py:190`) retires the pending `open`; a late `open` still cannot overwrite. A decisions-only entry under the row's key can only supersede a pending `open` (the row committed). If late and drain overlap uncommitted, PostgreSQL makes the second wait on the unique key then skip; if that wait times out, the entry stays pending and is retried. Same insertion order, so no deadlock. `_count_stream_row` stays in `log_query`'s two exits: once per call.
- **Threads and connections.** An abandoned call ends by its own limits (about 6 s on a paused server; pool wait, connect and each statement are each bounded; no retry starts after 2 s). Until then it holds a thread and at most one connection: ≤ `PIPELINE_MAX_WORKERS` of the pool's `W + 4`. **All threads stalled:** new submissions wait out the deadline, `cancel()` succeeds, the entry is journaled and the write never runs (the inert queue item is dropped when a worker pops it). **Pool exhausted:** the executor thread waits in `_Pool.acquire` (≤ `DB_CONNECT_TIMEOUT_SECONDS`, 5 s); with a shorter deadline the entry is journaled, and the call later either fails `_PoolExhausted` (logged by class) or lands as a keyed no-op. Pipeline pre-reads meanwhile fail as they do today.
- **Shutdown.** `audit_deadline.shutdown()`: swap the global to None, `shutdown(wait=False, cancel_futures=True)`. Called at the end of `pipeline_executor.shutdown()`, which covers both lifespans (`app/main.py:48`, `chat_ui/chat_ui/chat_ui.py:364`). Interpreter exit joins the running threads, at most `W` calls each bounded as above; that bound is the DB timeouts, nothing can interrupt the call. No entry is lost: every waiter appends on its own thread before returning. A `submit` that raises `RuntimeError` (a pipeline thread still finishing after interpreter shutdown began) falls back to `write()` directly, so the row is not lost.
- **Tests reset** with `audit_deadline._reset_for_tests()` (`shutdown(wait=True, cancel_futures=True)`, global None), from a fixture in the new test file that first releases every blocking Event.

## Skills In Use

None (`skills: []`; no `.agents/skills` entry applies).

## Patterns to Follow

| Category | Source | What to mirror |
|---|---|---|
| Lazy executor + lock | `app/services/pipeline_executor.py:30-43,59-65` | never at import; idempotent shutdown |
| Abandoned future | `app/db/database.py:949-964` | warn and leave it running |
| Journal arm | `audit_logger.py:253-269`, `action_audit.py:382-404` | unchanged `except` |
| Log by class only | `app/db/journal_drainer.py` `drain_once` | `type(exc).__name__` |
| Tests | `tests/test_db_resilience_release.py:184-396`, `tests/test_audit_keyed_close.py` | journal fixture, `pipeline_stubs`, orderings |
| Chaos | `tests/test_db_resilience_chaos.py:114-147` | `_docker`, `_test_server` |

## Files to Change

| File | Action | Purpose |
|---|---|---|
| `app/services/audit_deadline.py` | CREATE | helper, executor, shutdown |
| `app/services/audit_logger.py` | UPDATE | wrap the insert |
| `app/services/action_audit.py` | UPDATE | wrap the `audit_ref` insert; docstring |
| `app/services/pipeline_executor.py` | UPDATE | shut the audit executor down too |
| `app/config.py`, `.env.example` | UPDATE | recommend 2 s (default stays 0) |
| `tests/test_audit_write_deadline.py` | CREATE | pure and `db` tests |
| `tests/test_db_resilience_chaos.py` | UPDATE | one added chaos test |

## Tasks

### Task 1: the helper
- **File**: `app/services/audit_deadline.py` (CREATE)
- **Implement**: as in Design Decisions; docstring cites PRD-025 D7, OD4, T7, T8.
- **Validate**: `"$WT_PYTHON" -c "from app.main import app; print('OK')"`

### Task 2: wire the callers and shutdown
- **Files**: `audit_logger.py`, `action_audit.py`, `pipeline_executor.py`
- **Implement**: `write_with_deadline(lambda: insert_audit_log(entry), write_id=entry.write_id, user_id=user_id)` (the lambda keeps the module global patchable); same for `insert_action_decisions(rows)` with `audit_ref.write_id`, `identity.user_id`. Call `audit_deadline.shutdown()` after the pipeline executor's, also when that one was never created. Extend `record`'s O8 docstring paragraph.
- **Validate**: `tests/test_audit_logger.py tests/test_action_audit.py tests/test_db_resilience_release.py tests/test_pipeline_concurrency.py`

### Task 3: the recommended value
- **Files**: `app/config.py:599-602,968-978`, `.env.example:374-377`
- **Implement**: comment, error message and example say 2 (below the ~6 s the call takes to fail by itself). PRD OD3/§9.3 say 5; the orchestrator note in the story supersedes (report it; docs stories pick it up).
- **Validate**: `tests/test_config.py`

### Task 4: tests
- **File**: `tests/test_audit_write_deadline.py` (CREATE). Set `settings.AUDIT_WRITE_DEADLINE_SECONDS` by `monkeypatch` (0.05-0.2; the validator runs only at construction). The blocking fake waits on an Event, then calls the **real** insert, so the late landing is real. Cases:
  - expiry for `log_query` with decisions, and for `record(audit_ref=)`: entry, WARNING, counter 1, returns;
  - late landing before and after `drain_once`, for plain+decisions, `open`, `closed`, decisions-only; expired `open` after a committed `closed` leaves `closed`; one row per `write_id`;
  - finished between timeout and cancel (fake `wait` that lets it finish, returns not-done);
  - abandoned exception: class name logged, its message absent;
  - journal append fails → `AuditUnavailableError`;
  - `mcp=` write blocked past the deadline in a second thread: not returned, journal empty, counter 0; returns after release;
  - deadline 0: caller's thread, `_executor is None`, no `audit-write` thread; healthy with it on: nothing journaled;
  - **all threads stalled** (`PIPELINE_MAX_WORKERS=1`): second write journaled, its fake never called after release;
  - `submit` raising `RuntimeError` runs on the caller's thread; `pipeline_executor.shutdown()` drops the audit executor and returns while a write is still blocked;
  - stream counters: one count when expired and then landed.
- **Validate**: `tests/test_audit_write_deadline.py tests/test_audit_keyed_close.py tests/test_storage_status.py tests/test_untouched_app.py`

### Task 5: chaos test
- **File**: `tests/test_db_resilience_chaos.py` (add only; `parametrize("run", range(5))`)
- **Implement**: skip unless `HARNESS_TEST_PG_CONTAINER` is **set** (no `harness-pg-test` default for this test) and `docker port` of it matches `DATABASE_URL`'s port. Deadline 2, default statement timeout; stub the upstream; open a journal without the drainer. Wrap `query_pipeline.log_query` so the success call runs `docker pause`, takes `t0`, then calls the real one. POST `/query`; assert 200, `audit_id` null, elapsed from `t0` < 2.5 s. `docker unpause` in `finally`, at once; then `_wait_ready`, `_reset_for_tests()` (joins the late call), `drain_once`; `COUNT(*) WHERE write_id = %s` is 1.
- **Validate** (alone, own server): `HARNESS_TEST_PG_CONTAINER=harness-pg-wt-1 … pytest tests/test_db_resilience_chaos.py --run-chaos -k deadline`. Do not run the file's other tests without the variable set.

## End-to-End Tests

- [ ] Task 5, 5 of 5 (`/query` through `TestClient(app)`).

## Validation

```bash
"$WT_PYTHON" -c "from app.main import app; print('OK')"
"$WT_PYTHON" -m pytest -q -p no:cacheprovider <the files named in Tasks 2-4> tests/test_chat_ui_startup_guard.py
```

## Risks

- Append fails after expiry: the request is refused, yet the abandoned insert may still land `success = 1`, so a retry can be held as a duplicate (and late decision rows may exist for a refused reply). Inherent in not interrupting the call; needs a second fault (journal full or broken). Not fixed here.
- `mark_audit_log_failed` and other storage calls are not deadline-covered (out of scope).
- A stalled write holds its caller for the whole deadline; a real-time stream pays it at open and at close.
- Chaos timing leaves 0.5 s for journal fsync and response; `docker pause` time is excluded by taking `t0` after it.

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Test (`tests/test_audit_write_deadline.py` unless named) |
|----|---------|----|
| AC1 expiry journals, warns, counts | 1, 2, 4 | `test_an_expired_log_query_is_journaled_with_decisions`, `test_an_expired_record_is_journaled` |
| AC2 late landing, one row | 2, 4 | `test_a_late_landing_leaves_one_row[kind, order]`, `test_a_late_open_never_reverts_closed` |
| AC3 MCP pre-forward | 2, 4 | `test_the_mcp_write_waits_and_never_journals` |
| AC4 off / healthy | 1, 4 | `test_deadline_off_runs_on_the_callers_thread`, `test_a_healthy_write_journals_nothing` |
| AC5 pause, 2.5 s, 5/5 | 5 | `test_db_resilience_chaos.py::test_a_paused_server_at_step_8_is_released_by_the_deadline` |
