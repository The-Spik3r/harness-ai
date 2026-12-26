---
id: STORY-010
prd: PRD-025
slug: mcp-discovery-rows
title: "Discovery rows for tools/list and prompts/get"
type: feature
priority: medium
complexity: medium
phase: "5 - MCP discovery"
status: todo
labels: [backend, mcp, storage]
epic_branch: epic/PRD-025-audit-completeness
plan: null
report: null
commit: null
depends_on: [STORY-002, STORY-003]
blocks: [STORY-011, STORY-013]
skills: []
created: 2026-12-26
updated: 2026-12-26
---

# STORY-010: Discovery rows for tools/list and prompts/get

## Description

As an auditor of MCP use, I want a row for each catalogue or prompt an agent was shown, so that a poisoned description can be traced to who saw it.

## Acceptance Criteria

- [ ] Given `init_db()` on a new or older database, when it runs, then `mcp_discovery` and `idx_mcp_discovery_user_ts` exist as in PRD 6.8
- [ ] Given `MCP_ENABLED` and `MCP_AUDIT_DISCOVERY`, when `tools/list` or `prompts/get` succeeds, then one row is committed before the response is returned, with counts, sorted skills and servers, `catalogue_digest` or `prompt_name`, and the config digest, and never a description, schema or instruction
- [ ] Given the same catalogue in another order, when digested, then `catalogue_digest` is equal; given one changed description, then it differs
- [ ] Given the row cannot be written, when either method is called, then the reply is JSON-RPC `-32603` and carries no catalogue or prompt, and nothing is journaled
- [ ] Given the switch off, when either method is called, then the response is byte-identical, no statement is issued and the table stays empty

## Technical Notes

- `app/routers/mcp.py` handlers, `app/services/mcp_gateway.py` (`Catalogue` needs the withheld count), `insert_mcp_discovery` in `app/db/database.py` keyed by `write_id`. Follow how the gateway runs its database writes off the event loop.
- `prompts/list`, `initialize` and `ping` write nothing. A refused `prompts/get` (-32602) released nothing and writes nothing.

## Dependencies

- **Blocked by**: STORY-002, STORY-003
- **Blocks**: STORY-011, STORY-013

## PRD Reference

Source: [`PRD-025/PRD.md`](../../PRDs/PRD-025-audit-completeness/PRD.md) — Sections 4 (MCP discovery), 6.8, F6, D11, T10
