---
id: STORY-001
prd: PRD-025
slug: spike-driver-and-runtime-facts
title: "Spike: upsert WHERE, racing keyed inserts, generator close, kill mid-stream"
type: spike
priority: high
complexity: small
phase: "1 - Verify and configure"
status: done
labels: [backend, storage, research]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-001-spike-driver-and-runtime-facts.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-001-spike-driver-and-runtime-facts.report.md
commit: 7906837
depends_on: []
blocks: [STORY-004]
skills: []
created: 2026-12-26
updated: 2026-12-26
---

# STORY-001: Spike: upsert WHERE, racing keyed inserts, generator close, kill mid-stream

## Description

As a platform operator, I want the driver and runtime facts this PRD relies on measured before any SQL lands, so that the audit guarantees rest on observed behaviour.

## Acceptance Criteria

- [ ] Given the pinned driver and server, when `INSERT ... ON CONFLICT(write_id) DO UPDATE SET ... WHERE audit_logs.stream_state IN ('open','incomplete') RETURNING id` runs, then the spike records what `RETURNING` yields and what the row holds when the `WHERE` is true, when it is false and when there is no conflict, inside a transaction and outside one
- [ ] Given a keyed insert still running on thread A, when thread B issues the same keyed insert through the shared client, then the spike records the row count, any driver error and whether B waits for A
- [ ] Given each streaming adapter (OpenAI-compatible, Anthropic) over a local slow HTTP server, when the consumer calls `.close()` on the generator mid-stream, then the spike records whether the HTTP connection is released; and whether httpx's timeout bounds a stream that keeps sending longer than the timeout
- [ ] Given an API subprocess streaming from the stub upstream, when it is killed after the first content chunk, then the spike records that the kill is reliable on Windows, and what differs on Linux
- [ ] Given `.agents/spikes/PRD-025-driver-and-runtime.md`, when read, then every fact in the PRD's *Not verified* list assigned to STORY-001 is marked confirmed, refuted (with the fallback to use) or not verified, and one `insert_audit_log` has a measured p50/p95

## Technical Notes

- Research only: probes live in the scratchpad or inside the report, no app code and no new test files.
- Fallback if the upsert `WHERE` misbehaves: PRD Risk 1 (`UPDATE ... WHERE write_id=? AND stream_state IN (...)`, then the keyed insert, in one unit of work).
- Probe through `app.db.database`'s own connection wrapper, not a bare driver connection, so the result is what the app sees.

## Dependencies

- **Blocked by**: None
- **Blocks**: STORY-004

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 12 (Phase 1), 14 (Risk 1), 15 (Not verified)
