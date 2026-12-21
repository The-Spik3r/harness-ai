---
id: STORY-003
prd: PRD-024
slug: semantic-settings
title: "Semantic duplicate settings and their validators"
type: technical
priority: high
complexity: small
phase: "1 - Spike and pin"
status: done
labels: [backend, config]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-003-semantic-settings.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-003-semantic-settings.report.md
commit: fbc36ab
depends_on: []
blocks: [STORY-007, STORY-008]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-003: Semantic duplicate settings and their validators

## Description

As a platform operator, I want one mode switch, a profile list, thresholds and limits validated at startup, so that a misconfiguration stops the boot with a message that names the variable and the rule.

## Acceptance Criteria

- [ ] Given no new env vars, when settings load, then `DUPLICATE_SEMANTIC_MODE="off"`, `DUPLICATE_SEMANTIC_PROFILES="chat"`, `DUPLICATE_SEMANTIC_THRESHOLD=0.95`, `DUPLICATE_SEMANTIC_THRESHOLD_CODE=None`, `DUPLICATE_SEMANTIC_MAX_CANDIDATES=200`, `DUPLICATE_SEMANTIC_MIN_WORDS=4`, and `DUPLICATE_SEMANTIC_MODEL_DIR` has its default
- [ ] Given a mode outside `off|shadow|enforce`, a threshold outside (0, 1], max candidates or min words < 1, a profile entry that is not a pattern profile, or an empty profile list with mode ≠ `off`, when settings load, then a `ValueError` names the variable, the rule and an example (the `OPENROUTER_BASE_URL` validator style)
- [ ] Given `DUPLICATE_SEMANTIC_THRESHOLD_CODE` unset, when a helper `semantic_threshold(profile)` is asked for `code`, then it returns the base threshold; when set, it returns the override; `chat` always gets the base
- [ ] Given mode `off`, when the app boots, then nothing else changes (the existing settings tests and suite pass unmodified)

## Technical Notes

- `app/config.py`; mirror how `PATTERN_PROFILE_DEFAULT` is validated against the pattern profiles. Find it with grep (PRD line refs predate PRD-018..023).
- **Orchestrator decision (stories):** the PRD names no model location. Add `DUPLICATE_SEMANTIC_MODEL_DIR: str` (default `models/minilm-l6-v2`, relative to the repo/app working dir; the Docker image sets it to the baked path in STORY-007). It is only read when mode ≠ `off`; this story does not check the directory exists (STORY-007's boot self-test does).
- Parsed profile list: expose a property/helper returning a `frozenset[str]` so the pipeline does not re-split the string per request.
- If a settings census/inventory test exists (grep `tests/` for one listing every setting), register the seven new names there with a comment citing PRD-024.

- Orchestrator decision (STORY-001 spike): the shipped default threshold is **0.95**, not the provisional 0.92 (0.92 held 3 hard negatives on the seed corpus; the worst veto-surviving hard negative scored 0.9402). See SPIKE.md §5. `THRESHOLD_CODE` stays unset by default (inherits); 0.97 remains the recommendation in docs if `code` is listed.

## Dependencies

- **Blocked by**: None
- **Blocks**: STORY-007, STORY-008

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Settings), 9.4, D6, D7, D8, D9, D10
