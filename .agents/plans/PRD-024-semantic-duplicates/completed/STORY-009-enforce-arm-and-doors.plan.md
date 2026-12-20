---
story: STORY-009
prd: PRD-024
slug: enforce-arm-and-doors
title: "Enforce arm: semantic hold row, QueryBlockedSemanticDuplicateResponse, /query and /v1 doors"
type: NEW_CAPABILITY
complexity: medium
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: Enforce arm and doors

## Summary

In `enforce`, `_semantic_step` (still row-free) returns `outcome="blocked"` plus the matched row's `timestamp`; `run_conversation` writes one hold row right after the 4b call (same fields as the exact hold at step 4, plus `**semantic.row_fields`), never stores an embedding, never reaches step 5, and returns a new `QueryBlockedSemanticDuplicateResponse`. The type joins `QueryPipelineResult`, `QueryResponse` (the `/query` model) and `v1_translate.QueryBlockedResponse`, with a `_VERDICTS` row. No router change is needed.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-009-enforce-arm-and-doors.md` (AC text lives there)
- PRD sections used: §4 (Pipeline, Responses and doors), F8 (/query, /v1 only), §10, D11, D12
- Systems affected: `app/models/schemas.py`, `app/services/query_pipeline.py`, `app/services/v1_translate.py`; tests. Chat UI: none (see Consumers).

## Design Decisions (binding, from the orchestrator)

1. **Decision vs effect.** `_Semantic` (`query_pipeline.py:493-508`) gains `first_query_at: Optional[str] = None`, NOT in `row_fields` (`:510-516`). At the `SemanticMatch` branch (`:596-603`), `enforce` returns `_Semantic(outcome="blocked", match_id=decision.audit_id, similarity=decision.similarity, first_query_at=decision.timestamp, **payload)`; `shadow` keeps `outcome="shadow"` with no `first_query_at`. `SemanticMatch.timestamp` exists (`semantic_duplicates.py:173-178`). The vector stays in the payload but is never stored for a hold. Update the docstring (`:528-532`, "shadow only"/"STORY-009 wires the hold") and the stale comment `:597`.
2. **Effect in `run_conversation`**, directly after `semantic = _semantic_step(...)` (`:1127`), before step 5 (`:1129`): `if semantic.outcome == "blocked":` one `log_query(...)` written exactly as the exact hold (`:1097-1117`: `**_route_fields(route)`, `request_id`, `streamed_realtime=False`, `reasoning_shown=False`, `was_duplicate_blocked=True`, `success=True`, `dedup_key=key`, `profile`, `ingress`, `message_count`, `conversation_key`, `streamed`, `ignored_params`, `has_tool_calls`), plus `**semantic.row_fields`. No `_store_embedding`, no upstream, no patterns. Return `QueryBlockedSemanticDuplicateResponse(reason="Similar query within 24 hours", first_query_at=semantic.first_query_at)` (`match` and `status` are Literal defaults). Rewrite the `:1123-1126` comment: in `enforce` a semantic hold wins over a pattern block (PRD step order: 4b before 5); in `shadow` a pattern block still wins and stores its embedding.
3. **Response type** (`schemas.py`, beside `:150`): `class QueryBlockedSemanticDuplicateResponse(BaseModel)` with `status: Literal["BLOCKED"]="BLOCKED"`, `reason: str`, `first_query_at: str`, `match: Literal["semantic"]="semantic"`. Not a subclass of `QueryBlockedDuplicateResponse` (D11), which stays byte-identical (`:150-153`, no `match`). Field order gives the §10 key order `status, reason, first_query_at, match`.
4. **Union members**: `QueryResponse` (`schemas.py:230-239`, the `/query` `response_model`, `routers/query.py:38`) and `QueryPipelineResult` (`query_pipeline.py:109-116`): add it (after `QueryBlockedUsageLimitResponse`, "last, so every existing member keeps its position" as the existing comment says). `v1_translate.QueryBlockedResponse` (`:722-728`) likewise.
5. **/v1 verdict**: constant `SEMANTIC_DUPLICATE_REQUEST = "semantic_duplicate_request"` beside `DUPLICATE_REQUEST` (`v1_translate.py:82`); `_VERDICTS` (`:736`) entry keyed by exact type: `(400, "invalid_request_error", SEMANTIC_DUPLICATE_REQUEST, lambda r: f"similar to a query first seen {r.first_query_at}")` -> message `Similar query within 24 hours: similar to a query first seen <ts>` (§10). `translate_verdict` (`:773-792`) already builds `harness=model_dump(mode="json", exclude={"status"})` -> `{reason, first_query_at, match}`. `_verdict_code` (`:760`) needs no branch. `x-should-retry: false` comes from `routers/v1.py:268-281` for every non-retryable error (no per-type code).
6. **Streamed `/v1` refusal**: no per-type branch. `routers/v1.py:521-529`: `committed = upstream.called or sink.called`; a hold returns before step 7, so `committed` is False and `_json_response` -> `_outcome` (`:360-363`, `not isinstance(result, QuerySuccessResponse)` -> `translate_verdict`) answers JSON 400 even with `stream: true`, exactly as for the exact hold (`tests/test_v1_errors.py:151`, `stream` fixture `:103`). The post-commit `_sse_outcome` path (`:416`) is unreachable for a hold.
7. **Holds are never candidates / never extend the window.** The hold row has `was_duplicate_blocked=1`, which `_PRIOR_QUERY_PREDICATES` (`app/db/database.py:1775-1781`, `AND was_duplicate_blocked = 0`) excludes in both tiers (`find_duplicate_timestamp` and `_FIND_SEMANTIC_CANDIDATES_SQL :1788-1798`, joined on `audit_logs`), and no `dedup_embeddings` row exists for it. Journal overlay `audit_journal._is_prior_query` mirrors the same exclusion.
8. Off unchanged: `_semantic_step` returns `NO_SEMANTIC` first (`:540`); `outcome` is never `"blocked"` there. Exact tier untouched.

