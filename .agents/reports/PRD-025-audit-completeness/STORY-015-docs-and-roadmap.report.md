---
story: STORY-015
prd: PRD-025
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-015-docs-and-roadmap.plan.md
epic_branch: epic/PRD-025-audit-completeness
commit: pending
status: COMPLETE
completed: 2026-12-27
---

# Implementation Report — STORY-015: Docs, deployment notes and roadmap

**Plan**: `.agents/plans/PRD-025-audit-completeness/completed/STORY-015-docs-and-roadmap.plan.md`
**Epic Branch**: `epic/PRD-025-audit-completeness`
**Commit**: `pending`

## Summary

Documentation only. The hole inventory, a "Turn on audit completeness" section and "Going back to
a build without PRD-025" are in `docs/deployment.md`; `features.md`, `api.md`,
`configuration.md`, `.env.example`, `README.md` and `roadmap.md` describe or point to what
shipped. PRD 6.1's H9 row is corrected.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Inventory, limits, turn it on, figures, rollback, false sentences | `docs/deployment.md` | ✅ |
| 2 | Behaviour | `docs/features.md` | ✅ |
| 3 | Fields, filter, endpoint, counters, SSE event | `docs/api.md` | ✅ |
| 4 | Four settings, pointer | `docs/configuration.md`, `.env.example`, `README.md` | ✅ |
| 5 | Ticks | `docs/roadmap.md` | ✅ |
| 6 | H9 wording | `PRD.md` | ✅ |

## Validation Results

| Check | Result |
|-------|--------|
| `test_mcp_docs`, `test_semantic_docs`, `test_providers_docs`, `test_config` | ✅ 452 passed, 0 failed, 0 skipped |
| Link and anchor check: every `docs/*.md` and `README.md` | ✅ 0 broken (deployment 25, decisions 8, api 29, configuration 26, features 90, roadmap 47, testing 13, README 103) |
| Backend import | ✅ |
| E2E | none (no code changes) |

Full suite: GitHub CI on push (user decision).

## Deviations from Plan

- **H4.** PRD 6.1 says a stalled write never fails. That was libSQL. On PostgreSQL the call fails
  after the statement timeout plus 1 s and the row is journaled, so the inventory says "Open:
  about 6 s": the deadline shortens the window, and a kill inside it still loses a buffered
  request's record. The PRD's H4 row is left as it is.
- The rollback heading is "Going back to a build without PRD-025", not "Rolling back from 0.7".
- Two more sentences made false, fixed in `docs/deployment.md`: "`audit_logs` is append-only"
  (a stream's row is updated) and "A journal entry written by either version drains on the other".
- The rollback steps add one the plan lacks: a dead instance's journal file on a shared volume is
  adopted only at startup, so it must be adopted before the status figures mean anything.
- `decisions.md`: no entry (no architecture change).
- Commit trailer names Claude Sonnet 5.6, the model that did the work; the shared brief names
  Opus 5.6.

## Files Changed

`docs/deployment.md`, `docs/features.md`, `docs/api.md`, `docs/configuration.md`,
`docs/roadmap.md`, `.env.example`, `README.md`, `.agents/PRDs/PRD-025-audit-completeness/PRD.md`.

## Tests Written

None: documentation only.

## Acceptance Criteria

- [x] Inventory with status and reason, T4 window, long stream reads `incomplete`
- [x] Settings, fields, filter, endpoint, counters, `storage_unavailable` event, first-token cost
- [x] Roadmap ticks; reasoning store open; PRD-025 item points to what shipped
- [x] Doc guards pass; added links resolve
