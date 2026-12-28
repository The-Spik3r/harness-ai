---
id: STORY-007
prd: PRD-025
slug: last-resort-failure-row
title: "Every exit after the upstream call writes a row"
type: feature
priority: high
complexity: medium
phase: "3 - The pipeline"
status: done
labels: [backend, pipeline, audit]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-007-last-resort-failure-row.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-007-last-resort-failure-row.report.md
commit: b0d6da0
depends_on: [STORY-006]
blocks: [STORY-013]
skills: []
created: 2026-12-26
updated: 2026-12-27
---

# STORY-007: Every exit after the upstream call writes a row

## Description

As an auditor, I want an unexpected error after the model was called to leave a failure row, so that a paid call never disappears from the record.

## Acceptance Criteria

- [ ] Given the exit inventory in the plan and report, when each exit after the first upstream call gets an injected exception, then exactly one final row for that attempt exists, `success=0`, with `error_message` naming the exception class only
- [ ] Given an exception after the open row, when the last-resort arm runs, then it closes that row instead of adding one
- [ ] Given a chain whose first attempt failed with its own row, when the second attempt raises an unexpected exception, then the second attempt also gets a row
- [ ] Given a failure inside the last-resort arm, when it happens, then it is logged at ERROR and the original exception propagates unchanged
- [ ] Given a path that already writes its row (handled faults, refusals before step 7), when it runs, then no second row is written

## Technical Notes

- **Orchestrator decision (stories):** F4 says `row_written` is set by every `log_query` return. That is wrong twice: the open row is not a final row, and an earlier chain attempt's row does not cover the attempt in progress. The flag means *the current attempt has its final row* and resets when an attempt starts. PRD F4 amended.
- Runs in every mode, no switch (D8, OD7). Existing `log_query` count pins and call-site scanners in `tests/` need the new arm registered, with a comment citing PRD-025 D8.

## Dependencies

- **Blocked by**: STORY-006
- **Blocks**: STORY-013

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Pipeline), 6.1 (H3), F4, D8, T11
