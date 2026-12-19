---
story: STORY-002
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-002-dedup-parts-and-context-hash.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: 75e2e96
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report - STORY-002: dedup_parts and dedup_context_hash

## Summary

`dedup_key` is split into `dedup_parts` (all validation + anchor/prefix halves, returning frozen `DedupParts`) and a one-line composition. Added `SEMANTIC_CONTEXT_VERSION = "s1"` and `dedup_context_hash`. Key bytes unchanged.

## Validation

| Check | Result |
|-------|--------|
| Backend import | OK |
| Tests (test_dedup_parts, test_dedup_key, test_query_pipeline_dedup_key, test_pii_dedup_isolation, test_untouched_app, test_duplicate_checker) | 190 passed, 0 failed, 0 skipped |
| Full suite | GitHub CI on push (user decision) |

## Files Changed

- `app/services/duplicate_checker.py` UPDATE
- `tests/test_dedup_parts.py` CREATE
- `tests/test_pii_dedup_isolation.py` UPDATE (census)

## Deviations from Plan

The plan said no census guard was affected. `test_hash_prompt_call_sites_are_exactly_the_three_audited_ones` counts `hash_prompt(` call sites; `duplicate_checker.py` now has one (was two, one per branch). Updated the expected count 2 -> 1 with a PRD-024 comment. No behavior change; the pinned dedup tests are unmodified.

## Acceptance Criteria

- [x] AC1 pinned tests pass unmodified, key byte-identical (test_dedup_key.py, test_query_pipeline_dedup_key.py, test_dedup_parts.py composition test)
- [x] AC2 anchor/prefix_hash per branch (test_dedup_parts.py tool-free / tool-shaped / tool-final)
- [x] AC3 context hash equal across anchors, differs across user/prefix
- [x] AC4 identical ValueErrors
