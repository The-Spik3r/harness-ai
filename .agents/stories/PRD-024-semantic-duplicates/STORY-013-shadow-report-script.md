---
id: STORY-013
prd: PRD-024
slug: shadow-report-script
title: "scripts/semantic_shadow_report.py: would-be holds with both previews, for labelling"
type: feature
priority: medium
complexity: small
phase: "4 - Evaluate, report, document"
status: done
labels: [scripts, admin]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-013-shadow-report-script.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-013-shadow-report-script.report.md
commit: ad75ac5
depends_on: [STORY-004, STORY-008]
blocks: [STORY-015]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-013: scripts/semantic_shadow_report.py: would-be holds with both previews, for labelling

## Description

As a security admin, I want a report of the requests shadow mode would have held, with both prompts side by side, so that I can label them and judge precision before enforcing.

## Acceptance Criteria

- [ ] Given audit rows with `semantic_outcome IN ('shadow','vetoed')` in `--since`/`--until`, when the script runs, then it prints one line per row with both `prompt_preview`s (the row's and its `semantic_match_id`'s), the similarity, the outcome, and whether it would hold at `--threshold` (default: the configured threshold for the row's profile)
- [ ] Given `--csv`, when run, then the same columns go to CSV (stdout or `--out`)
- [ ] Given `--threshold 0.94`, when re-run on the same rows, then the stored similarity is re-tested against it and a vetoed row never shows as "would hold"
- [ ] Given the script, when run, then it reads the database directly (the app's DB layer and settings), never calls the API, and exits non-zero with a clear message when the database is unreachable

## Technical Notes

- Follow the shape and CLI style of an existing script in `scripts/` that reads the DB (e.g. `scripts/measure_usage_latency.py` or another reporting script).
- If the row's profile is not stored on `audit_logs`, find what is (ingress/profile column) and derive the per-profile threshold from it; document the choice.
- Tests: `tests/test_semantic_shadow_report.py` against `temp_db` rows.
- Orchestrator decision (STORY-008): `below` rows carry `semantic_match_id`/`semantic_similarity` (best survivor, else best vetoed); `error`/`skipped_*`/`no_candidates` carry neither. A fallback chain's failed attempts and its success row share the same `semantic_*` values (one decision per request), so count requests, not rows, or filter to the final row.

## Dependencies

- **Blocked by**: STORY-004, STORY-008
- **Blocks**: STORY-015

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Evaluation and operations), F7, user story 4
