---
id: STORY-006
prd: PRD-025
slug: pipeline-write-ahead
title: "Write-ahead row before the first real-time release, and every arm closes it"
type: feature
priority: high
complexity: large
phase: "3 - The pipeline"
status: done
labels: [backend, pipeline, streaming]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-006-pipeline-write-ahead.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-006-pipeline-write-ahead.report.md
commit: 5affe8d
depends_on: [STORY-004, STORY-005]
blocks: [STORY-007, STORY-008, STORY-012, STORY-013, STORY-014]
skills: []
created: 2026-12-26
updated: 2026-12-27
---

# STORY-006: Write-ahead row before the first real-time release, and every arm closes it

## Description

As an auditor, I want a real-time answer to have a row before any of it is released, so that a crash never leaves released text unrecorded.

## Acceptance Criteria

- [x] Given the switch on and a real-time request, when the first non-empty content, reasoning or end-of-stream remainder is about to be released, then the `open` row is committed or journaled first (a recording sink proves the order), carries the F1 fields, and is written once per request
- [x] Given neither the database nor the journal accepts the open row, when the first segment is ready, then zero content and reasoning reach the sink, the upstream generator is closed, nothing is charged, and `/v1` sends role chunk, `storage_unavailable`, `[DONE]`; the chat UI shows its existing copy
- [x] Given a stream that finishes, when step 8 runs, then the same row is `closed` and every column except `id`, `released_at`, `stream_owner`, `stream_state` equals what the switch-off run writes for the same script
- [x] Given a failure after the release (provider fault, gate fault, step-8 redaction fault), when its row is written, then it closes the open row; on a chain, earlier failed attempts keep their own rows with `stream_state` NULL
- [x] Given every `log_query` call site reachable after the open row, when the source-scanning test runs, then each passes the closing fields, and removing one fails it
- [x] Given the switch off, or a buffered or progress-only request, when it runs, then no extra statement is issued and the columns stay NULL

## Technical Notes

- `stream_attempt`, `_log_failed_attempt`, the step-8 redaction-failure row and the success row in `app/services/query_pipeline.py`.
- A stream that ends with no release writes no open row and its row keeps `stream_state` NULL.
- `_SafeSink` swallows sink faults, so the fail-closed error must come from the row write, outside any sink call. `AuditUnavailableError` is not an `UpstreamError`, so `chain.run` must not fall back on it.
- `stream_owner` is the `instance` value `GET /storage/status` reports.

## Dependencies

- **Blocked by**: STORY-004, STORY-005
- **Blocks**: STORY-007, STORY-008, STORY-012, STORY-013, STORY-014

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Pipeline), 6.2, 6.5, F1, D1, D3, D4, T2, T13
