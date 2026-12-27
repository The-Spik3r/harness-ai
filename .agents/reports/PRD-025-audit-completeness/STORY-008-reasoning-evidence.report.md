---
story: STORY-008
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-008-reasoning-evidence.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: bcb8fb7
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-008: Reasoning hash and length on the row

**Plan**: `.agents/plans/PRD-025-audit-completeness/completed/STORY-008-reasoning-evidence.plan.md`
**Epic Branch**: `epic/PRD-025-audit-completeness` (committed on `wt/PRD-025/STORY-008`)
**Commit**: `bcb8fb7`

## Summary

`audit_logs.reasoning_hash` / `reasoning_chars` are now filled: the SHA-256 and length of the
reasoning the answering attempt handed to the sink (real time), or of the redacted reasoning a
buffered response returns. Both are NULL when nothing was delivered. Only the hash and length
leave `_reasoning_evidence`; no log line was added.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Helper and per-attempt accumulation | `app/services/query_pipeline.py` | done |
| 2 | Spread into the failure, step-8 and success rows | `app/services/query_pipeline.py` | done |
| 3 | Tests | `tests/test_query_pipeline_reasoning_evidence.py` | done |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| Frontend lint | n/a (no `frontend/`, `chat_ui/` untouched) |
| New tests | 18 passed (15 of them fail with the app change reverted; the 3 NULL cases pass) |
| Server A: new file, streaming, chain_stream, write_ahead, differential, audit_realtime | 111 passed, 0 failed, 0 skipped |
| Server B: audit_fields, pii_profiles, gates, untouched_app, run_conversation, delivery, chain | 261 passed, 0 failed, 0 skipped |
| E2E | `/v1/chat/completions`, `stream` true and false, through `TestClient` (in the new file) |
| Full suite | GitHub CI on push (user decision) |

The `curl localhost:8000/health` step was not run: the app on port 8000 is the user's.

## Deviations from Plan

None in the code. The surrogate test also drives a split pair through the pipeline.

## Known limits (accepted with the plan)

- `open` / `incomplete` rows can say `reasoning_shown=True` with NULL evidence. The equivalence
  "hash not NULL iff reasoning shown" holds for closed and final rows only (STORY-012/013/015).
- STORY-007's new row, after the merge, needs `**_reasoning_evidence("".join(reasoning_delivered))`.
- "Delivered" means handed to the sink, not proof the client read it.

## Acceptance Criteria

- [x] Real time: hash and length of the concatenated text the sink received
- [x] Buffered `reasoning:view`: both describe the returned redacted reasoning
- [x] Nothing delivered: both NULL
- [x] Fault after delivery: the failure row carries it, releasing attempt only
- [x] The text is in no row, journal line or log
