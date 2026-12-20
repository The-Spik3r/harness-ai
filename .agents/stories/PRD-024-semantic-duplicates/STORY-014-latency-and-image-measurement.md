---
id: STORY-014
prd: PRD-024
slug: latency-and-image-measurement
title: "scripts/measure_semantic_latency.py and the measured latency and image-size figures"
type: technical
priority: medium
complexity: small
phase: "4 - Evaluate, report, document"
status: done
labels: [scripts, performance, docker]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-014-latency-and-image-measurement.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-014-latency-and-image-measurement.report.md
commit: 97f24ae
depends_on: [STORY-001, STORY-007, STORY-008]
blocks: [STORY-015]
skills: []
created: 2026-12-19
updated: 2026-12-20
---

# STORY-014: scripts/measure_semantic_latency.py and the measured latency and image-size figures

## Description

As a platform operator, I want the cost of step 4b and of the image change measured, so that I know what turning the feature on costs before I do it.

## Acceptance Criteria

- [ ] Given `scripts/measure_semantic_latency.py`, in the shape of `scripts/measure_usage_latency.py`, when run against the local libSQL dev server, then it measures step 4b (embed + lookup) over 50 runs for a typical (≤ 64-wordpiece) anchor at a few candidate counts (e.g. 0, 10, 200) and prints p50/p95/max
- [ ] Given the run, when done, then the report records the figures, the machine, and whether p95 ≤ 30 ms is met; if it is not, the report says so and states whether OD5 (int8) is recommended (no switch in this story)
- [ ] Given a `docker build` of the image before and after this PRD (or STORY-001's figure if a build is not feasible, stated as such), when measured, then the image-size delta is recorded for STORY-015's docs
- [ ] Given the script, when imported by a smoke test, then it parses its arguments without touching the database (the way the usage script is tested, if it is)

## Technical Notes

- Never run it concurrently with pytest (shared libSQL server).
- Figures go in the report for STORY-015 to publish in `docs/features.md` and `docs/deployment.md`.

## Dependencies

- **Blocked by**: STORY-001, STORY-007, STORY-008
- **Blocks**: STORY-015

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Evaluation and operations), 11 (Quality indicators), Risk 3, OD5
