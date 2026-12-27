---
id: STORY-015
prd: PRD-025
slug: docs-and-roadmap
title: "Docs, deployment notes and roadmap"
type: technical
priority: medium
complexity: small
phase: "6 - Visible, proven, documented"
status: todo
labels: [docs]
epic_branch: epic/PRD-025-audit-completeness
plan: null
report: null
commit: null
depends_on: [STORY-012, STORY-013, STORY-014]
blocks: []
skills: []
created: 2026-12-26
updated: 2026-12-26
---

# STORY-015: Docs, deployment notes and roadmap

## Description

As an auditor, I want the remaining holes in the trail written down with their reasons, so that I know exactly what it cannot show.

## Acceptance Criteria

- [ ] Given `docs/deployment.md`, when read, then *What is still not covered* carries the PRD 6.1 inventory with each hole's status and reason, the measured T4 window, and that a long live stream can read `incomplete` until it closes
- [ ] Given `docs/features.md`, `docs/api.md`, `docs/configuration.md` and `.env.example`, when read, then the four settings, the new fields, filter, endpoint, counters, the reachable `storage_unavailable` event and the measured first-token cost are documented as shipped
- [ ] Given `docs/roadmap.md`, when read, then the write-ahead row and discovery-row items are ticked, the reasoning store stays open, and the PRD-025 item points to what shipped
- [ ] Given the doc guard tests, when run, then they pass and every relative link added resolves

## Technical Notes

- Figures come from the STORY-013 and STORY-014 reports; do not restate targets as results.
- `CHANGELOG.md` and the version bump belong to the release PR, not to this story.
- Orchestrator decision (STORY-003): document rolling back 0.7 to 0.6. Every 0.7 journal line carries the five new keys (as null even with all switches off), and 0.6.0 leaves a journal file with unknown keys on disk undrained (`held_back_files` +1), so drain first (`journal.entries` = 0 in `/storage/status`). Leftover `open` rows count as failed attempts under 0.6.0. `success_rate` dips while a stream is open.

## Dependencies

- **Blocked by**: STORY-012, STORY-013, STORY-014
- **Blocks**: None

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Docs), 6.1, D12, D14
