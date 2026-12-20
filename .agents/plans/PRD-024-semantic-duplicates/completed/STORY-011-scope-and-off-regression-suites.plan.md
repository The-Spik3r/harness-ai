---
story: STORY-011
prd: PRD-024
slug: scope-and-off-regression-suites
title: Scope suite for the semantic tier and the off-is-today regression
type: technical
complexity: medium
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: Scope suite for the semantic tier and the off-is-today regression

## Summary

Test-only story, no app code. Add two test files: `tests/test_semantic_scope.py` (PRD-009 §6.3 matrix for the semantic tier, the hard negatives, `/v1` profile skip, the check order), `tests/test_semantic_off_is_today.py` (the six-outcome replay at defaults, `dedup_embeddings` empty, `semantic_*` NULL, bodies byte-identical, no embedder/onnxruntime import in a fresh interpreter). Reuse what STORY-008/009 wrote by import or reference, never copy. Everything runs on `fake_embedder`; the real-model tests stay in `test_semantic_veto.py`.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-011-scope-and-off-regression-suites.md`
- PRD sections used: PRD-024 §9.2 (T2, T5, T7, invariants list), §11 (functional requirements); PRD-009 §6.3 table only
- Systems affected: `tests/` only (+ story/index frontmatter)

## Design Decisions

- Binding (orchestrator): the `off` test asserts `app.services.embedder` and `onnxruntime` are NOT imported **in a fresh interpreter** (subprocess), since real-model tests load them into the pytest process. Never assert on in-process `sys.modules`.
- Binding: do not duplicate STORY-008/009 tests; the AC table below maps each bullet to an existing test or a new one.
- Scope is proved at two levels: the real flow where it produces the row (another user, other context, 502, pattern block, 23 h/25 h), and by **mutating a seeded prior row** where the real flow never stores an embedding (denied, limit-refused, flagged, failed). Denial/limit/usage/context rows are written before step 4b (`query_pipeline.py:1111-1144`) and so never get an embedding; "answered" would be vacuous there. The row-mutation test is what proves the shared `_PRIOR_QUERY_PREDICATES` (`app/db/database.py:1775-1781`) is in the semantic lookup (`:1788-1797`).
- Hold wins over a pattern block only in `enforce` (checkpoint decision); `/v1` is profile `code`, so tests set `DUPLICATE_SEMANTIC_PROFILES="chat,code"` to exercise holds there and leave defaults for the skip.
- Exact repeat keeps `semantic_outcome` NULL in every mode (step 4b never runs: `query_pipeline.py:1113-1144`).
- Do not touch the log_query count pins or any other existing test (orchestrator is fixing them).

## Skills In Use

None apply (`.agents/skills/` holds only `frontend-design`).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Fixtures | `tests/test_semantic_pipeline.py:55-110` | `shadow`/`enforce` fixtures (`temp_db`, `fake_embedder`, `monkeypatch` of `settings`), `_send`, `_rows`, `_embedding_ids`, `_semantic`, `_set_age`; import them from there rather than redefine |
| Fake | `tests/_semantic_fakes.py:19-56` | `fake_embedder`; digits are ignored, so `Q3`/`Q4` embed identically and only the veto separates them |
| Subprocess | `tests/test_semantic_off_no_import.py:19-56`, `tests/test_semantic_pipeline.py:126-145` | `_env(database_url_factory, name, DUPLICATE_SEMANTIC_MODE="off", ...)`, `_run(script, REPO_ROOT, env)` returns the last stdout JSON line |
| Six outcomes | `tests/test_query_outcomes_regression.py:87-215` | scenarios 1-6 (success, exact dup, pattern block, policy refusal, 502, redactor 500); their exact dicts are the expected bodies; never edit that file |
| Check-order spies | `tests/test_query_pipeline_usage_limits.py:337-390`, `tests/test_query_pipeline_multiturn.py:126-185` | wrap `authorize`, `authorize_route`, `admit`, `_context_limit_exceeded`, `check_duplicate`, `inspect`, `redact` by name on `query_pipeline`, each delegating to the real callable and appending a label |
| `/v1` | `tests/test_v1_errors.py:98-112, 170-195` | `upstream` fixture (patches `app.routers.v1.call_openrouter`), `_body`, `_PATH`, user + token via `insert_user` in a local `temp_db` override |
| Multi-message | `tests/test_query_pipeline_multiturn.py:101-113` | `run_conversation(identity=..., messages=[Message(...)...], device=None, model="gpt-4", openrouter_api_key=None, call_openrouter=...)` for different system prompt / history |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `tests/test_semantic_scope.py` | CREATE | AC1, AC2, AC4 |
| `tests/test_semantic_off_is_today.py` | CREATE | AC3 |
| story + `index.md` | UPDATE | `plan`, `status: in-progress` (done by planner) |

No change to `tests/_semantic_fakes.py` unless a helper is truly shared by both new files; prefer a small local helper.

## Tasks

### Task 1: scope suite, §6.3 matrix (`tests/test_semantic_scope.py`)

- Import `shadow`, `enforce`, `_send`, `_rows`, `_embedding_ids`, `_semantic`, `_set_age`, `_never_called`, `_SEED`, `_PARAPHRASE`, `_JUAN`, `_ANA`, `_boom_upstream` from `tests.test_semantic_pipeline` (with `# noqa: F401` for fixtures; this is the import pattern that module itself uses for `setup`) **or** copy the 10-line helpers if the import drags the whole module's tests into collection (a fixture import does not; a name import does not either). Prefer import.
- New tests (all `enforce`, `fake_embedder`):
  1. `test_another_users_paraphrase_is_answered` (Juan seeds, Ana paraphrases: `QuerySuccessResponse`, `semantic_outcome == "no_candidates"`; T2). Existing `test_another_users_identical_paraphrase_is_not_a_candidate` runs in `shadow`; this one asserts the **enforce** answer and that Ana's embedding row does not match Juan's.
  2. `test_a_different_context_is_answered` parametrized: other system prompt, other history turn (via `run_conversation` and `Message`); same anchor text, so the fake gives similarity 1.0; expect `no_candidates` and the upstream called.
  3. `test_a_prior_row_that_the_exact_tier_ignores_is_no_candidate` parametrized over `denied_permission='query:model:x'`, `limit_exceeded='tokens'`, `pattern_action='flag'`, `success=0` (via `mark_audit_log_failed`), `was_duplicate_blocked=1`, and `user_id` of another user is not needed (test 1). Seed with `_send(_SEED)`, then `UPDATE audit_logs SET <col>` on that row (embedding stays), then send `_PARAPHRASE` with `_ok`: answered, `no_candidates`. Comment citing PRD-024 D3, T2 and `_PRIOR_QUERY_PREDICATES`.
  4. `test_a_paraphrase_after_a_502_is_answered`: real flow, `call=_boom_upstream` (expect `HTTPException`/the pipeline's 502 behaviour as `test_upstream_failure_row_carries_the_fields_and_stores_nothing` shows, `tests/test_semantic_pipeline.py:337`), then paraphrase answered.
  5. `test_a_paraphrase_after_a_pattern_block_is_held`: only if a distinct assertion is needed beyond `test_enforce_hold_wins_over_a_pattern_block` (`:215`) and `test_pattern_block_row_carries_the_fields_and_stores_its_embedding` (`:315`). Add a thin one: seed pattern-block, paraphrase with the same injected words in `enforce`, assert `QueryBlockedSemanticDuplicateResponse` and `first_query_at` equals the seed row's timestamp (PRD-009 F4 parity).
  6. 23 h / 25 h: already `test_a_hold_never_extends_the_window` (`:235`). Add only a boundary variant if cheap: hold at 23 h in `shadow` is `shadow`, 25 h `no_candidates`. Otherwise map to the existing test.
  7. `test_exact_repeat_in_every_mode_is_todays_hold` parametrized `off|shadow|enforce` through `TestClient` on `/query` (default profile `chat`): second identical send's JSON == `{"status": "BLOCKED", "reason": "Duplicate query within 24 hours", "first_query_at": <seed ts>}` (exact dict, no `match` key), the hold row `_semantic == (None, None, None)`; plus `/v1` (`PROFILES="chat,code"`, parametrized the same) gives `error.code == "duplicate_request"`, never `semantic_duplicate_request`.
- **Validate**: `PYTHONUTF8=1 ... pytest -q -p no:cacheprovider tests/test_semantic_scope.py`

### Task 2: hard negatives, skips, `/v1` (same file)

- `test_hard_negatives_are_vetoed_and_answered` parametrized over four pairs (each wrapped in a sentence of at least 4 words, same words otherwise so the fake's similarity is well above 0.5): `call foo() on the report today` / `call bar() ...`, `... for Q3` / `... for Q4`, `please enable the cache now` / `please disable the cache now`, `rename it to "alpha" now` / `rename it to "beta" now`. Set `DUPLICATE_SEMANTIC_THRESHOLD=0.5` (settings monkeypatch) in `enforce`; assert `QuerySuccessResponse`, `_semantic[0] == "vetoed"`, and that the match id is the seed (so the candidate was really found: the veto, not "below", did it). **Verify each pair against `semantic_duplicates.distinguishing_tokens` before fixing the literal** (`tests/test_semantic_veto.py:57-71` has the real-model pairs; `disable` is in the negator set at `app/services/semantic_duplicates.py:66`).
- `test_v1_with_default_profiles_is_skipped_never_held`: `/v1` via `TestClient`, `DUPLICATE_SEMANTIC_MODE=enforce`, `PROFILES` left at default `"chat"`; two paraphrases both 200; both rows `semantic_outcome == "skipped_profile"`, no embedding rows, `fake_embedder.embed_calls == []`. (Existing `test_semantic_duplicate_is_400_semantic_duplicate_request` in `tests/test_v1_errors.py:170` covers the hold with `chat,code`; do not repeat it.)
- Short / long anchors: already `test_skipped_prompts_embed_nothing_and_store_nothing` (`tests/test_semantic_pipeline.py:270`, `skipped_short` / `skipped_long`); map, do not copy.

### Task 3: check order (same file)

- `test_check_order_is_authorization_usage_context_exact_semantic_patterns_redaction`: install spies like `test_query_pipeline_usage_limits.py:337-380` plus labels `usage` (`admit`), `semantic` (wrap `query_pipeline._semantic_step`, delegating) and `redact`. `enforce`, `fake_embedder`, answered request through `run_query`. Assert the **first-occurrence** index of `["authorize", "usage", "context_limit", "duplicate", "semantic", "pattern", "redact", "upstream"]` is strictly increasing (form of `test_query_pipeline_multiturn.py:218-241`), and that every label occurred.
- Two short-circuit variants: (a) exact repeat: trace contains `duplicate`, not `semantic`/`pattern`/`upstream`; (b) enforce semantic hold: trace ends at `semantic` (no `pattern`, no `redact`, no `upstream`). These pin "4b before 5" from both sides.

### Task 4: off is today (`tests/test_semantic_off_is_today.py`)

- Local `temp_db` override with `insert_user` and a `client = TestClient(app, headers=...)` as `tests/test_query_outcomes_regression.py:40-56`. Defaults only (do not set `DUPLICATE_SEMANTIC_MODE`; assert `settings.DUPLICATE_SEMANTIC_MODE == "off"` first so the test fails loudly if the default changes).
- `test_six_outcomes_are_byte_identical_and_leave_no_semantic_trace`: in one DB, replay the six outcomes (success, exact dup, pattern block, policy refusal, upstream 502, redactor 500). Compare `response.content` to the **expected bytes** built with `json.dumps(expected, separators=(",", ":")).encode()` from the same dicts that `tests/test_query_outcomes_regression.py` asserts (copy the six literals with a comment citing it; success body: assert via `response.json()` keys because `audit_id` varies, i.e. byte-compare after replacing `audit_id`). Then `SELECT COUNT(*) FROM dedup_embeddings` == 0 and every row has `semantic_outcome`, `semantic_match_id`, `semantic_similarity` all NULL; `query_pipeline.embed is None and query_pipeline.token_count is None` (never bound, `_bind_embedder` at `query_pipeline.py:483`).
- `test_off_replay_loads_neither_embedder_nor_onnxruntime_in_a_fresh_interpreter`: `database_url_factory`, `_env(..., DUPLICATE_SEMANTIC_MODE="off", PII_REDACTION_ENABLED="false")`, `_run(script, REPO_ROOT, env)`. The child script replays outcomes 1, 2, 3, 5 through `run_query` with injected `call_openrouter` (as `tests/test_semantic_pipeline.py:126-145`), then prints JSON `{"types": [...], "loaded": [m for m in ("onnxruntime", "tokenizers", "app.services.embedder") if m in sys.modules], "embeddings": <count>, "semantic_set": <count of rows with a non-NULL semantic_* column>}`. Assert `loaded == []`, `embeddings == 0`, `semantic_set == 0`. Also boot the app (`TestClient(app)` context) in the child, as `_OFF_SCRIPT` does, so lifespan is covered. Do not duplicate `test_off_mode_boot_imports_neither_embedder_nor_onnxruntime` (`test_semantic_off_no_import.py:56`): this one adds the six-outcome traffic.
- Opposite control: with `shadow` + `fake_embedder` the same first scenario DOES write an embedding (one assert) so the "empty" check is shown to be able to fail.

## End-to-End Tests

- [ ] `/query` HTTP: exact repeat in off/shadow/enforce returns the exact hold body (Task 1.7)
- [ ] `/v1` HTTP: default profiles skip, `chat,code` exact repeat keeps `duplicate_request` (Task 1.7, Task 2)
- [ ] Six-outcome replay through `TestClient(app)` at defaults and through a fresh interpreter (Task 4)

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_scope.py tests/test_semantic_off_is_today.py
# guard + neighbours, one call, after the new files pass:
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_pipeline.py tests/test_semantic_off_no_import.py tests/test_query_outcomes_regression.py
```

No app file is touched, so `test_untouched_app.py` is not needed; no test is renamed or removed. Do not run the full suite (CI does).

## Acceptance Criteria → Tasks → Tests

| AC bullet | Task | Test that proves it |
|-----------|------|---------------------|
| 1a another user's paraphrase answered | T1.1 | NEW `test_semantic_scope.py::test_another_users_paraphrase_is_answered`; shadow variant exists: `test_semantic_pipeline.py::test_another_users_identical_paraphrase_is_not_a_candidate` |
| 1b different system prompt / history answered | T1.2 | NEW `test_a_different_context_is_answered` |
| 1c after 502 / denied / limit-refused / flagged / `mark_audit_log_failed` answered | T1.3, T1.4 | NEW `test_a_prior_row_that_the_exact_tier_ignores_is_no_candidate`, `test_a_paraphrase_after_a_502_is_answered`; row-fields only: `test_semantic_pipeline.py::test_a_row_marked_failed_still_drops_out_of_the_lookup` |
| 1d after pattern block held | T1.5 | EXISTING `test_semantic_pipeline.py::test_enforce_hold_wins_over_a_pattern_block`; NEW thin `test_a_paraphrase_after_a_pattern_block_is_held` (timestamp parity) |
| 1e hold at 23 h not at 25 h | T1.6 | EXISTING `test_semantic_pipeline.py::test_a_hold_never_extends_the_window` |
| 1f exact repeat: today's hold, reason, `/v1` code, NULL | T1.7 | NEW `test_exact_repeat_in_every_mode_is_todays_hold`; shadow-only existing: `test_exact_hit_never_runs_4b` |
| 2a four hard negatives vetoed at 0.5 | T2 | NEW `test_hard_negatives_are_vetoed_and_answered` |
| 2b `/v1` default → `skipped_profile`, never held | T2 | NEW `test_v1_with_default_profiles_is_skipped_never_held`; pipeline-level: `test_a_profile_outside_the_list_is_skipped_without_loading_the_tokenizer` |
| 2c short / long anchors | T2 | EXISTING `test_semantic_pipeline.py::test_skipped_prompts_embed_nothing_and_store_nothing` |
| 3 off replay: bytes, empty table, NULL cols, no import | T4 | NEW `test_semantic_off_is_today.py::test_six_outcomes_are_byte_identical_and_leave_no_semantic_trace`, `::test_off_replay_loads_neither_embedder_nor_onnxruntime_in_a_fresh_interpreter` |
| 4 check order | T3 | NEW `test_semantic_scope.py::test_check_order_...` + two short-circuit variants |

Plus: all tasks completed, validation passes, new tests follow the STORY-008/009 helper pattern.

## Risks / Open Questions

- Some AC bullets are already covered (1d, 1e, 2c); the plan reuses them and adds thin variants only where a distinct assertion exists. If the implementer finds a new test would be a pure duplicate, map to the existing one in the report instead.
- Hard-negative literals must be checked against the veto's actual token rules (`foo()` as an identifier call, quoted strings, `disable` as a negator) before being pinned; adjust wording, not the veto.
- Importing helper names from `tests.test_semantic_pipeline` couples the files; if it collides with `setup`-fixture collection, move the 10-line helpers into `tests/_semantic_fakes.py` (a non-test module) instead.
- The 502 scenario's exception type through `run_query`: follow `test_upstream_failure_row_carries_the_fields_and_stores_nothing` (`:337`).
