---
id: STORY-005
prd: PRD-025
slug: stale-stream-sweep
title: "The stale-stream sweep, at boot and on the drainer thread"
type: feature
priority: high
complexity: small
phase: "2 - Schema, keyed close, sweep"
status: done
labels: [backend, storage]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-005-stale-stream-sweep.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-005-stale-stream-sweep.report.md
commit: ff8cb6a
depends_on: [STORY-002, STORY-003]
blocks: [STORY-006]
skills: []
created: 2026-12-26
updated: 2026-12-27
---

# STORY-005: The stale-stream sweep, at boot and on the drainer thread

## Description

As an auditor, I want a stream whose process died to be marked incomplete, so that an open row does not look in-flight forever.

## Acceptance Criteria

- [x] Given `open` rows older and newer than the cutoff and `closed`, `incomplete` and legacy rows, when `sweep_stale_stream_rows(cutoff, message)` runs, then only the older `open` rows become `incomplete` with the F7 message, the count is returned, and a second run returns 0
- [x] Given the switch on, when the drainer runs, then the sweep runs at most every 60 s, only while the breaker is `closed` (never as its probe), also while the journal is empty, and a failing sweep neither kills the thread nor stops draining
- [x] Given the switch on, when `init_db()` runs, then one sweep runs; given it off, then neither path issues a statement
- [x] Given a sweep that changed rows, when it finishes, then one INFO line carries the count only and `stream_rows_swept` grows by it; a sweep that changed nothing logs nothing

## Technical Notes

- **Orchestrator decision (stories):** with the switch off the boot sweep does not run either (PRD 4 said `init_db()` unconditionally; D13 requires 0.6.0's statements).
- `app/db/journal_drainer.py` `_run`/`_tick`; keep the clock injectable. 60 s is a constant (PRD 6.10). Register the new function in `tests/test_db_resilience_retry.py`.

## Dependencies

- **Blocked by**: STORY-002, STORY-003
- **Blocks**: STORY-006

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Sweep), 6.3, 6.7, F7, D5, T3
