---
id: STORY-014
prd: PRD-025
slug: write-ahead-latency
title: "Measure the first-token cost of write-ahead"
type: technical
priority: medium
complexity: small
phase: "6 - Visible, proven, documented"
status: done
labels: [performance, tooling]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-014-write-ahead-latency.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-014-write-ahead-latency.report.md
commit: 528d926
depends_on: [STORY-006]
blocks: [STORY-015]
skills: []
created: 2026-12-26
updated: 2026-12-27
---

# STORY-014: Measure the first-token cost of write-ahead

## Description

As an integrating developer, I want the first-token cost of write-ahead published, so that I can decide whether to turn it on.

## Acceptance Criteria

- [x] Given `scripts/measure_write_ahead_latency.py`, when run, then it reports p50/p95 time to first content chunk with the switch on and off over 50 runs each, interleaved, and p50/p95 of one `insert_audit_log` on the same host
- [x] Given the figures, when compared with the target (added p95 <= insert p95 + 2 ms), then the report says met or missed, with the raw numbers and the host
- [x] Given the script's pure helpers (percentiles, verdict), when tested, then they pass without a database

## Technical Notes

- Method of `scripts/measure_stream_gate_latency.py`; in-network run as `scripts/test-db-in-network.sh` does. Keep the run near a minute. Run it with no other load on the machine: the orchestrator schedules it alone.

## Dependencies

- **Blocked by**: STORY-006
- **Blocks**: STORY-015

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 11 (Quality indicators), 14 (Risk 2), OD1
