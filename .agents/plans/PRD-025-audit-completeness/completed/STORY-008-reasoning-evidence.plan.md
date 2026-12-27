---
story: STORY-008
prd: PRD-025
slug: reasoning-evidence
title: Reasoning hash and length on the row
type: ENHANCEMENT
complexity: small
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: Reasoning hash and length on the row

## Summary

The columns, the `AuditLog` fields, the insert and `log_query(reasoning_hash=, reasoning_chars=)` already exist (`app/services/audit_logger.py:174-175,239-240`; `app/db/database.py:1461,1610-1611`), and the close overwrites them (`_CLOSE_KEPT_COLUMNS`, `database.py:1471`, does not list them). Only `app/services/query_pipeline.py` changes: keep what each attempt handed to the sink, and spread a small helper into three row sites.

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-008-reasoning-evidence.md`
- PRD sections used: 6.1 (H5), F5, D9
- Systems affected: query pipeline, tests

## Design Decisions

Line numbers are `app/services/query_pipeline.py`.

1. **The hash covers exactly what the sink received in real time, in order, concatenated (after the reasoning gate), or the redacted reasoning returned in a buffered response. Never the raw reasoning.** Real time: the `out` of 1745-1752 and the `remainder` of 1769-1773. Buffered: `reasoning_text` (1793). `raw_reasoning` and `received_text` are never hashed. The two paths are exclusive (1743 vs 1753).
2. **Helper**, module level next to `_close_stream` (699), public enough for STORY-007's row:
   `_reasoning_evidence(delivered: str) -> dict[str, Any]` returns `{"reasoning_hash": hash_prompt(t), "reasoning_chars": len(t)}`, both `None` when `delivered == ""`. `hash_prompt` joins the existing `duplicate_checker` import (51).
   - It first normalizes: `t = delivered.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")`. Identity for well-formed text. A surrogate pair split across two deltas becomes its character, and a lone surrogate U+FFFD, instead of `hash_prompt` raising and losing the row. Comment it.
   - Sites (log_query count stays 13):

   | Site | Argument | Why |
   |---|---|---|
   | success (2131) | `reasoning_text if reasoning_text is not None else "".join(reasoning_delivered)` | buffered or real time |
   | step-8 redaction failure (2070) | `"".join(reasoning_delivered)` | buffered reasoning is collected but the response is never returned: NULL |
   | `_log_failed_attempt` (1483) | `"".join(reasoning_delivered)` | covers the single call's `except` (1969), `on_attempt_failed` (1872), the gate-failure row (1823) and the no-attempt exhaustion row (empty) |
   | open row `_write_ahead` (1556) | none: NULL | it is written before the first release (1747-1750), so nothing is delivered yet |
   | `_deny`, step 1-6 rows | none: NULL | no upstream was opened |

   The close (success, step-8 or failure row, all spreading `_closing_fields()`) overwrites the open row's NULLs through `ON CONFLICT ... DO UPDATE` (`database.py:1479-1488`), and through the journal drain likewise.
3. **Per attempt: evidence belongs to the releasing attempt only; an earlier chain attempt's row has NULL.** `reasoning_delivered: list[str] = []` is declared beside `reasoning_text` (1453) and `.clear()`ed in `stream_attempt`'s fresh state (1655), so no `nonlocal`. An attempt that released reasoning closes the fallback window (`upstream/chain.py:203`), and its row is written before any later attempt.
4. **Consistent with `reasoning_shown`: not NULL exactly when reasoning was delivered.** On every closed/final row: `hash is not None` iff `reasoning_shown`. Buffered today: success says `reasoning_shown = reasoning_sent or bool(reasoning_text)` (2148), so True with a hash of the returned text; step-8 says False with NULL. Mismatches (see Risks): `open`/`incomplete` rows can say `reasoning_shown=True` with NULL evidence.
5. **"Received" = handed to `safe.reasoning`**, whether or not the sink kept it. `_SafeSink` swallows a fault (675-681) and a closed `QueueSink` drops silently (`delivery.py:176-183`), while `reasoning_sent` still flips (1752, 1773). Append on the line right after `safe.reasoning(...)`, next to that flip, so the two cannot disagree. The evidence is what the pipeline released, not proof the client read it. A refused write-ahead raises before the call, so nothing is appended.
6. **The text must not appear in rows, journal lines or logs**: only the hash and length leave the helper; no log line is added.

## Skills In Use

None (story `skills: []`; nothing under `.agents/skills/` applies).

## Patterns to Follow

| Category | Source | What to mirror |
|---|---|---|
| Spread helper | `query_pipeline.py:466` `_route_fields`, 1527 `_closing_fields` | a dict spread into `log_query`; keep `**_route_fields(route),` first |
| Stubs, fixtures | `tests/test_query_pipeline_chain_stream.py:117-148,280-290` | `setup`, `_Recorder`, `_Streams`, `b/m` single, `a/m` chain |
| Journal, failed inserts | `tests/test_query_pipeline_write_ahead.py:96-112,268` | `journal`, `_fail_inserts` |
| Step-8 failure | `tests/test_query_pipeline_audit_realtime.py:210-243` | `_fail_response_redaction`, PII off |