## Consumers of `QueryPipelineResult` / `QueryResponse` (enumerated; none crashes)

| Where | What it does with an unknown BLOCKED type |
|---|---|
| `routers/query.py:38,194` | `response_model=QueryResponse` -> update union; serialises the new model (200). OpenAPI: `tests/test_v1_tools.py:1382` checks only `QuerySuccessResponse` properties; no schema snapshot. |
| `routers/v1.py:360-363` | `not isinstance(result, QuerySuccessResponse)` -> `translate_verdict` (needs the `_VERDICTS` row, else `TypeError`). |
| `chat_ui/chat_ui/state.py:1427-1543` | `isinstance` chain over the 6 types; the final `else` (`:1535-1548`) renders an `internal_error` bubble `Unhandled response type: QueryBlockedSemanticDuplicateResponse`. No crash. The semantic subclass is not caught by the `QueryBlockedDuplicateResponse` arm (`:1461`), by construction. **No fallback added**: the generic path handles it; the bubble is STORY-010 (enforce is an explicit operator opt-in; chat is the default profile, so until STORY-010 an enforce operator sees that ugly bubble -- note for the orchestrator: ship 010 before anyone sets `enforce`). Also `state.py` `_to_stored_message`-style chain at `:15-18` imports only. |
| `tests/test_two_instance_smoke.py:534-566` | test-side mirror with an `else: raise AssertionError`; never fed this type. |
| `tests/test_audit_characterization.py:393`, `tests/test_v1_translate_result.py:369-374` | the latter (`test_every_blocked_member_has_a_verdict`) is the forcing guard: needs the `_VERDICTS` + `QueryBlockedResponse` rows. |
| `Grep` for `.__class__.__name__ ==`/`match` statements | none dispatch on the union beyond the above (`tests/test_query_pipeline_routing.py:316` names the exact type only). |

