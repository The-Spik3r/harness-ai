---
id: STORY-011
prd: PRD-024
slug: scope-and-off-regression-suites
title: "Scope suite for the semantic tier and the off-is-today regression"
type: technical
priority: high
complexity: medium
phase: "3 - Pipeline, shadow first"
status: done
labels: [tests, security]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-011-scope-and-off-regression-suites.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-011-scope-and-off-regression-suites.report.md
commit: 74cbbd4
depends_on: [STORY-008, STORY-009]
blocks: [STORY-015]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-011: Scope suite for the semantic tier and the off-is-today regression

## Description

As a security admin, I want every boundary PRD-009 drew asserted for the semantic tier, and `off` proved to be today's harness, so that the feature cannot widen the control or change anything until enabled.

## Acceptance Criteria

- [ ] Given `tests/test_semantic_scope.py` (fake embedder, `enforce`), when run, then: another user's paraphrase → answered; a different system prompt or history → answered; a paraphrase after a failed (502), denied, limit-refused, flagged or `mark_audit_log_failed` row → answered; after a pattern **block** → held; a hold at 23 h does not hold at 25 h; an exact repeat in any mode → today's exact hold, reason, `/v1` code and `semantic_outcome` NULL
- [ ] Given `foo()`/`bar()`, `Q3`/`Q4`, `enable`/`disable`, `"alpha"`/`"beta"` with the threshold forced to 0.5, when sent, then `vetoed` and answered; `/v1` with default settings → `skipped_profile`, never held; short and over-256-wordpiece anchors → `skipped_short` / `skipped_long`
- [ ] Given `tests/test_semantic_off_is_today.py`, when it replays the six-outcome regression with defaults, then response bodies are byte-identical to the expected ones, `dedup_embeddings` is empty, every `semantic_*` column is `NULL`, and neither `app.services.embedder` nor `onnxruntime` is imported
- [ ] Given the check-order invariant, when asserted, then authorization → usage → context → exact → semantic → patterns → redaction holds (e.g. a spy order list)

## Technical Notes

- Cover every row of PRD-009 Section 6.3's table for the semantic tier; read that table in `.agents/PRDs/PRD-009-*/PRD.md` (section only).
- Do not duplicate tests STORY-008/009 already wrote: reference or extend them, and list in the report which AC is proved where.
- The "six-outcome regression": find the existing test that pins the six pipeline outcomes (grep `tests/` for it) and replay its scenarios.

## Dependencies

- **Blocked by**: STORY-008, STORY-009
- **Blocks**: STORY-015

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 9.2 (invariants), 11 (Functional requirements), user stories 2, 3, 5, 7
