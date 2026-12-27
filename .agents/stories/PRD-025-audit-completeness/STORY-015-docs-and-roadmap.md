---
id: STORY-015
prd: PRD-025
slug: docs-and-roadmap
title: "Docs, deployment notes and roadmap"
type: technical
priority: medium
complexity: small
phase: "6 - Visible, proven, documented"
status: done
labels: [docs]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-015-docs-and-roadmap.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-015-docs-and-roadmap.report.md
commit: 0bf2d1b
depends_on: [STORY-012, STORY-013, STORY-014]
blocks: []
skills: []
created: 2026-12-26
updated: 2026-12-27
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
- Orchestrator decision (figures, 2026-12-27). **First-token cost** (STORY-014 report): about 30 ms median in-network on a Docker Desktop host, one durable commit; added p95 35 to 43 ms against a budget of 65 to 68 ms: target met. One insert has a median of about 36 ms there, so it follows the disk. **T4 window** (STORY-013 report): 0.3 to 6.8 s, median 2.1 s, over five recoveries with 20 journaled rows; mostly what is left of the breaker's 10 s open period, and it grows with the backlog. **Kill mid-stream:** 40 of 40 leave one `open` row with the switch on, none with it off.
- Orchestrator decision (what to state plainly): three switches, not four, plus the age `AUDIT_STREAM_STALE_SECONDS`. The recommended `AUDIT_WRITE_DEADLINE_SECONDS` is 2. Two things have no switch: the reasoning hash and length, and the last-resort failure row (`internal error after the upstream call: <class>`).
- Orchestrator decision (known limits to list with their reasons): an `open`/`incomplete` row can say `reasoning_shown` with no hash; the catalogue digest covers names and descriptions, not `inputSchema`; after a deadline expiry whose journal append also fails, the request is refused but the abandoned insert can still land as a success, so a retry can be held as a duplicate; a refused write-ahead spends upstream tokens that are not charged; a fault in a step after the success row leaves that row `success=1`; `[DONE]` follows the write-ahead refusal only, no other post-commit error.
- `docs/decisions.md` exists since PR #39: add a short entry only if it follows that file's own scope and format.

## Dependencies

- **Blocked by**: STORY-012, STORY-013, STORY-014
- **Blocks**: None

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Docs), 6.1, D12, D14
