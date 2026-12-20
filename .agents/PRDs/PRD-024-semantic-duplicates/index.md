# PRD-024-semantic-duplicates: Semantic Duplicate Detection — Near-Identical Rephrasings Held Within Today's Scope, Shadowed Before Enforced — Story Board

**PRD**: [PRD.md](./PRD.md)
**Epic Branch**: `epic/PRD-024-semantic-duplicates` (base: `main`)
**Status**: done

## Progress

15/15 stories done — 100%

## Stories

All stories commit on the epic branch `epic/PRD-024-semantic-duplicates`. No per-story branches.

| ID | Title | Type | Status | Complexity | Plan | Commit |
|----|-------|------|--------|------------|------|--------|
| STORY-001 | Spike — pin onnxruntime/tokenizers, pin the ONNX MiniLM model, measure, and set the provisional threshold | spike | ✅ done | large | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-001-spike-onnx-model-and-threshold.plan.md) | `fcccdb4` |
| STORY-002 | dedup_parts and dedup_context_hash without moving a key byte | technical | ✅ done | small | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-002-dedup-parts-and-context-hash.plan.md) | `75e2e96` |
| STORY-003 | Semantic duplicate settings and their validators | technical | ✅ done | small | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-003-semantic-settings.plan.md) | `fbc36ab` |
| STORY-004 | dedup_embeddings table, semantic audit columns, shared prior-query predicates and find_semantic_candidates | technical | ✅ done | large | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-004-embeddings-table-and-candidate-lookup.plan.md) | `12dc88a` |
| STORY-005 | insert_dedup_embedding with per-user pruning, boot sweep and full purge when off | technical | ✅ done | medium | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-005-embedding-insert-prune-purge.plan.md) | `a639c67` |
| STORY-006 | semantic_duplicates: eligibility, lexical veto and best match (pure) | feature | ✅ done | medium | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-006-veto-and-best-match.plan.md) | `a7dac25` |
| STORY-007 | In-process embedder, model provisioning (Dockerfile, fetch script, CI) and the boot self-test | feature | ✅ done | large | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-007-embedder-and-model-provisioning.plan.md) | `9f1516a` |
| STORY-008 | Pipeline step 4b in shadow mode, semantic fields on every later row, embedding stored after block and success rows | feature | ✅ done | large | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-008-pipeline-step-4b-shadow.plan.md) | `57bedd1` |
| STORY-009 | Enforce arm: semantic hold row, QueryBlockedSemanticDuplicateResponse, /query and /v1 doors | feature | ✅ done | medium | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-009-enforce-arm-and-doors.plan.md) | `9d7bc6f` |
| STORY-010 | Chat UI: semantic hold bubble and copy, restored on reload | feature | ✅ done | small | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-010-chat-ui-semantic-hold-bubble.plan.md) | `353670c` |
| STORY-011 | Scope suite for the semantic tier and the off-is-today regression | technical | ✅ done | medium | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-011-scope-and-off-regression-suites.plan.md) | `74cbbd4` |
| STORY-012 | Full evaluation corpus (≥ 200 pairs) and the opt-in semantic_eval precision gate | technical | ✅ done | medium | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-012-corpus-and-semantic-eval.plan.md) | `74e5c79` |
| STORY-013 | scripts/semantic_shadow_report.py: would-be holds with both previews, for labelling | feature | ✅ done | small | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-013-shadow-report-script.plan.md) | `ad75ac5` |
| STORY-014 | scripts/measure_semantic_latency.py and the measured latency and image-size figures | technical | ✅ done | small | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-014-latency-and-image-measurement.plan.md) | `97f24ae` |
| STORY-015 | Docs: Semantic matching subsection, deployment notes, .env.example, roadmap and README | technical | ✅ done | small | [plan](../../plans/PRD-024-semantic-duplicates/completed/STORY-015-docs-and-roadmap.plan.md) | `03aad7d` |

## Status Icons
- ⬜ todo
- 🟡 in-progress
- ✅ done
- 🔴 blocked

## Dependencies

- STORY-005 blocked by STORY-004
- STORY-007 blocked by STORY-001, STORY-003
- STORY-008 blocked by STORY-002, STORY-003, STORY-004, STORY-005, STORY-006, STORY-007
- STORY-009 blocked by STORY-008
- STORY-010 blocked by STORY-009
- STORY-011 blocked by STORY-008, STORY-009
- STORY-012 blocked by STORY-001, STORY-006, STORY-007
- STORY-013 blocked by STORY-004, STORY-008
- STORY-014 blocked by STORY-001, STORY-007, STORY-008
- STORY-015 blocked by STORY-010, STORY-011, STORY-012, STORY-013, STORY-014
