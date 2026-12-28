---
id: STORY-013
prd: PRD-025
slug: completeness-proof-suite
title: "Off-is-today replay, kill-mid-stream e2e and the T4 window"
type: technical
priority: high
complexity: medium
phase: "6 - Visible, proven, documented"
status: done
labels: [testing, e2e]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-013-completeness-proof-suite.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-013-completeness-proof-suite.report.md
commit: a348d86
depends_on: [STORY-006, STORY-007, STORY-008, STORY-009, STORY-010]
blocks: [STORY-015]
skills: []
created: 2026-12-26
updated: 2026-12-27
---

# STORY-013: Off-is-today replay, kill-mid-stream e2e and the T4 window

## Description

As a security admin, I want the completeness claims proven end to end, so that the audit guarantee is evidence and not a statement.

## Acceptance Criteria

- [x] Given every switch off, when the recorded request types run, then the statement list per type equals a pinned `main` list, and `mcp_discovery` and the five columns stay empty (`tests/test_audit_completeness_off_is_today.py`)
- [x] Given the same scripted stream with the switch on and off, when the rows are compared column by column, then they differ only in `id`, `released_at`, `stream_owner`, `stream_state`
- [x] Given `--run-e2e`, when the API subprocess is killed after the first content chunk, 20 runs through `/v1` and 20 through the chat sink, then 40 of 40 leave exactly one `open` row for the `completion_id`, and after a forced-clock sweep it reads `incomplete`
- [x] Given a database that recovers with journaled rows, when the time from recovery to the last drained row is measured (`--run-chaos`), then the figure is recorded in the report for STORY-015

## Technical Notes

- Reuse what STORY-006 and 009 already prove; add only what is missing.
- The e2e needs its own server (a database URL of its own); the chaos test uses `HARNESS_TEST_PG_CONTAINER`. Independent kill runs may share one server, a few at a time.

## Dependencies

- **Blocked by**: STORY-006, STORY-007, STORY-008, STORY-009, STORY-010
- **Blocks**: STORY-015

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 9.2 (Invariants), 11, D12
