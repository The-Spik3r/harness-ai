---
id: STORY-009
prd: PRD-025
slug: audit-write-deadline
title: "A stalled audit write is journaled after a deadline"
type: feature
priority: high
complexity: medium
phase: "4 - Stalls"
status: done
labels: [backend, storage, resilience]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-009-audit-write-deadline.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-009-audit-write-deadline.report.md
commit: c67e539
depends_on: [STORY-002, STORY-004]
blocks: [STORY-013]
skills: []
created: 2026-12-26
updated: 2026-12-27
---

# STORY-009: A stalled audit write is journaled after a deadline

## Description

As a platform operator, I want an audit write that stalls to be journaled after a deadline, so that a silent database neither hides a paid answer's record nor holds the answer.

## Acceptance Criteria

- [x] Given a deadline and a blocked insert, when `log_query` or `action_audit.record(..., audit_ref=...)` passes it, then the entry (decisions included) is journaled, a WARNING names user and `write_id`, `audit_writes_stalled` grows by 1, and the call returns as on `StorageUnavailableError`
- [x] Given the stalled insert lands later, before or after the drain, when both finish, then one row exists per `write_id`, and a late `open` never reverts a `closed`
- [x] Given the MCP pre-forward write with the deadline on, when it stalls, then the call is not forwarded until it returns and nothing is journaled
- [x] Given the deadline off, when writes run, then no executor thread is created and the write runs on the caller's thread; given it on and a healthy database, then nothing is journaled
- [x] Given `--run-chaos` and `docker pause` during step 8 with a 2 s deadline, when the buffered request finishes, then it is released within 2.5 s of step 8 and, after unpause, `COUNT(*) WHERE write_id=?` is 1, 5 of 5 runs

## Technical Notes

- Bounded executor of `PIPELINE_MAX_WORKERS` threads, lazily created; `cancel()` on expiry. An expiry is not reported to the breaker (OD4).
- The chaos test names its server through `HARNESS_TEST_PG_CONTAINER`, which already exists: a parallel slot pauses its own server only.
- **Orchestrator decision (PostgreSQL, 2026-12-27):** the executor design stands. The spike's objection (the libSQL driver froze every thread, so `future.result(timeout)` returned late) does not apply to psycopg. A stalled call now also ends by itself after about 6 s (`DB_STATEMENT_TIMEOUT_SECONDS` + 1 s) with `StorageUnavailableError`, which already journals; the deadline is useful below that, so document 2 s as the recommended value, not 5.
- The connection pool holds `PIPELINE_MAX_WORKERS` + 4. A worker waiting on the executor uses no connection, but an abandoned stalled call keeps one until its own time limit: cover a pool full of stalled calls in the plan.
- When the journal append also fails after an expiry, `AuditUnavailableError` propagates as today.

## Dependencies

- **Blocked by**: STORY-002, STORY-004
- **Blocks**: STORY-013

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Stalled writes), 6.6, F3, D7, T7, T8
