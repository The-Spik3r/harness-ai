---
story: STORY-015
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-015-docs-and-roadmap.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: pending
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report — STORY-015: Docs, deployment notes, roadmap and README

**Plan**: `.agents/plans/PRD-024-semantic-duplicates/completed/STORY-015-docs-and-roadmap.plan.md`
**Epic Branch**: `epic/PRD-024-semantic-duplicates`
**Commit**: `pending`

## Summary

Documented the semantic duplicate tier where operators look: a `#### Semantic matching` subsection in `docs/features.md` (modes, scope, veto, eligibility, what it is not, audit table, response shapes, storage, the 0.98 sweep, the recall cost and the step-4b latency miss at 200 candidates), a `### Semantic duplicate tier` section in `docs/deployment.md`, the seven settings in `.env.example` and `docs/configuration.md`, the API shapes, the opt-in eval in `docs/testing.md`, the roadmap and the README. PRD-024 is `done`. No `app/` change.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Seven settings | `.env.example`, `docs/configuration.md` | ✅ |
| 2 | Semantic matching subsection | `docs/features.md` | ✅ |
| 3 | Deployment section | `docs/deployment.md` | ✅ |
| 4 | Opt-in eval | `docs/testing.md` | ✅ |
| 5 | API, roadmap, README | `docs/api.md`, `docs/roadmap.md`, `README.md` | ✅ |
| 6 | Docs pin | `tests/test_semantic_docs.py` | ✅ |
| 7 | PRD `status: done`, index | `PRD.md`, `index.md` | ✅ |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | ✅ (`ADMIN_TOKEN`/`OPENROUTER_API_KEY` dummies set) |
| Tests | ✅ 393 passed (`test_semantic_docs`, `test_mcp_docs`, `test_providers_docs`, `test_config`) |
| Draft grep | ✅ empty |
| Index | ✅ `errors: none` |
| Full suite | GitHub CI on push (user decision) |

## Deviations from Plan

- The 0.96 sweep row's recall (0.713) is published labelled "derived from the counts: 57/80" (orchestrator note).
- `.env.example` wording and the `docs/api.md` section anchor (`post-query--blocked-semantic-similarity`) are new; link and anchor tests pass.
- Added a line to `docs/testing.md` ("Several kinds of test are opt-in") to match the third opt-in flag.

## Tests Written

| Test File | Test Cases |
|-----------|------------|
| `tests/test_semantic_docs.py` | seven settings (field, env line, one configuration row with the code default), THRESHOLD_CODE stays commented, no "draft" next to PRD-024, 0.98 / `semantic_duplicate_request` / `semantic_eval` named |

## Acceptance Criteria

- [x] AC1 features subsection
- [x] AC2 deployment notes
- [x] AC3 `.env.example` seven settings
- [x] AC4 roadmap + README, no "draft"
- [x] AC5 PRD `done`, docs tests pass
