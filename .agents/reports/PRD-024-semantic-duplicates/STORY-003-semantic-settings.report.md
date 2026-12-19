---
story: STORY-003
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-003-semantic-settings.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: pending
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report - STORY-003: Semantic duplicate settings and their validators

## Summary

Seven `DUPLICATE_SEMANTIC_*` settings, their validators, `Settings.semantic_profiles` (frozenset property) and `Settings.semantic_threshold(profile)`, plus the pattern-profile membership check in `pattern_config.load()`. Off changes nothing; no existing test edited.

## Validation

| Check | Result |
|-------|--------|
| Backend import | OK |
| Tests (test_config, test_pattern_config, test_untouched_app) | 443 passed, 0 failed, 0 skipped |
| Full suite | GitHub CI on push (user decision) |

## Files Changed

- `app/config.py` UPDATE
- `app/services/pattern_config.py` UPDATE (`_check_semantic_profiles`, two call sites)
- `tests/test_config.py`, `tests/test_pattern_config.py` UPDATE (appended blocks)

## Deviations from Plan (orchestrator-approved)

- Profile membership is checked by `pattern_config._check_semantic_profiles` at `load()` (PatternConfigError, skipped when mode is off), not a ValueError in Settings: profiles come from PATTERNS_FILE and pattern_config imports settings.
- `DUPLICATE_SEMANTIC_MODE` is `str` plus a field validator (pydantic's Literal message names no example); accepted values stay closed (off|shadow|enforce).

## Acceptance Criteria

- [x] AC1 defaults: `test_duplicate_semantic_defaults`
- [x] AC2 invalid values name variable, rule, example: `test_duplicate_semantic_*_is_a_startup_error`, `test_semantic_profile_not_in_policy_is_rejected_*`
- [x] AC3 `semantic_threshold`: `test_semantic_threshold_code_override`
- [x] AC4 off changes nothing: `test_semantic_profiles_unchecked_when_off`, existing tests unmodified
