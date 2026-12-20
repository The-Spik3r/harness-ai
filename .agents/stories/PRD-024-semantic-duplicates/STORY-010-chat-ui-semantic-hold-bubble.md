---
id: STORY-010
prd: PRD-024
slug: chat-ui-semantic-hold-bubble
title: "Chat UI: semantic hold bubble and copy, restored on reload"
type: feature
priority: medium
complexity: small
phase: "3 - Pipeline, shadow first"
status: done
labels: [chat-ui, copy]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-010-chat-ui-semantic-hold-bubble.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-010-chat-ui-semantic-hold-bubble.report.md
commit: 353670c
depends_on: [STORY-009]
blocks: [STORY-015]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-010: Chat UI: semantic hold bubble and copy, restored on reload

## Description

As an end user, I want a semantic hold to tell me what it matched, when, and how to ask something different, so that I am not told to reword (which semantic matching makes wrong advice).

## Acceptance Criteria

- [ ] Given a `QueryBlockedSemanticDuplicateResponse`, when the chat UI receives it, then it shows a held bubble tagged `HELD` (`TAG_DUPLICATE`) with *"Very close to a question you asked {relative} ({absolute})."* and *"If you're asking something different, say what's different — a name, a number, a file."*
- [ ] Given an exact hold, when shown, then its copy is unchanged ("Change the wording before you send it again.")
- [ ] Given a session with a semantic hold, when reloaded, then the semantic bubble and copy are restored (not the exact copy)
- [ ] Given the branch, when written, then it sits beside the exact-hold `isinstance` branch in `chat_ui/chat_ui/state.py` and is checked before it is reached (the types are unrelated, D11, so order only matters for clarity)

## Technical Notes

- `chat_ui/chat_ui/state.py`, `chat_ui/chat_ui/copy.py`; find how a held message is persisted to `chat_messages` and how reload rebuilds its bubble (the restore path must distinguish semantic from exact: a stored kind/marker, following how the exact hold is stored).
- The `frontend-design` skill does not apply: copy inside an existing component (PRD Section 8 skill note).
- Validation: `tests/test_chat_ui_startup_guard.py` plus the chat UI tests that cover the exact hold bubble.
- Orchestrator decision (STORY-009): `QueryBlockedSemanticDuplicateResponse` (`app/models/schemas.py`: status, reason, first_query_at, match="semantic") is a sibling, not a subclass, of `QueryBlockedDuplicateResponse`, so the chat UI's exact-duplicate arm (`chat_ui/chat_ui/state.py` ~:1461) does not catch it; today it falls to the generic `else` arm (~:1535) and shows an `internal_error` bubble "Unhandled response type". Add an explicit arm for the new type. It sits before `QueryBlockedUsageLimitResponse` in every union (a PRD-019 guard pins usage-limit last). Mode-on tests should use `tests/_semantic_fakes.py` (`fake_embedder`).

## Dependencies

- **Blocked by**: STORY-009
- **Blocks**: STORY-015

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 3 (End User), 4 (Responses and doors), F8, D11
