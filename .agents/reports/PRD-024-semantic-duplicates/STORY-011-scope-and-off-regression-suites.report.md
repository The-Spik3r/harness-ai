---
story: STORY-011
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-011-scope-and-off-regression-suites.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: pending
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report — STORY-011: Scope suite for the semantic tier and the off-is-today regression

## Summary
Test-only story, no app code. Two new files reuse the STORY-008/009 helpers by import: `tests/test_semantic_scope.py` (PRD-009 §6.3 matrix for the semantic lookup, four hard negatives, `/v1` profile skip, check order) and `tests/test_semantic_off_is_today.py` (six-outcome byte replay at defaults, NULL columns, empty `dedup_embeddings`, fresh-interpreter no-import).

## Validation
| Check | Result |
|-------|--------|
| Backend import | OK |
| `test_semantic_scope.py` | 27 passed |
| `test_semantic_off_is_today.py` | 3 passed |
| `test_semantic_pipeline.py` + `test_semantic_off_no_import.py` + `test_query_outcomes_regression.py` | 48 passed |
| Full suite | GitHub CI on push (user decision) |

## Files
- CREATE `tests/test_semantic_scope.py`, `tests/test_semantic_off_is_today.py`.

## Deviations from Plan
- The off test replaces the plan's `embed is None` check with monkeypatched `forbidden` stubs on `embed`, `token_count`, `find_semantic_candidates`, `insert_dedup_embedding` (a real-model test may have bound the embedder earlier in the process; any call fails).
- Task 1.6 (23 h / 25 h) not re-added: mapped to `test_a_hold_never_extends_the_window`. 2c mapped to `test_skipped_prompts_embed_nothing_and_store_nothing`.
- Added a same-context control to the context test and `test_a_paraphrase_after_mark_audit_log_failed_is_answered` (hold-row case added to the mutation matrix).
- Hard-negative literals prefixed with "please" and verified against `distinguishing_tokens` (`id:foo()`/`id:bar()`, `num:3`/`num:4`, `neg:disable`, `q:alpha`/`q:beta`).

## Acceptance Criteria
- [x] 1a another user answered: `test_another_users_paraphrase_is_answered`
- [x] 1b other system prompt / history answered (with same-context hold control): `test_a_different_context_is_answered`
- [x] 1c denied / limit / flagged / hold / failed prior rows and a 502: `test_a_prior_row_that_the_exact_tier_ignores_is_no_candidate`, `test_a_paraphrase_after_a_502_is_answered`, `test_a_paraphrase_after_mark_audit_log_failed_is_answered`
- [x] 1d pattern block held: `test_a_paraphrase_after_a_pattern_block_is_held` (+ existing `test_enforce_hold_wins_over_a_pattern_block`)
- [x] 1e 23 h / 25 h: existing `test_a_hold_never_extends_the_window`
- [x] 1f exact repeat in every mode, `/v1` `duplicate_request`: `test_exact_repeat_in_every_mode_is_todays_hold_on_query`, `..._keeps_the_v1_duplicate_code`
- [x] 2a four hard negatives vetoed at 0.5: `test_hard_negatives_are_vetoed_and_answered`
- [x] 2b `/v1` default profiles skipped: `test_v1_with_default_profiles_is_skipped_never_held`
- [x] 2c short/long anchors: existing `test_skipped_prompts_embed_nothing_and_store_nothing`
- [x] 3 off replay: `test_six_outcomes_are_byte_identical_and_leave_no_semantic_trace`, `test_off_replay_loads_neither_embedder_nor_onnxruntime_in_a_fresh_interpreter` (+ shadow control)
- [x] 4 check order + two short-circuits: `test_check_order_is_authorization_usage_context_exact_semantic_patterns_redaction`, `test_an_exact_repeat_short_circuits_...`, `test_a_semantic_hold_short_circuits_...`
