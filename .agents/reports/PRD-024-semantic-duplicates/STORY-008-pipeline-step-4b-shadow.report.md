---
story: STORY-008
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-008-pipeline-step-4b-shadow.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: pending
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report — STORY-008: Pipeline step 4b (shadow)

**Plan**: `.agents/plans/PRD-024-semantic-duplicates/completed/STORY-008-pipeline-step-4b-shadow.plan.md`
**Commit**: `pending`

## Summary

Step 4b runs in `run_conversation` after the exact hold and before patterns. Mode off returns `NO_SEMANTIC` first: no import, no inference, no lookup, all `semantic_*` NULL. Otherwise one immutable `_Semantic` is computed and `**semantic.row_fields` is passed by seven later `log_query` sites (pattern block, pattern flag, both step-6 rows, `_log_failed_attempt`, output-redaction failure, success). The embedding is stored only after the pattern-block row and the success row (after the action-audit block), only for a committed row. `enforce` behaves as `shadow` (STORY-009 adds the hold).

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | `AuditRef.timestamp` (`compare=False`), set by `log_query` on the committed path | `app/services/audit_logger.py` | ✅ |
| 2 | by-name `embed`/`token_count`/`MODEL_VERSION`, `_bind_embedder`, `_Semantic`, `_semantic_step`, `_store_embedding` | `app/services/query_pipeline.py` | ✅ |
| 3 | call 4b; thread fields at 7 sites; insert at 2 | `app/services/query_pipeline.py` | ✅ |
| 4 | tests | `tests/test_semantic_pipeline.py` | ✅ (29) |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | ✅ |
| `tests/test_semantic_pipeline.py` | ✅ 29 passed |
| Targeted batch (test_semantic_off_no_import, test_query_pipeline_audit_fields, test_audit_logger, test_db_resilience_release, test_query_pipeline_chain_stream, test_untouched_app, test_query_pipeline_routing, test_query_pipeline_dedup_key) | ✅ 217 passed, 0 failed, 0 skipped |
| Full suite | GitHub CI on push (user decision) |

The new file and the batch ran as two sequential pytest calls (never concurrent), not one.

## Deviations from Plan

- `dedup_parts` is computed inside the mode-gated step, not at step 1 (keeps off byte-identical; cannot fail since `dedup_key` already validated). Differs from the story text.
- `below` carries the best survivor id and similarity (orchestrator decision); PRD 6.5's table lists only blocked/shadow/vetoed: STORY-012 docs should say `below` too.
- The AST guard counts 10 `log_query` sites inside `run_conversation` (7 after 4b); the "12" census in the plan includes `_deny` and the router. No site added.
- The `/query` end-to-end test patches `app.routers.query.call_openrouter` and inserts a user, like `test_audit_session_id.py`.
- No `test_query_pipeline.py` exists; `test_query_pipeline_routing.py` (source guard on `_route_fields(route)`) and `test_query_pipeline_dedup_key.py` were run instead. No existing test was edited.

## Tests Written (`tests/test_semantic_pipeline.py`)

off: no calls/NULL/no rows, and a subprocess `run_query` loads neither embedder nor onnxruntime; no_candidates + insert; shadow match; enforce as shadow; vetoed; below; skipped_short/long; skipped_profile (no tokenizer load); other user not a candidate; exact hit skips 4b; forbidden and context-limit rows NULL; pattern block stores; pattern flag carries, no insert; upstream, input-redaction and output-redaction failure rows carry, no insert; row marked failed leaves the lookup; fallback chain (one embedding, both rows same outcome); streamed rows; `/v1`-ingress buffered row; journal-only row (no insert, journal entry carries fields); lookup StorageError → DuplicateCheckError and no row; inference error → `error` + ERROR log without text; insert error → ERROR log, response delivered; POST /query twice in shadow and off; AST guard.

## Acceptance Criteria

- [x] Off is today (`test_off_*`)
- [x] Shadow outcomes and fields on every later row (`test_shadow_*`, row tests, AST guard)
- [x] Exact hit and pre-4b rows NULL (`test_exact_hit_never_runs_4b`, `test_rows_written_before_4b_*`)
- [x] Insert rules (success, block; not flag/failure/journal-only)
- [x] Failure semantics (lookup, inference, insert)
