---
id: STORY-012
prd: PRD-025
slug: audit-visibility
title: "Stream state in GET /audit and the Register"
type: feature
priority: medium
complexity: medium
phase: "6 - Visible, proven, documented"
status: done
labels: [backend, api, ui]
epic_branch: epic/PRD-025-audit-completeness
plan: .agents/plans/PRD-025-audit-completeness/completed/STORY-012-audit-visibility.plan.md
report: .agents/reports/PRD-025-audit-completeness/STORY-012-audit-visibility.report.md
commit: bc7153c
depends_on: [STORY-006, STORY-008, STORY-011]
blocks: [STORY-015]
skills: [frontend-design]
created: 2026-12-26
updated: 2026-12-27
---

# STORY-012: Stream state in GET /audit and the Register

## Description

As a security admin, I want open and incomplete streams visible and filterable, so that I can find releases that never finished.

## Acceptance Criteria

- [x] Given `GET /audit`, when called, then entries carry `stream_state`, `released_at`, `reasoning_hash`, `reasoning_chars`, null on rows without them
- [x] Given `?stream_state=open|closed|incomplete`, when passed, then it is an exact match ANDed with the scoping and other filters; any other value is 422
- [x] Given `audit:read:all`, when called, then entries carry `stream_owner`; given only `audit:read:own`, then the key is absent
- [x] Given `open` and `incomplete` rows, when the admin Register renders, then each shows a text mark (`OPEN` amber, `INCOMPLETE` red) beside the `LIVE` marker, legible at 360 px and not by colour alone; `closed` and legacy rows show none

## Technical Notes

- `app/routers/admin.py`, `app/models/schemas.py`, `list_audit_logs`; `chat_ui/chat_ui/admin_state.py` and the Register component, reusing the existing marker component.
- frontend-design (verbatim): *"Let each element do exactly one job"*; quality floor *"visible keyboard focus, reduced motion respected"* for any new control (the marks add none).
- The storage counters already shipped in STORY-002. Guards: `test_audit_endpoint_contract_has_no_preview_fields`, `tests/test_copy.py` census, `tests/test_admin_palette.py`.
- Orchestrator decision (STORY-003): `derive_verdict` (`chat_ui/chat_ui/admin_formatting.py`) shows an `open` row as `fault` because `success=0`. The Register must show `OPEN` for a live stream, not a fault; an `incomplete` row stays a fault, with its mark.

## Dependencies

- **Blocked by**: STORY-006, STORY-008, STORY-011
- **Blocks**: STORY-015

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (Visibility), 7 (F8), 9.1, 10, OD6, OD8
