---
story: STORY-013
prd: PRD-025
slug: completeness-proof-suite
title: "Off-is-today replay, kill-mid-stream e2e and the T4 window"
type: REFACTOR
complexity: medium
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: completeness proof suite

## Summary

Tests only, no `app/` change. Three gaps: the pinned-`main` replay, the kill-mid-stream e2e (with a switch-off control) and the T4 window measurement. Everything else is already proven (table below).

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-013-completeness-proof-suite.md`
- PRD: §9.2, §11, D12, D13, §6.4, §6.5

## Coverage (bodies opened; `T/` = `tests/test_`, `WA` = `T/query_pipeline_write_ahead.py`)

| §11 / §9.2 item | Proven by |
|---|---|
| H1 kill mid-stream | **missing → Task 2** |
| H2 refused record, no bytes; role, `storage_unavailable`, `[DONE]` | `WA::test_a_row_that_cannot_be_recorded_releases_nothing` (`journal-full`, 3 paths), `::test_v1_sends_the_role_chunk_storage_unavailable_and_done` (statement fault; `_FaultyClient` in §11 is libSQL wording) |
| H3 one failure row per exit | `T/query_pipeline_last_resort.py::test_each_exit_after_the_call_leaves_one_row` |
| H4 stall released by the deadline, one row, 5/5 | `T/db_resilience_chaos.py::test_a_paused_server_at_step_8_is_released_by_the_deadline` (chaos) |
| Off: same statements as `main`; §9.2 I1 | **missing → Task 1** (existing partial: `T/audit_keyed_close.py::test_without_a_close_the_statement_is_todays`, `WA::test_no_extra_statement_and_null_columns`) |
| Off: responses byte-identical | unmodified `T/query_outcomes_regression.py`, `T/chat_outcomes_regression.py`, `/v1` suites (CI); `T/mcp_discovery.py::test_off_issues_no_statement_and_same_bytes` |
| Closed row = switch-off row | `T/audit_write_ahead_differential.py::test_the_closed_row_equals_the_switch_off_row` (on vs off). Off vs **`main`** row: **missing → Task 1** |
| Five orderings; I3 one row per `write_id` | `T/audit_keyed_close.py`: `::test_open_journaled_then_close_direct`, `::test_close_journaled_then_open_drained`, `::test_sweep_before_close`, `::test_close_before_sweep`, `::test_a_stalled_open_landing_after_the_close`, `::test_precedence_table` |
| Close overwrites `incomplete`; sweep never touches `closed` | the two sweep tests above; `T/audit_stale_sweep.py::test_a_close_committing_while_the_sweep_waits_stays_closed` |
| Open row never a prior query | `WA::test_an_open_row_is_never_a_prior_query_and_its_close_is` |
| `open` is not a failed attempt | `T/audit_stream_columns.py::test_an_open_row_is_not_a_failed_attempt` |
| Chain: only the releasing attempt has a state | `WA::test_a_chain_keeps_an_earlier_attempts_row_outside_the_stream_states` |
| Reasoning hash = delivered; NULL without | `T/query_pipeline_reasoning_evidence.py::test_realtime_row_hashes_what_the_sink_received`, `::test_buffered_row_hashes_the_returned_reasoning`, `::test_no_delivery_is_null` |
| Deadline off: no executor; healthy: nothing journaled | `T/audit_write_deadline.py::test_deadline_off_runs_on_the_callers_thread`, `::test_a_healthy_write_journals_nothing` ("across the suite" is not one test) |
| I6 MCP pre-forward waits, never journals | `T/audit_write_deadline.py::test_the_mcp_write_waits_and_never_journals` |
| Discovery on / failure / off | `T/mcp_discovery.py::test_tools_list_row_is_committed_before_the_reply`, `::test_prompts_get_row`, `::test_unwritable_row_refuses_without_content`, `::test_off_issues_no_statement_and_same_bytes` |
| `GET /audit?stream_state`, `stream_owner` scope | **STORY-012's** (not a dependency, not merged): leave it |
| `DO UPDATE SET` list | `T/audit_keyed_close.py::test_set_list_is_the_insert_columns_but_three` |
| I2 no release before commit/journal | `WA::test_the_open_row_is_committed_before_the_first_release`, `::test_a_journaled_open_row_releases_and_drains_to_one_closed_row` |
| I4 predicates / duplicate SQL | `T/semantic_storage.py::test_prior_query_predicates_text_is_pinned`, `::test_the_exact_tier_literal_contains_the_shared_predicates`; the **whole** `find_duplicate_timestamp` statement is pinned by Task 1 |
| I5 no retry after release | `T/query_pipeline_chain_stream.py::test_fault_after_release_is_not_retried_and_is_charged_once`, `::test_v1_fault_after_release_is_an_sse_error_and_one_attempt` |

## Design decisions

- **AC1 literal equality is impossible:** the HEAD audit INSERT names five more columns than `main`'s (`database.py:1444-1467`). The normaliser removes exactly `stream_state, released_at, stream_owner, reasoning_hash, reasoning_chars` and the same number of `%s` from `INSERT INTO audit_logs (...) VALUES (...)`, collapses whitespace (also inside parentheses: `main`'s literal is multi-line), and changes nothing else. A second assertion checks the five stored values are NULL. Any other difference from `main` is reported, never adjusted into the pin.
- **AC2 literal "only four columns":** `timestamp`, `write_id`, `request_id`, `completion_id` are minted per run, and the existing differential excludes them too. Cite it; do not duplicate.
- **The pin is data from `main`** (`e0ac8b3` = `origin/main` = merge base), never from HEAD. Record with `git archive origin/main | tar -x -C <scratchpad>/STORY-013/main` (no worktree metadata), copy the new test file there, run it with `-s` and empty `_PIN_*` constants, paste the printed JSON, delete the tree. So the file may import and patch only what exists on `main` (no `tests.test_mcp_discovery`, no new setting names in the replay test).
- **Kill = the real process.** API pid from uvicorn's `Started server process [N]` log line; chat child prints `os.getpid()`. `os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))` (TerminateProcess on Windows), then `_live.kill_tree(launcher)` as cleanup; spawn with `start_new_session=os.name != "nt"`. Assert the open row's `stream_owner` ends `:{pid}`: the killed process was the writer.
- **Chat sink, no browser:** a child script enters `app.main.lifespan(app)` (config loads, `init_db`, journal drainer), builds `ChatState(_reflex_internal_init=True)` with `user_id`/`_token`, sets `input_text` and awaits `type(state).event_handlers["send"].fn(state)` (as `test_chat_state_streaming.py:81-93`). The real `_do_send` → `QueueSink` → `_run_streaming` → `run_in_pipeline` → `run_query` → provider adapter → stub run. Only `ChatState._apply_batch` is wrapped (call through, then print): `CommittedEvent` → `completion <id>` (emitted before the first content, `query_pipeline.py:1776-1781`), first non-empty `ContentEvent` → `content`.
- **Forced clock:** one child calls `sweep_stale_stream_rows(<now + 2 h, %Y-%m-%dT%H:%M:%SZ>, STALE_STREAM_ERROR)` after all kills (`database.py:1895-1948`).
- **Known limits, not asserted either way:** an `open`/`incomplete` row may say `reasoning_shown` with NULL hash (assert nothing on reasoning columns); exits after the success row stay `success=1` (`last_resort::test_exits_after_the_success_row_add_nothing`); a refused record leaves no row (`::test_a_refused_record_gets_no_second_row`).

## Patterns to follow

| What | Source |
|---|---|
| SQL capture: wrap `database._Connection.execute` | `tests/test_audit_keyed_close.py:98-112` |
| `/v1` stub stream, roles, usage limits | `tests/test_query_pipeline_chain_stream.py:117-131` (`setup`), `:393-409` (`v1`), `:182` (`_run`) |
| MCP app + stub server + skills | `tests/test_mcp_discovery.py:59-110` (copy, don't import) |
| Subprocess harness, users, dumps | `tests/e2e/_live.py` (`start_stub`, `child_env`, `create_user`, `dump_rows`, `kill_tree`, `port_closed_within`) |
| Real-time env: `PROVIDERS_FILE` with `streaming: true`, roles with `stream:realtime`, `STREAMING_ENABLED` (legacy mode never streams) | `tests/e2e/test_cline_realtime.py:1-10, 170-190` |
| Stub pacing | `scripts/stub_openrouter.py:72-80` |
| Docker pause, own-server guard | `tests/test_db_resilience_chaos.py:127-168, 231-245` |

## Files to change (all CREATE)

- `tests/test_audit_completeness_off_is_today.py`
- `tests/e2e/test_kill_mid_stream.py`, `tests/e2e/_kill_chat_child.py`
- `tests/test_audit_t4_window_chaos.py`

## Tasks

### Task 1: off-is-today replay
- Parametrize over nine scenarios, each on a fresh `temp_db`; seed first, then arm the recorder; reset `health`; keep defaults for all four switches: `buffered` (`/query`), `duplicate` (`/query`, second send), `realtime` (`/v1` `stream:true`), `progress-only` (`run_conversation` with sink, role without `stream:realtime`), `upstream-failure` (`/query` 502), `step-8-failure` (patch `query_pipeline._redact` on the answer), `tool-request` (`/v1` with `tools`, a returned tool call, action decisions enabled by role), `tools/list`, `prompts/get` (MCP router app, `MCP_ENABLED`, real user token and `resolve`, so identity statements are in the list).
- `_PIN_STATEMENTS[name]`: the ordered normalised list. `_PIN_ROWS[name]`: per audit row, `{column: value}` of non-NULL columns except `id, timestamp, write_id, request_id, completion_id, session_id` (and any other the two recordings on `main` show as volatile; run twice to find them). This is the off = `main` column proof. Compare rows with the five columns excluded from the dict but asserted NULL.
- After the replay, guarded by `hasattr(settings, "MCP_AUDIT_DISCOVERY")` (absent on `main`): `mcp_discovery` count 0 and the five columns NULL in every row. A separate unguarded test asserts the four switches' defaults are off, so the guard cannot hide on HEAD.
- Assert every list is non-empty except where `main`'s is; the `duplicate` list must contain the `find_duplicate_timestamp` SELECT.
- **Validate:** file on A; same file in the extracted `main` tree gives the same pin.

### Task 2: kill mid-stream e2e (`pytestmark = pytest.mark.e2e`)
- DB: `HARNESS_E2E_DATABASE_URL` (`_live.resolve_e2e_db_url`); locally `docker exec harness-pg-wt-0-b createdb -U postgres harness_e2e`, never beside unit tests on that database.
- Module setup: stub with `{"default": {"content": <~4 KB of short sentences>, "stream": {"chunk_chars": 20, "delay_ms": 200}}}` (≈40 s per reply); registry + roles files; users with a random suffix (`rt-on-*`, `rt-off-*`), created before any server starts; `USAGE_LIMITS_ENABLED=false`, `PII_REDACTION_ENABLED=false`; per-run cwd and `AUDIT_BUFFER_DIR`; unique prompt per run.
- `/v1` run: `uvicorn app.main:app` on a free port (own `Popen`, health wait as `_live.start_harness`), `httpx` stream, read until a `delta.content` is non-empty, keep chunk `id`, kill; assert port closed.
- Chat run: start the child, read `completion` and `content` lines with `_live.read_line_within` (generous first-line timeout, 120 s), kill.
- `ThreadPoolExecutor(5)`; `test_v1_20_of_20` and `test_chat_sink_20_of_20` collect per-run failures, then assert none. Each run costs about 6-10 s (import 5-7 s measured), so ≈ 1.5-2 min in all.
- After the 40: dump once; per completion id exactly one row, `stream_state='open'`, `success` false, id prefix `chatcmpl-harness-rt-`, `ingress` v1/chat value; total rows for the user = 40 (0 without a row, none doubled). Sweep child; re-dump: all 40 `incomplete`.
- Put the two ingress batches and the sweep in one module fixture or one test so the order is not collection-dependent.
- **Control** (`AUDIT_STREAM_WRITE_AHEAD=false`, 2 runs per ingress, user `rt-off-*`): content received, killed, `dump_rows` is `[]`.
- **Validate:** `--run-e2e` on this file.

### Task 3: T4 window (`pytest.mark.chaos`, new file)
- Reuse `_test_server`, `_own_server`, `_docker` from `tests.test_db_resilience_chaos` (import the fixtures); same `HARNESS_TEST_PG_CONTAINER` skipif.
- Per repetition: assert `database._BREAKER_OPEN_SECONDS == 10.0`; fresh breaker; `journal_drainer.start(tmp, 1<<20, 2)` (the real thread; `stop()` in `finally`); `DB_STATEMENT_TIMEOUT_SECONDS=1`; `docker pause`; call `log_query` 20 times (journaled; the breaker opens after 5 failures); wait `offset`; `unpause` in `finally`.
- `t0` = first successful `psycopg.connect` + `SELECT 1` after unpause (poll 50 ms, own connection); `t1` = first poll (10 ms) where the journal's `pending()` is empty (get the journal from `journal_drainer._journal`). Window = `t1 - t0`; bound the wait at 60 s as a hang guard, not a target.
- 5 repetitions with `offset` 0, 2.5, 5, 7.5, 10 s, so recovery lands at different phases of the open period. Print journaled rows, each window, min/median/max (`-s`).
- Assert only: journal held 20 entries at unpause (if a drain could not have happened), all drained, and `COUNT(*) GROUP BY write_id` is 1 for each of the 20. No time assertion.
- Caveat for the report: the figure is this instance's recovery-to-last-drain on a local paused container, 20 rows; it grows with the backlog (10 ms yield + one transaction per row).

## Validation

- `python -c "from app.main import app; print('OK')"`; new files plus `tests/test_chaos_marker.py`, `tests/test_e2e_marker.py`; a default run shows e2e and chaos skipped.
- `HARNESS_E2E_DATABASE_URL=<B>/harness_e2e pytest tests/e2e/test_kill_mid_stream.py --run-e2e -v`; no `uvicorn`/child left.
- `HARNESS_TEST_PG_CONTAINER=harness-pg-wt-0 pytest tests/test_audit_t4_window_chaos.py --run-chaos -s`, alone.
- CI (Linux) runs only Task 1 of these: report the local e2e and chaos counts.

## Acceptance criteria → tasks → tests

| AC | Task | Proof |
|---|---|---|
| AC1 pinned statements, empty off | 1 | `T/audit_completeness_off_is_today.py` (modulo the five-column INSERT normalisation) |
| AC2 on/off column by column | 1 | existing differential + `_PIN_ROWS` (off = `main`) |
| AC3 40/40 `open` then `incomplete` | 2 | `tests/e2e/test_kill_mid_stream.py` |
| AC4 recovery → last drain recorded | 3 | `T/audit_t4_window_chaos.py`, figures in the report for STORY-015 |

## Risks

- Parallel boots share one database: safe (`init_db` advisory lock, `database.py:1231, 1359`); a `free_port` collision is possible: retry a boot once if uvicorn exits before `/health`.
- A loaded machine may slow boots: timeouts are generous, never part of an assertion.
- If HEAD's statements differ from `main` beyond the five columns, AC1 fails: stop and report.
- No docs edits here (STORY-015); the report restates for it: deadline 2 s, the known limits above, the measured window.