## Files to Change

| File | Action | Purpose |
|---|---|---|
| `app/services/query_pipeline.py` | UPDATE | helper, per-attempt list, three spreads |
| `tests/test_query_pipeline_reasoning_evidence.py` | CREATE | the ACs |

## Tasks

### Task 1: helper and accumulation
- **File**: `app/services/query_pipeline.py` — UPDATE
- **Implement**: decisions 2 and 3 and 5. Comments cite PRD-025 F5, D9. No re-indent, no other edit (STORY-007 edits this file in parallel).
- **Validate**: `"$WT_PYTHON" -c "from app.main import app; print('OK')"`

### Task 2: the three row sites
- **Implement**: `**_reasoning_evidence(...)` next to `reasoning_shown=` at 1495, 2083 and 2148, per the table. STORY-007's row, after the merge: `**_reasoning_evidence("".join(reasoning_delivered))`.
- **Validate**: `tests/test_query_pipeline_write_ahead.py` (its source guard at 546 still passes)

### Task 3: tests
- **File**: `tests/test_query_pipeline_reasoning_evidence.py` — CREATE
- **Implement**: expected values come from the recorder, `sha256("".join(rec.of("reasoning")))`, never from the input.
  - `test_realtime_row_hashes_what_the_sink_received`: several deltas with an email, PII on; also differs from the raw hash. Include a gate remainder (no final sentence break).
  - `test_the_close_fills_the_open_rows_evidence`: switch on; spy the inserts: `open` entry NULL, final row set.
  - `test_buffered_row_hashes_the_returned_reasoning`: grants submit + reasoning view, `ingress="chat"`; hash of `result.reasoning`.
  - `test_no_delivery_is_null` (parametrized): no reasoning; no `reasoning.view`; buffered step-8 failure with reasoning collected.
  - `test_a_fault_after_release_records_what_was_delivered` (parametrized: provider error single, chain, gate fault chained) and the realtime step-8 failure.
  - `test_an_earlier_attempt_has_no_evidence`: `a/m` fails with nothing released, `b/m` streams reasoning.
  - `test_a_sink_that_fails_or_is_closed_still_counts`: recorder whose `reasoning` records then raises; closed `QueueSink`: hash of what was handed over.
  - `test_a_split_or_lone_surrogate_keeps_the_row`: unit test of the helper.
  - `test_the_reasoning_text_is_nowhere` (parametrized realtime/buffered): a marker in the reasoning, `caplog` at DEBUG; absent from every column of every `audit_logs` row, the journal files (second run: `StorageUnavailableError` on the closing insert, then assert the journaled line carries the hash) and `caplog.text`.
- **Validate**: run the new file

## End-to-End Tests

- [ ] `/v1/chat/completions` with `stream: true` through `TestClient(app)` (mirror the `v1` fixture, chain_stream:394): row hash equals the hash of the joined `delta.reasoning_content`; same for `stream: false` against `message.reasoning_content`.

## Validation

Brief's form (WT_PYTHON, cwd WT_DIR): the new file, `test_query_pipeline_{streaming,chain_stream,write_ahead,audit_realtime,audit_fields,pii_profiles,gates}.py`, `test_audit_write_ahead_differential.py`, `test_untouched_app.py`.

## Risks

- **`open` / `incomplete` rows**: with reasoning released first, the open row has `reasoning_shown=True` and NULL evidence, and stays so if the process dies or an unhandled exception leaves it open (STORY-007 narrows the latter). Unavoidable: design point 4 holds for closed/final rows only. STORY-012/013/015 should not assert it on `open`/`incomplete`.
- **Buffered chat door**: reasoning is returned on the result and `reasoning_shown` is True, but `chat_ui/chat_ui/state.py:1434-1442` shows only live reasoning. The evidence means "returned by the pipeline". Pre-existing (PRD-021), not changed.
- **`ActionAuditError` after the success row**: the response is not released, yet the row (marked failed) keeps `reasoning_shown` and, buffered, the hash. Same pre-existing semantics; not changed.
- **Merge with STORY-007**: its row site needs the spread (Task 2 note); the orchestrator should check it.

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Test |
|---|---|---|
| AC1 real-time hash and length | 1, 2 | `test_realtime_row_hashes_what_the_sink_received`, `test_the_close_fills_the_open_rows_evidence` |
| AC2 buffered redacted reasoning | 2 | `test_buffered_row_hashes_the_returned_reasoning` |
| AC3 nothing delivered, both NULL | 1, 2 | `test_no_delivery_is_null` |
| AC4 fault after delivery, releasing attempt only | 1, 2 | `test_a_fault_after_release_records_what_was_delivered`, `test_an_earlier_attempt_has_no_evidence` |
| AC5 text nowhere | 3 | `test_the_reasoning_text_is_nowhere` |
