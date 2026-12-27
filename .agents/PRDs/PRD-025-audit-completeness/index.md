# PRD-025-audit-completeness: Audit Completeness — A Row for Every Release, Written Before the Text Leaves, and No Silent Holes — Story Board

**PRD**: [PRD.md](./PRD.md)
**Epic Branch**: `epic/PRD-025-audit-completeness` (base: `main`)
**Status**: done

## Progress

15/15 stories done — 100%

## Stories

All stories commit on the epic branch `epic/PRD-025-audit-completeness`. No per-story branches.

| ID | Title | Type | Status | Complexity | Plan | Commit |
|----|-------|------|--------|------------|------|--------|
| STORY-001 | Spike: upsert WHERE, racing keyed inserts, generator close, kill mid-stream | spike | ✅ done | small | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-001-spike-driver-and-runtime-facts.plan.md) | `7906837` |
| STORY-002 | Four audit settings and the four stream/stall counters | feature | ✅ done | small | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-002-settings-and-storage-counters.plan.md) | `93459ac` |
| STORY-003 | Five audit columns, the stream-state index, and the failed-attempts rule | feature | ✅ done | medium | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-003-audit-columns-and-summary.plan.md) | `a39c579` |
| STORY-004 | One row per write_id: the closing upsert, journal supersede and drain precedence | feature | ✅ done | large | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-004-keyed-close-and-journal-precedence.plan.md) | `7579558` |
| STORY-005 | The stale-stream sweep, at boot and on the drainer thread | feature | ✅ done | small | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-005-stale-stream-sweep.plan.md) | `ff8cb6a` |
| STORY-006 | Write-ahead row before the first real-time release, and every arm closes it | feature | ✅ done | large | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-006-pipeline-write-ahead.plan.md) | `5affe8d` |
| STORY-007 | Every exit after the upstream call writes a row | feature | ✅ done | medium | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-007-last-resort-failure-row.plan.md) | `b0d6da0` |
| STORY-008 | Reasoning hash and length on the row | feature | ✅ done | small | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-008-reasoning-evidence.plan.md) | `bcb8fb7` |
| STORY-009 | A stalled audit write is journaled after a deadline | feature | ✅ done | medium | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-009-audit-write-deadline.plan.md) | `c67e539` |
| STORY-010 | Discovery rows for tools/list and prompts/get | feature | ✅ done | medium | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-010-mcp-discovery-rows.plan.md) | `2413115` |
| STORY-011 | GET /audit/discovery | feature | ✅ done | small | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-011-audit-discovery-endpoint.plan.md) | `c62e9cf` |
| STORY-012 | Stream state in GET /audit and the Register | feature | ✅ done | medium | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-012-audit-visibility.plan.md) | `bc7153c` |
| STORY-013 | Off-is-today replay, kill-mid-stream e2e and the T4 window | technical | ✅ done | medium | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-013-completeness-proof-suite.plan.md) | `a348d86` |
| STORY-014 | Measure the first-token cost of write-ahead | technical | ✅ done | small | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-014-write-ahead-latency.plan.md) | `528d926` |
| STORY-015 | Docs, deployment notes and roadmap | technical | ✅ done | small | [plan](../../plans/PRD-025-audit-completeness/completed/STORY-015-docs-and-roadmap.plan.md) | `0bf2d1b` |

## Status Icons
- ⬜ todo
- 🟡 in-progress
- ✅ done
- 🔴 blocked

## Dependencies

- STORY-004 blocked by STORY-001, STORY-002, STORY-003
- STORY-005 blocked by STORY-002, STORY-003
- STORY-006 blocked by STORY-004, STORY-005
- STORY-007 blocked by STORY-006
- STORY-008 blocked by STORY-006
- STORY-009 blocked by STORY-002, STORY-004
- STORY-010 blocked by STORY-002, STORY-003
- STORY-011 blocked by STORY-010
- STORY-012 blocked by STORY-006, STORY-008, STORY-011
- STORY-013 blocked by STORY-006, STORY-007, STORY-008, STORY-009, STORY-010
- STORY-014 blocked by STORY-006
- STORY-015 blocked by STORY-012, STORY-013, STORY-014
