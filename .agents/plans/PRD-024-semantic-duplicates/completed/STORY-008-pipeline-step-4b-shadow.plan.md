---
story: STORY-008
prd: PRD-024
slug: pipeline-step-4b-shadow
title: "Pipeline step 4b in shadow mode, semantic fields on every later row, embedding stored after block and success rows"
type: NEW_CAPABILITY
complexity: large
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: Pipeline step 4b (shadow)

## Summary

Add step 4b to `run_conversation` between the exact hold (step 4) and patterns (step 5). Gated on `settings.DUPLICATE_SEMANTIC_MODE != "off"`, it computes ONE immutable `_Semantic` value (outcome, match id, similarity, plus the vector/veto/context needed for storage) and threads it to every later `log_query` call. After the pattern-block row and the step-8 success row it stores the embedding when `AuditRef.audit_id` exists. `enforce` behaves as `shadow` here (STORY-009 wires the hold). Off is today: no import, no call, all `NULL`.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-008-pipeline-step-4b-shadow.md`
- PRD sections: 4/6.1, 6.5, 6.7, 9.2 (T7-T9), F5, D10, D13
- Systems: `query_pipeline`, `audit_logger.AuditRef` (one field), tests

## Design Decisions

1. **Import mechanism (binding point 1).** `query_pipeline` gets module-level, rebindable names: `embed = None`, `token_count = None` (typed `Optional[Callable]`), and `from app.services.semantic_model import MODEL_VERSION` (stdlib-only module, verified `semantic_model.py:1-20`: `hashlib`, `pathlib`; `embedder.MODEL_VERSION` is the same value, `embedder.py:27`). `semantic_duplicates` (pure, stdlib) is imported at top by name. A private `_bind_embedder()` runs only inside the mode-gated `_semantic_step`:
   `global embed, token_count; if embed is None or token_count is None: from app.services import embedder; embed = embed or embedder.embed; token_count = token_count or embedder.token_count`.
   Off never reaches it, so `app.services.embedder`/`onnxruntime` stay unloaded (`tests/test_semantic_off_no_import.py:19-24` watches exactly these in a subprocess). A test swaps by name with `monkeypatch.setattr(query_pipeline, "embed", fake)` and `"token_count"`; with both set `_bind_embedder` imports nothing. Rule documented in a comment next to `_redact` (`query_pipeline.py:314-331`). Set via one fixture `fake_embedder` that patches `embed`, `token_count` AND `MODEL_VERSION`. The private rebinding is a benign race (idempotent).
2. **`_Semantic`** (frozen dataclass, module level): `outcome, match_id, similarity` (Optional), and the storage payload `vector` (the `array('f')` or None), `veto_hash`, `context_hash`, `model_version`. `NO_SEMANTIC = _Semantic()` is the off value. Property `row_fields -> dict(semantic_outcome=..., semantic_match_id=..., semantic_similarity=...)`; every later `log_query` gets `**semantic.row_fields` right after `**_route_fields(route),` (the source guard wants that splat first, so check `grep -rn "_route_fields(route)" tests/` before editing).
3. **Step 4b order of work** (`_semantic_step(identity, messages, profile_name, ...) -> _Semantic`, a module function called once, after the `if duplicate_result.is_duplicate:` block, before step 5):
   - mode off -> return `NO_SEMANTIC` before anything else (no `dedup_parts`, no bind).
   - `parts = dedup_parts(user_id, messages)` here, gated (pure; deviation from the story's "at step 1": computing it only when on keeps the off path byte-identical and cannot fail, since `dedup_key` already validated). `ctx = dedup_context_hash(user_id, parts)`.
   - `eligibility(...)` is called twice so `skipped_profile`/`skipped_short` never load the tokenizer: first with `token_count=0` (`semantic_duplicates.py:202`: order profile, short, long); non-None -> `_Semantic(outcome=reason)`. Else, inside the `try` below, `_bind_embedder(); n = token_count(anchor)` and call it again with `n`; non-None (`skipped_long`) -> `_Semantic(outcome=reason)`, no embed.
   - `vec = embed(anchor)`. ANY `Exception` from bind/token_count/embed -> `_Semantic(outcome="error")`, `logger.error("semantic embedding failed: user_id=%s error=%s", uid, type(exc).__name__)` (never text, vector or `str(exc)`; PRD 9.2 T7). Request continues.
   - `cands = find_semantic_candidates(user_id, ctx, MODEL_VERSION, since, settings.DUPLICATE_SEMANTIC_MAX_CANDIDATES)` with `since = (now-24h).strftime("%Y-%m-%dT%H:%M:%SZ")` computed in the pipeline (the pure module never reads a clock). `except StorageError as exc: raise DuplicateCheckError(f"Duplicate lookup failed: {exc}") from exc` (same text as `duplicate_checker.py:42-43`). No row is written (mirrors the exact tier); routers already map it (`app/routers/query.py`, `/v1`, chat UI) because it is the same exception type raised from the same function.
   - `best_match(vec, cands, settings.semantic_threshold(profile_name), anchor)` -> `SemanticMatch` => outcome `'shadow'` (also for `enforce`, comment: STORY-009), match_id, similarity; `SemanticMiss` => outcome `miss.reason`, `miss.audit_id`, `miss.similarity` verbatim (`below` carries the best survivor per the orchestrator decision; PRD 6.5's table lists only blocked/shadow/vetoed, so STORY-012 docs must say `below` too: flag to orchestrator).
   - Return `_Semantic(..., vector=vec, veto_hash=veto_fingerprint(anchor), context_hash=ctx, model_version=MODEL_VERSION)` for every outcome that embedded (shadow/vetoed/below/no_candidates). `skipped_*` and `error` carry no vector, so nothing is stored for them.
4. **Row threading (binding point 2).** Today's `log_query` call sites in `query_pipeline.py` (opened today):
   - Before 4b, keep `NULL`, untouched: `_deny` :547 (all authorization arms :665-:741), usage refusal :783, context refusal :860, exact hold :899; and `app/routers/query.py:168` (foreign session).
   - After 4b, add `**semantic.row_fields`: pattern block :961, pattern flag :1003, `_log_redaction_failed` :1060 (inner `def`, closes over `semantic`, defined after 4b), `_refuse_redaction_limit` :1100, `_log_failed_attempt` :1207 (every chain/streaming/single failure row: callers :1454, :1503, :1560, :1600), step-8 output-redaction failure :1701, step-8 success :1760. Streaming arms (PRD-021) have no `log_query` of their own: they land in :1207/:1701/:1760. The final chain attempt is the :1760 success row. The PRD-018 journal path is `log_query` itself: the `AuditLog` entry carries `semantic_*` and the journal serializes `dataclasses.fields` (`audit_journal.py:144`), so a journaled row keeps them with no extra code.
   - The census count stays 12 (`test_query_pipeline_audit_fields.py` "len(sites) == 12"): no new `log_query` call is added.
5. **Insert (binding point 3).** `_store_embedding(user_id, audit_ref, semantic)`: return unless `semantic.vector is not None and audit_ref.audit_id is not None and audit_ref.timestamp is not None`; else `insert_dedup_embedding(audit_ref.audit_id, user_id, semantic.context_hash, audit_ref.timestamp, semantic.model_version, semantic.veto_hash, encode_embedding(semantic.vector))`. `except Exception as exc` -> `logger.error("semantic embedding insert failed: user_id=%s audit_id=%s error=%s", ..., type(exc).__name__)`; never re-raised (D13 fail-open). Called ONLY at (a) the pattern-block row (:961 must now capture `audit_ref = log_query(...)`) and (b) the success row, placed after the `action_audit.record` block (~:1863) so a row marked failed by an action-audit fault stores nothing. Never at flag, failure, denial, limit or hold rows.
6. **Row timestamp.** `insert_dedup_embedding` needs the audit row's `timestamp` (the prune cutoff derives from it), and `AuditRef` has none. Add `timestamp: Optional[str] = dataclasses.field(default=None, compare=False)` to `AuditRef` (`audit_logger.py:19-29`) and return it from `log_query` (:228; the journaled return :227 leaves it None). `compare=False` keeps `ref == AuditRef(41, write_id)` (`tests/test_db_resilience_release.py:164`) passing. Fallback if a guard objects: stamp `datetime.now(utc)` in the pipeline right after the call (seconds resolution, same format).

## Skills In Use

None (`.agents/skills/` holds only `frontend-design`, not relevant).

## Patterns to Follow

| Category | Source | What to mirror |
|---|---|---|
| By-name rebinding | `query_pipeline.py:80-84`, `:314-331` | comment style citing PRD and the spy rule |
| Fail-closed lookup | `duplicate_checker.py:39-43` | `StorageError` -> `DuplicateCheckError` |
| Fail-open + ERROR log | `query_pipeline.py:1846-1860` | `logger.error` with ids only, never text |
| Row tests | `tests/test_query_pipeline_dedup_key.py:30-110` | `run_query` + fake `call_openrouter`, read rows via `get_audit_log` |

## Files to Change

| File | Action | Purpose |
|---|---|---|
| `app/services/query_pipeline.py` | UPDATE | names, `_Semantic`, `_semantic_step`, `_bind_embedder`, `_store_embedding`, threading at 7 sites, insert at 2 |
| `app/services/audit_logger.py` | UPDATE | `AuditRef.timestamp` (compare=False) |
| `tests/test_semantic_pipeline.py` | CREATE | all scenarios below |
| `tests/test_query_pipeline_audit_fields.py` | UPDATE only if a guard breaks | register, with a PRD-024 comment |

## Tasks

### Task 1: AuditRef timestamp
`audit_logger.py`: add the field, populate at :228. **Validate**: `PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_audit_logger.py tests/test_db_resilience_release.py -k "AuditRef or audit_ref or ref"`.

### Task 2: Names, `_Semantic`, helpers
Add imports (`dedup_parts`, `dedup_context_hash`, `DuplicateCheckError`, `find_semantic_candidates`, `insert_dedup_embedding`, `semantic_duplicates` names, `MODEL_VERSION`), the two `None` names, `_bind_embedder`, `_Semantic`/`NO_SEMANTIC`, `_semantic_step`, `_store_embedding`. All by-name so tests can patch `query_pipeline.find_semantic_candidates` / `insert_dedup_embedding`. Mirror: Design 1-5.

### Task 3: Call 4b and thread
In `run_conversation`: `semantic = _semantic_step(...)` after :923, before the step-5 comment at :925. Add `**semantic.row_fields,` to the seven sites; capture `audit_ref` at :961 and call `_store_embedding` before the `return`; call it at step 8 after the action-audit block.

### Task 4: Tests (`tests/test_semantic_pipeline.py`)
Fixtures: `temp_db`; `fake_embedder` (deterministic bag-of-words hashed to a unit `array('f')` of dim 8-16, so paraphrase = same words => cosine 1.0, distinct words => lower; `token_count = len(text.split())`; `MODEL_VERSION = "fake@1"`; records calls); `shadow_mode` (monkeypatch `settings.DUPLICATE_SEMANTIC_MODE="shadow"`, threshold, profiles). Seed with a first `run_query` success, then a second request whose text differs (so step 4 misses) but embeds equal.

### Task 5: Validate (below).

## Edge cases the tests cover

- **Off**: fake `embed` raises if called; assert 0 calls, `dedup_embeddings` empty, every `semantic_*` NULL, `query_pipeline.embed is None` untouched; subprocess off-boot stays in `test_semantic_off_no_import.py`; one subprocess runs a `run_query` with off and asserts `app.services.embedder`/`onnxruntime` not in `sys.modules`.
- **Shadow match**: second request answered; success row `shadow`, match_id = first row, similarity set; both rows have embeddings.
- `vetoed` (differing number), `below`, `no_candidates` (first ever request: row `no_candidates`, its embedding stored), `skipped_short`, `skipped_long` (fake count 257), `skipped_profile` (mode on with profiles excluding the profile): no embed call for skipped, no embedding row.
- **Exact hit**: 4b not run (embed calls == 0 after the repeat), row semantic NULL. **Pre-4b rows** (forbidden role, usage refusal, context limit) NULL, 0 embed calls.
- **Pattern block** row: carries fields, embedding stored; **pattern flag** row carries fields, no insert (success row after it stores one).
- **Failure rows** (upstream error, redaction failure, output-redaction failure): carry fields, no insert.
- **Fallback chain**: attempt-1 failure row and the answering attempt's success row both carry the same outcome; exactly one embedding (success only). Mirror `tests/test_query_pipeline_chain_stream.py` setup.
- **Streaming** (`/v1` SSE or `sink` + `stream_upstream` fake): success and mid-stream failure rows carry fields; `/v1` buffered likewise; chat UI path (`ingress="chat"`, run_conversation) too.
- **Journal-only row** (force `StorageUnavailableError` in `insert_audit_log`, see `tests/test_db_resilience_release.py` for the fault idiom): `audit_id None` => no `insert_dedup_embedding` call, the journaled entry has the `semantic_*` fields, response delivered.
- **Faults**: `find_semantic_candidates` raising `StorageError` => `DuplicateCheckError` from `run_query`, no row; inference raising => row `error`, ERROR logged (caplog), answer delivered, no embedding, log text has no prompt/vector; `insert_dedup_embedding` raising => ERROR logged, answer delivered.
- **Enforce** behaves as shadow: a matching resend is answered, outcome `shadow`.
- **Scope**: another user's identical paraphrase is not a candidate (outcome `no_candidates`).
- **AST guard**: every `log_query` call in `run_conversation` below the step-4b line passes `**semantic.row_fields`; none above.

## End-to-End Tests

- [ ] `TestClient(app)` `POST /query` twice in shadow mode with the fake embedder: both 200, second row `shadow`.
- [ ] Same with `DUPLICATE_SEMANTIC_MODE=off`: bodies and rows as today, `dedup_embeddings` empty.
- [ ] No `chat_ui/` change, so no UI check.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_pipeline.py tests/test_semantic_off_no_import.py tests/test_semantic_storage.py tests/test_query_pipeline_audit_fields.py tests/test_query_pipeline_dedup_key.py tests/test_dedup_key.py tests/test_audit_logger.py tests/test_untouched_app.py
```
Also, by `-k`: `tests/test_query_pipeline_patterns.py`, `tests/test_query_pipeline_chain_stream.py`, `tests/test_query_pipeline_streaming.py`, `tests/test_query_outcomes_regression.py`, `tests/test_db_resilience_release.py -k "ref or journal"`. Never two pytest at once.

