---
id: STORY-008
prd: PRD-025
slug: reasoning-evidence
title: "Reasoning hash and length on the row"
type: feature
priority: medium
complexity: small
phase: "3 - The pipeline"
status: done
labels: [backend, pipeline, audit]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-008-reasoning-evidence.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-008-reasoning-evidence.report.md
commit: bcb8fb7
depends_on: [STORY-006]
blocks: [STORY-012, STORY-013]
skills: []
created: 2026-12-26
updated: 2026-12-27
---

# STORY-008: Reasoning hash and length on the row

## Description

As an auditor, I want a hash and a length of the reasoning that was delivered, so that a claimed transcript can be checked without storing the reasoning.

## Acceptance Criteria

- [x] Given a real-time stream with reasoning delivered, when the row is written, then `reasoning_hash` is the SHA-256 hex of the concatenated text the sink received and `reasoning_chars` its length
- [x] Given a buffered `reasoning:view` response, when the row is written, then both describe the redacted reasoning that is returned
- [x] Given no reasoning delivered (absent, or no `reasoning:view`), when the row is written, then both are NULL
- [x] Given a fault after some reasoning was delivered, when the failure row is written, then it carries the evidence of what was delivered so far, for the releasing attempt only
- [x] Given any reasoning, when rows, journal lines and logs are inspected, then the text appears in none of them

## Technical Notes

- Hash with `duplicate_checker.hash_prompt`. No switch (D9).
- STORY-007 edits the same file in parallel: keep the change local to the reasoning release points and the row arguments.

## Dependencies

- **Blocked by**: STORY-006
- **Blocks**: STORY-012, STORY-013

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Pipeline), F5, D9, T9
