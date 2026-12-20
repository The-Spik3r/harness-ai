---
story: STORY-006
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-006-veto-and-best-match.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: pending
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report - STORY-006: semantic_duplicates, eligibility, lexical veto and best match (pure)

## Summary

New stdlib-only module `app/services/semantic_duplicates.py`: `distinguishing_tokens`, `veto_fingerprint`, `encode_embedding`/`decode_embedding` (float32 LE), `eligibility`, `best_match`, frozen `SemanticMatch`/`SemanticMiss`, `SEMANTIC_REASONS`, `MAX_WORDPIECES`. Not wired into the pipeline (STORY-008).

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| tests/test_semantic_veto.py + test_pii_dedup_isolation.py::test_duplicate_checker_has_no_redaction_dependency + test_untouched_app.py | 62 passed |
| Full suite | GitHub CI on push (user decision) |

## Files Changed

`app/services/semantic_duplicates.py` (CREATE), `tests/test_semantic_veto.py` (CREATE), `tests/test_pii_dedup_isolation.py` (guard extended in place).

## Deviations from Plan

- Detection of a camelCase identifier (`fooBar`) is case-sensitive (inner capital), so `fooBar` vs `foobar` differ; the plan's "equal by design" is not achievable with that rule. Documented in the docstring; the casing-equality test uses `Fooo_Bar`/`fooo_bar`.
- Threshold-inclusive test uses similarity 1.0 because stored vectors are float32 (0.95 is not exactly representable).
- `vetoed` reading as confirmed by the orchestrator: only when the best vetoed candidate reaches the threshold.

## Acceptance Criteria

- [x] Token classes differ / noise equal: `test_distinguishing_tokens_*`
- [x] Best match, veto first, tie to earliest: `test_best_match_*`
- [x] vetoed / below / no_candidates, 4 places: `test_best_match_vetoed_*`, `_below_*`, `_no_candidates`, `_rounds_to_four_places`
- [x] Eligibility: `test_eligibility_*`
- [x] Purity / guard: `test_semantic_duplicates_is_pure`, `test_duplicate_checker_has_no_redaction_dependency`
