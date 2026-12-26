---
id: STORY-011
prd: PRD-025
slug: audit-discovery-endpoint
title: "GET /audit/discovery"
type: feature
priority: medium
complexity: small
phase: "5 - MCP discovery"
status: todo
labels: [backend, api]
epic_branch: epic/PRD-025-audit-completeness
plan: null
report: null
commit: null
depends_on: [STORY-010]
blocks: [STORY-012]
skills: []
created: 2026-12-26
updated: 2026-12-26
---

# STORY-011: GET /audit/discovery

## Description

As an auditor, I want to list discovery rows by user, method and time, so that I can find which sessions saw a catalogue.

## Acceptance Criteria

- [ ] Given `audit:read:all`, when `GET /audit/discovery` is called, then it returns `{total, entries}` as in PRD Section 10, newest first
- [ ] Given only `audit:read:own`, when it is called, with or without another user's `user_id`, then only the caller's rows come back, following `GET /audit`'s own scoping rule; with neither permission it is refused as `GET /audit` is
- [ ] Given `user_id`, `method` and `since`, when combined, then they are ANDed with the scoping, and an unknown `method` or malformed `since` is 422
- [ ] Given the balancer route matcher, when its test runs, then the new route reaches the backend

## Technical Notes

- `list_mcp_discovery` in `app/db/database.py`, schema in `app/models/schemas.py`, route in `app/routers/admin.py`. Mirror `GET /audit/actions` for limits and `since`.
- `Caddyfile` `@backend_routes` and `EXPECTED_MATCHER` in `tests/test_caddyfile_routes.py` if the existing matcher does not already cover `/audit/*`.

## Dependencies

- **Blocked by**: STORY-010
- **Blocks**: STORY-012

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 7 (F8), 9.1, 10
