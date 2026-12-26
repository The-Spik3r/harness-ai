---
id: STORY-002
prd: PRD-025
slug: settings-and-storage-counters
title: "Four audit settings and the four stream/stall counters"
type: feature
priority: high
complexity: small
phase: "1 - Verify and configure"
status: done
labels: [backend, config, api]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-002-settings-and-storage-counters.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-002-settings-and-storage-counters.report.md
commit: 93459ac
depends_on: []
blocks: [STORY-004, STORY-005, STORY-009, STORY-010]
skills: []
created: 2026-12-26
updated: 2026-12-26
---

# STORY-002: Four audit settings and the four stream/stall counters

## Description

As a platform operator, I want the audit-completeness switches validated at startup and their counters in the storage status, so that a wrong value is refused early and activity is visible.

## Acceptance Criteria

- [x] Given a default environment, when settings load, then `AUDIT_STREAM_WRITE_AHEAD` is false, `AUDIT_STREAM_STALE_SECONDS` 3600, `AUDIT_WRITE_DEADLINE_SECONDS` 0 and `MCP_AUDIT_DISCOVERY` false
- [x] Given `AUDIT_STREAM_STALE_SECONDS` below 300, or `AUDIT_WRITE_DEADLINE_SECONDS` neither 0 nor in [1, 60] (NaN and infinity included), when settings load, then startup is refused with an error naming the variable, the rule and an example
- [x] Given `AUDIT_STREAM_WRITE_AHEAD=true` with `STREAMING_ENABLED=false`, when settings load, then a WARNING is logged and startup continues
- [x] Given `GET /storage/status`, when called, then `counters` carries `stream_rows_opened`, `stream_rows_closed`, `stream_rows_swept` and `audit_writes_stalled`, all 0 on a fresh process, with no database call

## Technical Notes

- **Orchestrator decision (stories):** the counters live here (functions in `app/db/storage_counters.py`, `CounterSnapshot`, `StorageCountersResponse`), so stories 004, 005 and 009 only call them and stay independent. PRD Phase 6 listed them under STORY-012.
- Extend `tests/test_storage_status.py` and `tests/test_storage_view.py` for the new keys. Document the settings in `.env.example` (a guard may require it); prose docs are STORY-015.

## Dependencies

- **Blocked by**: None
- **Blocks**: STORY-004, STORY-005, STORY-009, STORY-010

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Settings), 9.3, 10 (`GET /storage/status`)
