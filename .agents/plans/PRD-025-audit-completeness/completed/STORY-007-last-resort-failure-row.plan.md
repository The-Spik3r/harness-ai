---
story: STORY-007
prd: PRD-025
slug: last-resort-failure-row
title: "Every exit after the upstream call writes a row"
type: BUG_FIX
complexity: medium
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: Every exit after the upstream call writes a row

## Summary

A decorator on `run_conversation` runs a last-resort arm that the body registers as a closure. When an exception leaves after an upstream call began and the current attempt has no final row, the arm writes one failure row through the existing `_log_failed_attempt` (so it closes the `open` row via `_closing_fields()`), then re-raises. No re-indent, no new `log_query` site, no switch.

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-007-last-resort-failure-row.md`
- PRD sections used: §6.1 H3, §7 F4, D8, OD7, T11
- Systems: `app/services/query_pipeline.py`, tests. All line numbers below are that file at e0ac8b3.

## Exit inventory (from the first upstream call to `return`)

First calls: `stream_upstream` :1701, chain `call_openrouter` :1860 (both reached from `chain.run` :1893 or :1953-1958), single `call_openrouter` :1961.

| # | Exit (file:line) | Row today | Required |
|---|---|---|---|
| E1 | `OpenRouterError`/`PiiRedactorError`, single :1964-1978 | yes | nothing |
| E2 | `UpstreamError` on a chain → `on_attempt_failed` :1869; raise or `ChainExhausted` :1907-1938 | yes, per attempt | nothing |
| E3 | gate `PiiRedactorError` on a chain :1822-1832 | yes | nothing |
| E4 | candidate N's `prepare` raises :1839-1843 | attempt N-1 has its row; redaction row for `PiiRedactorError` | nothing (N never started) |
| E5 | any other exception from `call_openrouter` / `stream_upstream` / event loop / gates / `redact_reasoning` / `phase_of` :1696-1793 (incl. the unmapped `httpx2` fault) | **none** | arm |
| E6 | `collect`, `dropped_params_for` :1800-1813 | **none** | arm |
| E7 | chain code after an attempt began: `health.record` / `count_fallback_answer` / `ChainOutcome` (`upstream/chain.py`, `run`), and :1943-1951 | **none** | arm |
| E8 | `WriteAheadError` :1592 | none, by design | **no row** (refused) |
| E9 | `charge` :2004 (swallows `StorageError` only) | **none** | arm |
| E10 | tool-action evaluation :2030-2045 | **none** | arm |
| E11 | output redaction: `PiiRedactorError` :2069-2112 | yes | nothing |
| E12 | output redaction: any other exception :2068; `content_with_notes`, entity merge :2118-2123 | **none** | arm |
| E13 | the failure-row write itself raises (:1483, :2070) | **none** | arm, unless `AuditUnavailableError` |
| E14 | success row write raises, or building its arguments (`_merge_ignored_params`) :2130-2190 | **none** | arm, unless `AuditUnavailableError` |
| E15 | `AuditUnavailableError` → re-raise :2193 / `ActionAuditError` :2199 | none | **no row** (refused) |
| E16 | `action_audit.record` `StorageError` → mark + `ActionAuditError` :2214-2236 | yes (marked `success=0`, best effort) | nothing |
| E17 | decision recording, any other exception :2215 | yes, `success=1` | nothing |
| E18 | `_store_embedding` :2240 (swallows `Exception`), response building :2242-2272 | yes, `success=1` | nothing |

## Design Decisions

- **Binding points (orchestrator), all kept:** inventory above; the flag means "the current attempt has its final row", reset when an attempt starts, set only after the row write returned, never by the open row; audit-write failures decided below; `error_message` is the class name; original exception propagates unchanged; smallest wrapper without re-indent; nothing before the first upstream call; unmapped client exception is a test case.
- **Placement.** Module-level `_LAST_RESORT: contextvars.ContextVar[Optional[Callable[[BaseException], None]]]` plus `_with_last_resort(run)`: `functools.wraps`; `token = _LAST_RESORT.set(None)`; `try: return run(...)`; `except BaseException as exc:` call the registered arm if any; bare `raise`; `finally: _LAST_RESORT.reset(token)`. Decorate `run_conversation`. Signature and `inspect.getsource` follow `__wrapped__`, so the source guards and call-site scans see the same function. The body registers `_last_resort` once, before `if chained:` (:1834); as a closure it reads the live locals. Rejected: renaming the body into a helper (breaks source guards and scans); a `try`/`with` (re-indents, conflicts with STORY-008).
- **State.** `upstream_called = False`, `row_written = False` locals. At each of the three call sites, immediately before the call: `upstream_called = True; row_written = False`. `row_written = True` immediately after `log_query` returns in `_log_failed_attempt`, the output-redaction arm and the success row. An exception between chain attempts therefore adds nothing.
- **What the arm writes.** `_log_failed_attempt(attempt_route, relaxed=<answer_prepared.relaxed if set else relaxed>, request_id=request_id, attempt=attempts_failed + 1 if chained else 1, route_model=attempt_route.model_id if chained else model, error_message=type(exc).__name__, skipped_providers=skipped)`. `attempt_route` is `route` on the single buffered call. `attempts_failed + 1` equals `chain.run`'s counter for the attempt in progress or the answering one. `open_ref`, released reasoning, completion id come in through the helper (and STORY-008's evidence will too).
- **Audit-write failures** (`refused = isinstance(exc, AuditUnavailableError) or isinstance(exc.__cause__, AuditUnavailableError)` → arm does nothing):
  - `WriteAheadError`, `AuditUnavailableError` from `log_query`, `AuditHeadroomError`: skip. Neither database nor journal took the record; no retry, no reopen. With an `open` row, it stays and the sweep marks it. STORY-006's `test_a_row_that_cannot_be_recorded_releases_nothing` pins "no row".
  - `ActionAuditError` caused by `AuditUnavailableError` (E15): skip, same reason (the `__cause__` check).
  - Plain `StorageError` (statement fault) or any other exception out of a final-row `log_query`: run. The unit rolled back, nothing is recorded, and the arm's row is smaller (no response), so a bad value in the response does not lose the paid call. It changes no outcome: the same exception leaves, nothing is released.
  - Row committed `success=1`, later step fails (E17, E18): today only a `StorageError` from `record` calls `mark_audit_log_failed`; the others leave `success=1`. The arm does nothing (`row_written`): no second row, no new marking (the row records a paid call truthfully; a resend is held as a duplicate, as today).
- **`BaseException`, not only `Exception`** (F4 says so). The call is just as paid for when `SystemExit`, `KeyboardInterrupt`, `GeneratorExit` or a `CancelledError` (a sink can raise it: `_SafeSink` catches `Exception` only) unwinds the pipeline thread; the cost is one bounded insert, then re-raise. Inside the arm catch `Exception` only, so a second interrupt is not swallowed.
- **Arm failure:** `logger.error("last-resort audit row failed: user_id=%s request_id=%s error=%s", ..., type(fault).__name__)`; no message, no `exc_info`. The original object, `__cause__`, `__context__` and frames are untouched.
- **Charge (yes).** A released stream's received tokens are charged on an unexpected exception as on a mid-stream fault: add `except BaseException:` after the existing `except (OpenRouterError, PiiRedactorError)` in `stream_attempt` (:1814): `if released: _charge_received(...)` inside its own `try/except Exception` (log class name), then `raise`. Nothing released, or a buffered call: nothing charged (today). The arm itself charges nothing.
- **Off (D13/D8):** no new statement or thread on any healthy or handled path.

## Deviations to report

1. F4 names the literal `"internal error after the upstream call"`; the story and binding point 5 say class name. Use `type(exc).__name__`.
2. AC1 says `success=0` for every exit: exits after the success row (E17, E18) keep that `success=1` row.
3. Story note "register the new arm in count pins/scanners": not needed, no new `log_query` site.
4. STORY-006's `test_an_unexpected_error_after_the_release_leaves_the_row_open` asserts the hole this story closes; it must change.

## Skills In Use

None (`skills: []`; only `.agents/skills/frontend-design`, not applicable).

## Patterns to Follow

| Category | Source | What to mirror |
|---|---|---|
| Failure row | `query_pipeline.py:1473-1525` | reuse as is |
| Fault swallowed, class only | `query_pipeline.py:699-716` (`_close_stream`) | log shape |
| Test fixtures | `tests/test_query_pipeline_write_ahead.py:20-150` | `setup`/`on`/`raw`, `_Streams`, `_Kept`, `_Recorder`, `_audit_rows_since` |

## Files to Change

| File | Action | Purpose |
|---|---|---|
| `app/services/query_pipeline.py` | UPDATE | decorator, flags, arm, charge clause |
| `tests/test_query_pipeline_last_resort.py` | CREATE | fault injection per exit |
| `tests/test_query_pipeline_write_ahead.py` | UPDATE | the one superseded test |
| `tests/test_pii_redaction_integration.py` | UPDATE | register the old name |

## Tasks

### Task 1: decorator, flags, arm
- **File**: `app/services/query_pipeline.py`
- **Implement**: as in Design Decisions; `import contextvars`. Add `nonlocal upstream_called, row_written` in `stream_attempt`, `attempt`; `row_written` in `_log_failed_attempt`. The single call (:1961) and success row are in the body itself. Do not add a `log_query` call. Comments cite PRD-025 D8, F4.
- **Validate**: `python -c "from app.main import app; print('OK')"`; `tests/test_query_pipeline_write_ahead.py tests/test_semantic_pipeline.py` (source guards unchanged).

### Task 2: charge clause
- **File**: same; `stream_attempt` except chain (:1814-1832). Mirror the comment style there.

### Task 3: tests
- **File**: `tests/test_query_pipeline_last_resort.py` (CREATE). Every case: `pytest.raises` with `caught.value is boom`; rows via `_audit_rows_since`; `boom` carries a CANARY message that appears in no row and no log.
- `test_each_exit_after_the_call_leaves_one_row`, parametrized over E5, E6, E7, E9, E10, E12 (both), E14, across buffered single, buffered chain, streamed single, streamed chain where reachable: `error_message == type(boom).__name__`, `success False`, `attempt`, `route_model`, `request_id`. Injections: the upstream stub, `query_pipeline.collect`, `health.record`, `query_pipeline.charge` (needs `USAGE_LIMITS_ENABLED`), `action_policy.evaluate_all`, `tool_release.apply_decisions` / `content_with_notes`, `query_pipeline._redact` (non-`PiiRedactorError`, output call only), `_merge_ignored_params`.
- E13/E14: `audit_logger.insert_audit_log` raising once (`RuntimeError`, and `StorageError`) then real.
- `test_refused_record_gets_no_second_row`: `AuditUnavailableError` on the success row and the failure row, with and without tools (E15): no rows, one insert attempt.
- `test_exits_after_the_success_row_add_nothing`: `action_audit.record` `RuntimeError`, `_store_embedding`, `QuerySuccessResponse` raising: exactly one row, `success True`.
- `test_unmapped_mid_stream_error_closes_the_open_row`: foreign exception class after a release, switch on: one row, `closed`, `success False`, same `write_id`; released tokens charged once. Variant with switch off: one row. Nothing released: no charge.
- `test_chain_second_attempt_gets_its_own_row`: 503 then `RuntimeError`: rows attempts 1 and 2.
- `test_a_failure_in_the_arm_is_logged_and_the_original_leaves`: every insert raises: ERROR line by class name; `caught.value is boom`, `__cause__` kept.
- `test_base_exception_gets_a_row`: `KeyboardInterrupt` and `SystemExit` from the stub.
- `test_no_row_before_the_first_call`: `_prepare_input` / gate-config raising `RuntimeError`: no rows.
- `test_handled_paths_write_no_second_row`: E1, E2 exhausted, E11, a refusal: row counts as today.

### Task 4: superseded test
- Rename to `test_an_unexpected_error_after_the_release_closes_the_row`, expect `[(1, False, "closed")]`, comment `PRD-025 D8 (STORY-007)`. Add the old name under `"tests/test_query_pipeline_write_ahead.py"` in `_DELIBERATELY_SUPERSEDED_TESTS` (`tests/test_pii_redaction_integration.py:529`).

## End-to-End Tests

- [ ] In the new file: `/v1` through the `v1` fixture, streamed, unmapped mid-stream error → `internal_error` event and one row.

## Validation

`PYTHONUTF8=1`, the brief's WT_PYTHON and database URLs; one pytest call:
`tests/test_query_pipeline_{last_resort,write_ahead,chain,chain_stream,streaming,delivery,tools,usage_limits,audit_fields,dedup_key,pii_profiles,session_passthrough,multiturn}.py tests/test_semantic_pipeline.py tests/test_pii_redaction_integration.py tests/test_untouched_app.py tests/test_v1_router.py`
(an older test that asserted "no row" after an unexpected error must be reported, not edited silently.)

## Acceptance Criteria → Tasks → Tests

| AC | Task | Test |
|---|---|---|
| AC1 one row per exit, class name | 1, 3 | `test_each_exit_after_the_call_leaves_one_row` (+ E13/E14, E15, after-row tests) |
| AC2 closes the open row | 1, 3, 4 | `test_unmapped_mid_stream_error_closes_the_open_row` |
| AC3 chain second attempt | 1, 3 | `test_chain_second_attempt_gets_its_own_row` |
| AC4 arm failure | 1, 3 | `test_a_failure_in_the_arm_is_logged_and_the_original_leaves` |
| AC5 no second row | 1, 3 | `test_handled_paths_write_no_second_row`, `test_exits_after_the_success_row_add_nothing` |

## Risks

- A commit followed by a raise inside `log_query` (or an unknown-outcome commit, then a raising `journal_decisions`) yields a second row without an `open` row. Accepted: needs two faults.
- The arm's row carries no tokens, response or `pii_detected_input`; closing an `open` row overwrites its PII fields with the helper's defaults (the existing mid-stream failure does the same).
- STORY-008 edits `_log_failed_attempt` and `stream_attempt`: small textual merge conflicts.
- A raise in `health.record` leaves a half-open lease as today; out of scope.
