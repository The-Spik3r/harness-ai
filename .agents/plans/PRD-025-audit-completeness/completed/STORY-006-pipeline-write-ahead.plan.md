---
story: STORY-006
prd: PRD-025
slug: pipeline-write-ahead
title: "Write-ahead row before the first real-time release, and every arm closes it"
type: NEW_CAPABILITY
complexity: large
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: write-ahead row before the first real-time release

## Summary

One helper, `_write_ahead`, runs before every real-time release in `stream_attempt` and writes one `open` row per request; every later row of that request closes it by `write_id`. A row that cannot be recorded releases nothing.

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-006-pipeline-write-ahead.md`
- PRD sections used: 6.1, 6.2, 6.4, F1, D1-D3, D13, section 11
- Systems: `query_pipeline.py`, `db/errors.py`, `v1.py`, instance id. `chat_ui/` code is unchanged.
- Skills: none.

All line numbers are `app/services/query_pipeline.py` unless a file is named.

## Design Decisions

**D-a. Release sites (four; verified, no fifth):** content delta `:1639`, reasoning delta `:1647`, reasoning remainder `:1665`, content remainder `:1676`. The no-`content_gate` path goes through `:1639`. `reasoning_text` (`:1683`) is buffered and leaves after the row; step 7c calls and notes leave after step 8; `committed`/`phase` carry no text. The chat sink gets only what these calls pass.

**D-b. Helper** (nested in `run_conversation`):
- `write_ahead = settings.AUDIT_STREAM_WRITE_AHEAD and realtime_request`, read once beside `:1046`.
- `open_ref: Optional[AuditRef] = None`, `released_at = None`. `_write_ahead(route, sent, attempt_number, *, reasoning)` returns at once if not `write_ahead` or `open_ref` is set. So it writes once per request, not per attempt.
- Each site: `_write_ahead(...)`, then `safe.content/reasoning`, then `released = True`. The existing `if out:` / `if remainder:` guards keep it to non-empty output. `released` flips only after `log_query` returned (commit or journal fsync).
- The parameter must be named `route` (source guard: `_route_fields(route)`).

**D-c. Open row:** `**_route_fields(route)`, `**semantic.row_fields`, then `request_id, attempt=stream_attempt_no, route_model` (`route.model_id` if chained else `model`), `completion_id, streamed_realtime=True, reasoning_shown=reasoning, pii_input_relaxed=sent.relaxed, pii_detected_input=bool(sent.entities), pii_entities=list(sent.entities), user_id, prompt, device, model_used=model, success=False, session_id, dedup_key=key, profile, ingress, message_count, conversation_key, streamed, ignored_params, has_tool_calls=request_has_tool_turns, stream_state="open", released_at, stream_owner`. Use `sent.*`, not the request-level `relaxed`/`input_entities`: on a chain those are set only after `chain.run` returns. No response, tokens, `usage_estimated`, `fallback_reason`, `skipped_providers`.
- `released_at = datetime.now(timezone.utc).strftime(_TIMESTAMP_FORMAT)`, the constant imported from `audit_logger.py`.
- `stream_owner = storage_counters.instance_id()`: a new function returning `f"{socket.gethostname()}:{os.getpid()}"`, used by `storage_status()` too (`db/database.py:1220`), so both report one value. It is not put in `database.py` (would need retry-guard registration).

**D-d. Fail closed.** The helper catches `StorageError` (covers `AuditUnavailableError` and statement-level faults), logs `user_id`, `completion_id` and the class name, and raises `WriteAheadError(AuditUnavailableError)` (new, `db/errors.py`) `from exc`. Without the translation a statement fault becomes `/v1` `internal_error`.
- Upstream closed deterministically: today `for event in stream_upstream(...)` (`:1608`) has no name and relies on refcounting. Bind it, wrap the loop in `try/finally`, call `getattr(it, "close", None)`; swallow and log (class name) a fault from `close` so it never masks. Both adapters close on `GeneratorExit`: `openai_compatible.py` `stream` (`with` + `finally`), `anthropic.py:550-582` (`_events` `finally`). At the two remainder sites the iterator is already exhausted.
- Propagation trace:
  1. `stream_attempt`: not caught by `:1704` (`OpenRouterError, PiiRedactorError`), so no charge and no failure row.
  2. `chain.run` (`upstream/chain.py:199-200`) catches only `UpstreamError`: no fallback, no `health.record`, no `on_attempt_failed`.
  3. `run_conversation`: passes `except ChainExhausted` (`:1810`) and the single-call `except` (`:1856`). `charge` (7b) and step 8 are never reached.
  4. `/v1`: `v1.py:324` → `_fault_code` `:304` = `storage_unavailable` → `:332` fixed copy → `_sse_outcome` `:404` → `_realtime_tail` `:433` → `v1_sse.py:295-297`. The role chunk already left on `committed` (always before the write).
  5. Chat UI: `run_in_pipeline` → `state.py:1026` `return await task` → `state.py:1396` `except AuditUnavailableError` → `AUDIT_UNAVAILABLE_NOTICE`.
- **`[DONE]`:** the AC and PRD require it, but today no post-commit error is followed by `[DONE]` (`v1_sse.py:99-105`, PRD-021 D16). Append `v1_sse.DONE` in `_realtime_tail` only when `isinstance(pipeline.exception(), WriteAheadError)`. Every other error stream is byte-identical. Update the `realtime_events` docstring.

**D-e. Close.** `_closing_fields()` returns `{}` while `open_ref is None` (kwargs identical to today), else `write_id=open_ref.write_id, stream_state="closed", released_at, stream_owner`. The last two are kept by the upsert when the open row exists (`database.py:1458`), and fill the row when a journaled `open` is superseded or the close lands first. Spread `**_closing_fields(),` at all post-open sites:

| Site | Reached by |
|---|---|
| `_log_failed_attempt` `:1467` | single call `:1861`; chain `on_attempt_failed` `:1764`; gate failure on a chain `:1715`; exhaustion `:1821` |
| step-8 redaction failure `:1962` | only when no content gate exists |
| step-8 success `:2022` | also the journaled-decisions path |

- Not reachable after the open row (no change): `_deny`, context limit, usage limit, both holds, block, flag (all before step 7); `:1318` and `:1359` run from `prepare` or exhaustion, which need `released` False. The exhaustion row is also unreachable (`chain.py:203` re-raises once released) but gets the fields through the shared function.
- At most one closing row per request: a chain gate failure is not an `UpstreamError`, so `on_attempt_failed` does not write a second one. Earlier attempts wrote while `open_ref` was None: `stream_state` NULL.
- A failed close (journal refuses it, or a statement fault) behaves as today; the row stays `open` and the sweep marks it `incomplete`. With tool decisions that is still `ActionAuditError`.
- H3 (unexpected exception after the release, e.g. in `collect` or action evaluation): row stays `open` → `incomplete`. Left for STORY-007; do not add a catch.
- Client disconnect or cancellation after release: the pipeline is never cancelled (`v1_sse.detach`, `state.py:1017-1022`), sink puts are dropped, the row closes normally. Process death leaves `open`.

**D-f. Duplicates.** `success=0`, so an open row is never a prior query; predicates untouched. A second identical prompt during the stream is answered as today; after the close it is held.

**D-g. Off and latency.** Off, buffered or progress-only: no statement, no thread, columns NULL. On: the write runs on the pipeline thread, only before the first release.

**Orchestrator design points (binding):** 1 → D-a, D-b; 2 → D-d; 3 → D-e; 4 → D-c; 5 → D-f; 6 → Task 4; 7 → D-g.

## Patterns to Follow

| Category | Source | What to mirror |
|---|---|---|
| Local row writer | `:1457-1514` | keyword-only nested helper, PRD citation comment |
| Source guard | `tests/test_semantic_pipeline.py:506-540` | AST over `inspect.getsource` |
| Scripted streams | `tests/test_query_pipeline_chain_stream.py:133-190, 393-410` | `_Recorder`, `_Streams`, `v1` fixture |
| Journal fixtures | `tests/test_db_resilience_release.py:90-100, 205-215` | open/close, tiny journal |
| Chat send | `tests/test_chat_state_streaming.py:74, 253-290` | `_send`, bubble assertions |

## Files to Change

| File | Action |
|---|---|
| `app/services/query_pipeline.py` | UPDATE: helpers, four sites, close, iterator `finally` |
| `app/db/errors.py` | UPDATE: `WriteAheadError` |
| `app/db/storage_counters.py`, `app/db/database.py` | UPDATE: `instance_id()` |
| `app/routers/v1.py`, `app/services/v1_sse.py` (docstring) | UPDATE: `[DONE]` |
| `tests/test_query_pipeline_write_ahead.py` | CREATE |
| `tests/test_audit_write_ahead_differential.py` | CREATE |
| `tests/test_chat_state_streaming.py` | UPDATE: one test |
| seven guard files (Task 5) | UPDATE: counts |

## Tasks

**Task 1: `instance_id()` and `WriteAheadError`.** Both as above; error message is fixed text, never driver text. Validate: `tests/test_storage_status.py tests/test_db_resilience_classify.py`.

**Task 2: pipeline.** D-b to D-e and the iterator `finally`. Import `AuditRef`, `_TIMESTAMP_FORMAT`, `storage_counters`. Do not write the string `log_query(` in any new comment (guards count it textually). Validate: `tests/test_query_pipeline_streaming.py tests/test_query_pipeline_chain_stream.py`.

**Task 3: `[DONE]`** in `_realtime_tail`. Validate: `tests/test_v1_sse.py tests/test_v1_realtime.py`.

**Task 4: new tests.**
- Order: recording sink and a spy on `insert_audit_log` share one list; `open` precedes the first event. Parametrize the first release over the four sites; all F1 columns; exactly one open write with many deltas; a stream that releases nothing (tool calls only, all held) has one row with NULL state.
- Fail closed, parametrized {journal full (`StorageUnavailableError` + 1-byte journal), statement `StorageError`} × {single, chain, first release = content remainder}: sink has no content or reasoning; `charge` not called; no audit row; second candidate never called; the test keeps a reference to the stub generator and asserts `gi_frame is None`. Journal that accepts: stream proceeds.
- Adapters: run the pipeline over a real `OpenAICompatibleAdapter.stream` and `AnthropicAdapter.stream` with fake clients; assert the response / SDK stream was closed.
- `/v1`: role chunk, one `storage_unavailable` error, `[DONE]`, no content delta. A step-8 `AuditUnavailableError` still has no `[DONE]`.
- Duplicate (two threads, `threading.Event` holding the generator after the first delta): second call answered; a third after the close is held.
- Sink closed mid-stream (`QueueSink.close()`): row `closed`.
- Unexpected `RuntimeError` after release: row stays `open`.
- Off switch, buffered, progress-only: same number of `insert_audit_log` calls as today, columns NULL, no new thread.
- AST guard: in `run_conversation`, the three sites of D-e spread `**_closing_fields()`, exactly one site passes `stream_state="open"`, and no other site after `def _log_failed_attempt` lacks the spread. Also run the checker on source with one spread removed and assert it fails.
- Differential: run each script with the switch off, snapshot rows, delete `audit_logs`, `health.reset()`, run on. Compare every column except `id, released_at, stream_owner, stream_state, timestamp, write_id, request_id, completion_id`. Scripts: success; provider fault after release; gate fault after release (`OutputGate.feed` raises on the second call, assert something was released); step-8 redaction fault (`PII_REDACTION_ENABLED=False`, `_redact` patched to raise on the response text only); chain with `a` failing before release and `b` answering.
- Chat UI: write-ahead failure shows `AUDIT_UNAVAILABLE_NOTICE`, live vars cleared.

**Task 5: guard counts**, each with a comment citing PRD-025 D3: `tests/test_query_pipeline_audit_fields.py:594,612` 13→14; `test_query_pipeline_dedup_key.py:252`, `test_query_pipeline_pii_profiles.py:894,907`, `test_query_pipeline_routing.py:408`, `test_query_pipeline_session_passthrough.py:504`, `test_query_pipeline_tools.py:789` 12→13; `test_semantic_pipeline.py:526` 11→12 and the after-boundary sum 8→9. Report any other guard that fails.

## End-to-End Tests

- [ ] `TestClient(app)` `/v1` real-time: success (row `closed`) and fail closed (event sequence above).

## Validation

```bash
"$WT_PYTHON" -c "from app.main import app; print('OK')"
# two halves, one per server (brief): 
#  A: the two new files, test_query_pipeline_{streaming,chain_stream,chain,delivery,gates,audit_fields,audit_realtime,dedup_key,pii_profiles,routing,session_passthrough,tools,patterns}.py, test_semantic_pipeline.py
#  B: test_v1_{sse,realtime,errors}.py, test_chat_state_streaming.py, test_chat_ui_storage_failures.py, test_storage_status.py, test_db_resilience_{classify,release,retry}.py, test_audit_{keyed_close,stale_sweep,logger}.py, test_untouched_app.py
```

## Acceptance Criteria → Tasks → Tests

| AC | Tasks | Proof (`test_query_pipeline_write_ahead.py` unless named) |
|---|---|---|
| 1 open row first, F1 fields, once | 2, 4 | order, four-sites, once tests |
| 2 fail closed | 1-4 | fail-closed, adapter, `/v1` tests; chat test |
| 3 close equals switch-off row | 2, 4 | `test_audit_write_ahead_differential.py` success |
| 4 failures close; chain rows NULL | 2, 4 | differential fault and chain scripts |
| 5 source scan | 4, 5 | AST guard and its mutation check |
| 6 off / buffered / progress-only | 2, 4 | no-extra-statement test |
| duplicate rule | 4 | two-thread test |

## Risks

- The OpenAI adapter's total stream deadline is checked between events, so a slow write-ahead (retry backoff) counts against it and can time out a stream near its limit.
- A half-open breaker trial whose attempt ends in `WriteAheadError` stays busy until its lease lapses (`chain.py` docstring). Accepted, same as any non-`UpstreamError`.
- Fail closed spends upstream tokens that are not charged (PRD F1, T6 rule).
- `[DONE]` after this one error departs from PRD-021 D16; PRD-025 lines 377 and 395 require it.
