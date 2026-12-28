---
id: STORY-003
prd: PRD-025
slug: audit-columns-and-summary
title: "Five audit columns, the stream-state index, and the failed-attempts rule"
type: feature
priority: high
complexity: medium
phase: "2 - Schema, keyed close, sweep"
status: done
labels: [backend, storage]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-003-audit-columns-and-summary.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-003-audit-columns-and-summary.report.md
commit: a39c579
depends_on: []
blocks: [STORY-004, STORY-005, STORY-010]
skills: []
created: 2026-12-26
updated: 2026-12-26
---

# STORY-003: Five audit columns, the stream-state index, and the failed-attempts rule

## Description

As an auditor, I want the audit row to be able to say that a stream is open, closed or incomplete and what reasoning was delivered, so that these facts have a place in the record.

## Acceptance Criteria

- [x] Given a pre-PRD-025 database, when `init_db()` runs, then `audit_logs` gains `stream_state`, `released_at`, `stream_owner`, `reasoning_hash` (TEXT) and `reasoning_chars` (INTEGER), nullable, no default, no backfill, plus `idx_audit_logs_stream_state(stream_state, released_at)`, and a second boot changes nothing
- [x] Given an `AuditLog` with the five fields set, when inserted and read back, then every value round-trips; a row that sets none stores NULL in all five
- [x] Given the fields on `AuditLog`, when an entry goes through the journal encode/decode, then they survive, and a journal line written by 0.6.0 without them still decodes with `None`
- [x] Given `open`, `incomplete`, `closed` failed and legacy failed rows with `attempt` set, when the summary runs, then `open` is not counted as a failed attempt and the other three are
- [x] Given `_PRIOR_QUERY_PREDICATES` and `find_duplicate_timestamp`'s SQL, when compared with `main`, then they are byte-identical, and an `open` row (`success=0`) is never a prior query

## Technical Notes

- `app/db/models.py` (`AUDIT_LOGS_ADDED_COLUMNS`, `CREATE_AUDIT_LOGS_TABLE`, `AuditLog`), `app/db/database.py` (`_INSERT_AUDIT_LOG_SQL`, `_insert_audit_row`, `_row_to_audit_log`, `_SUMMARY_SQL`, `_FAILED_ATTEMPTS_WHERE`).
- The insert stays `DO NOTHING` here; the close upsert is STORY-004, the sweep STORY-005, the `/audit` fields STORY-012.
- The index must be created after the added columns exist on an upgraded database. Schema inventory guards: grep `tests/` for an existing index name.

## Dependencies

- **Blocked by**: None
- **Blocks**: STORY-004, STORY-005, STORY-010

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Schema), 6.5, 10