## Skills In Use

None apply (`.agents/skills/` has only `frontend-design`; no UI work).

## Patterns to Follow

| Category | Source | Mirror |
|---|---|---|
| Hold row | `query_pipeline.py:1097-1121` | same kwargs, `was_duplicate_blocked=True` |
| Response | `schemas.py:150-153` | `Literal["BLOCKED"]` status first |
| Verdict row | `v1_translate.py:737-740` | tuple + lambda on response fields |
| Door tests | `tests/test_v1_errors.py:112-172` (`_error`, `_assert_response`, `stream` fixture) | exact body + `x-should-retry` |
| Pipeline tests | `tests/test_semantic_pipeline.py:99-148,195-209` (`fake_embedder`, `shadow`, `_send`, `_rows`, `_embedding_ids`) | |

## Files to Change

| File | Action | Purpose |
|---|---|---|
| `app/models/schemas.py` | UPDATE | new class; add to `QueryResponse` |
| `app/services/query_pipeline.py` | UPDATE | `_Semantic.first_query_at`, enforce branch, hold row, union, import, comments |
| `app/services/v1_translate.py` | UPDATE | constant, union, `_VERDICTS` row, import |
| `tests/test_semantic_pipeline.py` | UPDATE | enforce tests; AST guard counts; replace the shadow-alias test |
| `tests/test_v1_errors.py` | UPDATE | door tests beside `test_duplicate_is_400_duplicate_request` |
| `tests/test_v1_translate_result.py` | UPDATE | `_VERDICT_CASES` entry (`:244-262`) |
| `tests/test_schemas.py` | UPDATE | serialisation + not-a-subclass (beside `:64`) |
| `tests/test_pii_redaction_integration.py` | UPDATE | register the old test name in `_DELIBERATELY_SUPERSEDED_TESTS` |

## Tasks

1. **schemas.py**: add the class (decision 3); add to `QueryResponse` last. Validate: `tests/test_schemas.py`.
2. **query_pipeline.py**: import the class; add to `QueryPipelineResult`; `first_query_at` field; enforce branch at `:596`; hold block after `:1127`; update comments/docstring. Validate: `python -c "from app.main import app; print('OK')"`.
3. **v1_translate.py**: decision 5 (+ import at `:42` block). Validate: `tests/test_v1_translate_result.py`.
4. **tests/test_semantic_pipeline.py**:
   - Replace `test_enforce_behaves_as_shadow_in_this_story` (`:204-208`) with `test_shadow_still_answers_a_match` (already covered by `:195`; or drop) and `test_enforce_holds_a_match` (rename => register old name, Task 7).
   - `test_enforce_holds_a_match`: seed `_SEED`, send `_PARAPHRASE` with `upstream` that fails if called; assert `QueryBlockedSemanticDuplicateResponse`, `.model_dump() == {"status":"BLOCKED","reason":"Similar query within 24 hours","first_query_at":<seed row timestamp>,"match":"semantic"}`, `not isinstance(r, QueryBlockedDuplicateResponse)`, `QueryBlockedSemanticDuplicateResponse.__mro__` lacks it; exactly 2 rows; row 2 `was_duplicate_blocked==1`, `_semantic == ("blocked", first_id, sim>=0.95)`, `success==1`; `_embedding_ids() == [first_id]`.
   - `test_enforce_hold_wins_over_pattern_block`: seed a prompt containing the injection phrase (it stores its embedding), paraphrase it -> semantic hold, no `suspicious_pattern` on the hold row.
   - `test_enforce_vetoed_and_below_are_answered` (number differs; unrelated text) and `test_off_unchanged` (already `:151`; keep). `test_post_query_twice` (`:435`): enforce param -> 200 with the exact §10 body (`json() ==`), exact hold body keys unchanged (`"match" not in`).
   - AC 23 h/25 h by seeding: send `_SEED`; `UPDATE audit_logs`/`dedup_embeddings` `timestamp` of the seed row to now-23h (ISO `%Y-%m-%dT%H:%M:%SZ`, both tables) -> paraphrase held; then set the seed to now-25h -> paraphrase answered (`QuerySuccessResponse`, outcome `no_candidates`), proving the hold row (excluded by `was_duplicate_blocked=0`, no embedding) does not extend the window. Never sleep.
   - AST guard (`:458-473`): `len(sites) == 11` and `> boundary == 8`, with a comment citing STORY-009 (hold row after 4b carries `**semantic.row_fields`; the assertion `carries == lineno > boundary` still holds). Fix the comment "STORY-008 adds none".
   - Also a test that a lookup `DuplicateCheckError`/shadow paths are unchanged is already at `:397`; no change.
