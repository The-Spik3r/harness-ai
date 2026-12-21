---
story: STORY-009
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-009-enforce-arm-and-doors.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: 9d7bc6f
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report — STORY-009: Enforce arm and doors

## Summary
In `enforce`, `_semantic_step` returns `outcome="blocked"` plus the match's timestamp; `run_conversation` writes one hold row (exact-hold fields plus `**semantic.row_fields`, no embedding, no upstream) and returns the new `QueryBlockedSemanticDuplicateResponse` (sibling of the exact hold, not a subclass). It is a member of `QueryResponse`, `QueryPipelineResult` and `v1_translate.QueryBlockedResponse`, with a `_VERDICTS` row (400, `semantic_duplicate_request`). Off and shadow are unchanged.

## Files Changed
- `app/models/schemas.py`, `app/services/query_pipeline.py`, `app/services/v1_translate.py` (UPDATE)
- `tests/_semantic_fakes.py` (CREATE: shared fake embedder + `fake_embedder` fixture)
- `tests/test_semantic_pipeline.py`, `tests/test_v1_errors.py`, `tests/test_v1_translate_result.py`, `tests/test_schemas.py`, `tests/test_pii_redaction_integration.py` (UPDATE)

## Validation
| Check | Result |
|---|---|
| Backend import | OK |
| Targeted pytest (test_semantic_pipeline, test_v1_errors, test_v1_translate_result, test_schemas, test_pii_redaction_integration, test_untouched_app, test_chat_state) | 397 passed, 0 failed, 0 skipped |
| Full suite | GitHub CI on push (user decision) |

## Deviations from Plan
- Fake embedder moved to `tests/_semantic_fakes.py` (orchestrator note) instead of importing from a test module.
- Union position: the new type is placed BEFORE `QueryBlockedUsageLimitResponse` in all three unions (not last), because `tests/test_schemas.py::test_query_blocked_usage_limit_response_is_the_last_member_of_query_response` pins usage-limit as last and must not be edited.
- `test_chat_state.py` ran (chat UI result-type dispatch); chat UI has no semantic arm until STORY-010 (renders the generic `internal_error` bubble under enforce).
- Old test `test_enforce_behaves_as_shadow_in_this_story` replaced and registered in `_DELIBERATELY_SUPERSEDED_TESTS`.

## Tests Written
`test_enforce_holds_a_match`, `test_enforce_hold_wins_over_a_pattern_block`, `test_enforce_answers_a_vetoed_and_a_below_candidate`, `test_a_hold_never_extends_the_window` (23 h held / 25 h answered), `test_post_query_twice[enforce]`, AST guard (11 sites / 8 after 4b), `test_semantic_duplicate_is_400_semantic_duplicate_request[json/sse]`, `_VERDICT_CASES` entry, two schema tests.

## Acceptance Criteria
- [x] AC1 hold row, no upstream, no embedding — test_enforce_holds_a_match
- [x] AC2 /query exact body; exact body unchanged — test_post_query_twice[enforce], test_schemas
- [x] AC3 /v1 400 + header + guard + streamed — test_v1_errors (json/sse), test_every_blocked_member_has_a_verdict
- [x] AC4 not a subclass — test_enforce_holds_a_match, test_schemas
- [x] AC5 23 h / 25 h — test_a_hold_never_extends_the_window