## Acceptance Criteria -> Tasks -> Tests

| AC | Task | Test |
|---|---|---|
| AC1 off is today | 2,3 | `test_semantic_pipeline.py::test_off_*` (no calls, NULL, no import in a subprocess) |
| AC2 shadow outcomes + every later row | 2,3 | `::test_shadow_*`, `::test_every_row_after_4b_carries_the_fields` (block, flag, failure, fallback, streamed, success) + AST guard |
| AC3 exact hit / pre-4b NULL | 3 | `::test_exact_hit_never_runs_4b`, `::test_pre_4b_rows_are_null` |
| AC4 insert rules | 2,3 | `::test_insert_*` (success, block; not flag/failure/denial/limit/hold/journal-only) |
| AC5 failure semantics | 2 | `::test_lookup_fault_*`, `::test_inference_fault_*`, `::test_insert_fault_*` |

## Risks / open points for the orchestrator

- `AuditRef.timestamp` is a small `app/` change outside the pipeline (needed for the exact row timestamp; fallback above).
- `dedup_parts` is computed inside the gated step, not at step 1 (keeps off byte-identical).
- `below` stores match id/similarity (orchestrator decision) while PRD 6.5's table lists three outcomes: docs wording for STORY-012.
- A test that patches only `embed` and not `token_count` would import the real embedder: use the `fake_embedder` fixture.
- A broad `except Exception` at insert also swallows a malformed timestamp `ValueError` (logged, fail-open).