5. **tests/test_v1_errors.py**: import `fake_embedder` from `tests.test_semantic_pipeline`; test (uses `stream` fixture, `temp_db`, `upstream`): set `DUPLICATE_SEMANTIC_MODE=enforce`, `DUPLICATE_SEMANTIC_PROFILES="chat,code"` (`/v1` is `code`, excluded by default, D6) and the threshold, post `_body(<seed>)` then a paraphrase with `stream` -> `_assert_response(..., _error(400, "invalid_request_error", "semantic_duplicate_request", "Similar query within 24 hours: similar to a query first seen <ts>", harness={"reason":..., "first_query_at": ts, "match":"semantic"}))`; `upstream.calls` has one entry; rows `[False, stream]` streamed, 2nd `was_duplicate_blocked`. `_assert_response` already checks JSON content-type, header `x-should-retry: false`.
6. **tests/test_v1_translate_result.py** `_VERDICT_CASES` entry; **tests/test_schemas.py** body test.
7. Register the superseded name in `_DELIBERATELY_SUPERSEDED_TESTS`.

## End-to-End Tests

- [ ] `TestClient(app).post("/query")` twice in enforce: second is 200 with the exact §10 body.
- [ ] `/v1/chat/completions` buffered and `stream: true`: 400 JSON, code, header, body (Task 5).
- [ ] Chat UI: unchanged; `tests/test_chat_state.py` not touched.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_pipeline.py tests/test_v1_errors.py tests/test_v1_translate_result.py tests/test_schemas.py tests/test_semantic_off_no_import.py tests/test_untouched_app.py tests/test_pii_redaction_integration.py tests/test_chat_state.py -k "not test_db"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_duplicate_checker.py tests/test_query_pipeline_dedup_key.py tests/test_db_resilience_overlay.py
```
(Run sequentially, one pytest at a time. `tests/test_query_pipeline_dedup_key.py` and `tests/test_dedup_key.py` are run, never edited.)

## Acceptance Criteria -> Tasks -> Tests

| AC | Task | Test |
|---|---|---|
| AC1 hold row, no upstream, no embedding, response | 2, 4 | `test_semantic_pipeline.py::test_enforce_holds_a_match` |
| AC2 `/query` 200 exact body; exact body unchanged | 1, 4 | `::test_post_query_twice[enforce]`, `test_schemas.py` |
| AC3 `/v1` 400 + header + guard + streamed | 3, 5, 6 | `test_v1_errors.py::test_semantic_duplicate_is_400_*[json/sse]`, `test_every_blocked_member_has_a_verdict` |
| AC4 not a subclass | 1, 4 | `::test_enforce_holds_a_match`, `test_schemas.py` |
| AC5 23 h / 25 h | 2, 4 | `::test_a_hold_never_extends_the_window` |

## Risks

- Enforce + chat UI shows an `internal_error` bubble until STORY-010 (above).
- A hold row carries `dedup_key=key`: harmless, `was_duplicate_blocked=1` excludes it from both tiers.
- `/query` OpenAPI `oneOf` gains a member; no snapshot exists.
