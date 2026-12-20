---
id: STORY-009
prd: PRD-024
slug: enforce-arm-and-doors
title: "Enforce arm: semantic hold row, QueryBlockedSemanticDuplicateResponse, /query and /v1 doors"
type: feature
priority: high
complexity: medium
phase: "3 - Pipeline, shadow first"
status: done
labels: [backend, api, v1]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-009-enforce-arm-and-doors.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-009-enforce-arm-and-doors.report.md
commit: pending
depends_on: [STORY-008]
blocks: [STORY-010, STORY-011]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-009: Enforce arm: semantic hold row, QueryBlockedSemanticDuplicateResponse, /query and /v1 doors

## Description

As an end user, I want an obvious rephrasing of a question I was just answered to be held with a reason that says it was similar and when I first asked, so that I am pointed at the answer I already have.

## Acceptance Criteria

- [ ] Given mode `enforce` and a semantic match, when the request runs, then one hold row is written (`was_duplicate_blocked=1`, `semantic_outcome='blocked'`, match id and similarity), nothing goes upstream, no embedding is stored, and the pipeline returns `QueryBlockedSemanticDuplicateResponse(status="BLOCKED", reason="Similar query within 24 hours", first_query_at=<matched row's timestamp>, match="semantic")`
- [ ] Given `POST /query`, when held, then 200 with exactly the PRD Section 10 body; the exact hold body stays byte-identical (no `match` field)
- [ ] Given `POST /v1/chat/completions`, when held, then 400 `invalid_request_error`, code `semantic_duplicate_request`, `x-should-retry: false`, the Section 10 message and `harness` block; `test_every_blocked_member_has_a_verdict` passes with the new union member; streamed `/v1` requests are refused the same way the exact hold refuses them
- [ ] Given the new response type, when checked, then it is not a subclass of `QueryBlockedDuplicateResponse`, and `isinstance(r, QueryBlockedDuplicateResponse)` is false for it
- [ ] Given a semantic hold at 23 h, when the same paraphrase is sent at 25 h, then it is not held by the hold row (holds are never candidates)

## Technical Notes

- `app/models/schemas.py`, `QueryPipelineResult` union, `app/routers/query.py` response model, `app/services/v1_translate.py` (`_VERDICTS` keyed by exact `type()`, `QueryBlockedResponse` union, a code constant next to `duplicate_request`).
- The hold row goes through the same refusal-row helper the exact hold uses, with the semantic fields set.
- Check any OpenAPI/schema snapshot tests and the chat UI's union handling: the chat UI bubble is STORY-010, but this story must not break the chat UI (an unknown result type must not crash it; verify with its existing tests).
- Tests: extend `tests/test_semantic_pipeline.py`; `/v1` door tests beside the existing `duplicate_request` ones.
- Orchestrator decision (STORY-008): step 4b is `_semantic_step(identity, messages, profile_name) -> _Semantic` in `app/services/query_pipeline.py`, called right after the exact hold; `enforce` currently returns outcome `shadow` at the `SemanticMatch` branch (comment cites STORY-009). Wire the hold there: outcome `blocked`, a hold row written through the same `log_query` + `**semantic.row_fields` pattern, and NO `_store_embedding` for the hold row (AC: never for holds). `_store_embedding` runs only after the pattern-block row and the step-8 success row. The AST guard `test_every_log_query_after_step_4b_passes_the_semantic_fields` asserts 10 `log_query` sites in `run_conversation`, 7 after 4b: a new hold row changes those counts. `dedup_parts` is computed inside the gated step, not at step 1. `AuditRef` now has `timestamp` (compare=False).

## Dependencies

- **Blocked by**: STORY-008
- **Blocks**: STORY-010, STORY-011

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Responses and doors), 10, F8, D11, D12, T5
