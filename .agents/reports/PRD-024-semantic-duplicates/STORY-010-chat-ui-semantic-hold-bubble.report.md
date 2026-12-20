---
story: STORY-010
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-010-chat-ui-semantic-hold-bubble.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: pending
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report — STORY-010: Chat UI semantic hold bubble

## Summary
New bubble kind `semantic_duplicate` (the `kind` column is open text: no migration). `ChatState._do_send` has an explicit `QueryBlockedSemanticDuplicateResponse` arm before the exact one; reload recomputes the semantic copy from `first_query_at`. A shared `_render_held` keeps the exact card byte-identical.

## Files
- `chat_ui/chat_ui/copy.py`: four semantic constants (two F8 strings + empty/unparseable fallbacks).
- `chat_ui/chat_ui/formatting.py`: `format_duplicate_info(..., semantic=False)`.
- `chat_ui/chat_ui/components/bubbles.py`: `_render_held`, `render_semantic_duplicate`.
- `chat_ui/chat_ui/components/chat.py`: `rx.match` arm.
- `chat_ui/chat_ui/state.py`: import, live arm, reload branch, stale comment (seven members).
- Tests: `tests/test_chat_semantic_hold.py` (new, 8), `tests/test_chat_components_import.py` (census), `tests/test_copy.py` (+1).

## Validation
| Check | Result |
|---|---|
| `from app.main import app` | OK |
| Targeted run 1 (startup guard, semantic hold, components import, copy, formatting, usage bubble, chat history) | 210 passed, 1 failed (my render test: JS-escaped em dash); fixed, file rerun 8 passed |
| `tests/test_chat_state.py -k "duplicate or kind"` (whole file not run: slow) | 23 passed, 130 deselected |
| Full suite | GitHub CI on push (user decision) |

## Deviations
None. Render check runs in a subprocess (components import as `chat_ui.copy`); the notice is compared in its JS-escaped form.

## Acceptance Criteria
- [x] AC1 semantic bubble, tag, two strings: `test_a_semantic_hold_builds_the_semantic_bubble`, `test_each_hold_renders_its_own_notice`, `test_copy.py`
- [x] AC2 exact copy unchanged: `test_the_exact_hold_is_unchanged` + existing tests untouched
- [x] AC3 reload restores semantic copy: `test_a_semantic_hold_survives_a_reload`, `test_legacy_and_unknown_kinds_still_restore`
- [x] AC4 arm before exact: `test_the_semantic_arm_precedes_the_exact_arm_in_do_send`

Rollback note: an older build reading `semantic_duplicate` rows shows `render_fallback`.
