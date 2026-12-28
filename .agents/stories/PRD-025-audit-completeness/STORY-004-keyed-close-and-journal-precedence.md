---
id: STORY-004
prd: PRD-025
slug: keyed-close-and-journal-precedence
title: "One row per write_id: the closing upsert, journal supersede and drain precedence"
type: feature
priority: high
complexity: large
phase: "2 - Schema, keyed close, sweep"
status: done
labels: [backend, storage, audit]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-004-keyed-close-and-journal-precedence.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-004-keyed-close-and-journal-precedence.report.md
commit: 7579558
depends_on: [STORY-001, STORY-002, STORY-003]
blocks: [STORY-006, STORY-009]
skills: []
created: 2026-12-26
updated: 2026-12-27
---

# STORY-004: One row per write_id: the closing upsert, journal supersede and drain precedence

## Description

As an auditor, I want the final row of a request always to win over its open row, whatever order the writes land in, so that one request has exactly one truthful row.

## Acceptance Criteria

- [x] Given `log_query(write_id=, stream_state=, released_at=, stream_owner=, reasoning_hash=, reasoning_chars=)`, when a `write_id` is passed, then it is used as is; when it is not, one is minted and the statement text is the one 0.6.0 issues
- [x] Given each cell of the PRD 6.4 table, when an `open` or `closed` entry meets no row, an `open`, an `incomplete` or a `closed` row, then the outcome is the table's, `id`, `released_at` and `stream_owner` of the first row survive a close, and the returned id is the row's in every case
- [x] Given the five orderings (open journaled then close direct; close journaled then open drained; sweep before close; close before sweep; stalled open landing after close), when each runs, then one row remains, with the closed values whenever a close happened
- [x] Given a pending `open` journal entry, when a `closed` entry with the same `write_id` is appended, then it supersedes the open one (durably, across a reopen and an adoption); any other duplicate `write_id` is still a `ValueError`, and an `open` never supersedes a `closed`
- [x] Given a drain of the `open` entry in flight, when the `closed` entry supersedes it before `mark_drained`, then the closed entry stays pending and is drained afterwards, and a held-back `open` does not hold back its `closed`
- [x] Given `_INSERT_AUDIT_LOG_SQL`'s columns and the generated `DO UPDATE SET` list, when compared, then they are equal except `write_id`, `released_at` and `stream_owner`

## Technical Notes

- **Orchestrator decision (stories):** `mark_drained(write_id)` pops whatever entry is pending for the key today, so a supersede between `pending()` and `mark_drained` would drop the close. Draining must identify the entry it drained, not just its key. PRD 6.4 amended.
- **Orchestrator decision (stories):** `SET` excludes `released_at` and `stream_owner` (PRD 6.4), so the F2 equality test is `SET` = insert columns minus `write_id`, `released_at`, `stream_owner`.
- Calls `storage_counters` `stream_rows_opened` / `stream_rows_closed` where the row is durably recorded (commit or journal), once per `log_query`, never per drain.
- Nothing in the pipeline passes these arguments yet (STORY-006). Use the STORY-001 result for the SQL form. In-process sweep in the ordering suite: use the raw `UPDATE` if STORY-005 is not merged.

## Dependencies

- **Blocked by**: STORY-001, STORY-002, STORY-003
- **Blocks**: STORY-006, STORY-009

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Keyed close), 6.4, 6.7, F2, D2, D6, T4, T5
