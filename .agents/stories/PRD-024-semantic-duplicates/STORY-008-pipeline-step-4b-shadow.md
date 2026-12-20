---
id: STORY-008
prd: PRD-024
slug: pipeline-step-4b-shadow
title: "Pipeline step 4b in shadow mode, semantic fields on every later row, embedding stored after block and success rows"
type: feature
priority: high
complexity: large
phase: "3 - Pipeline, shadow first"
status: done
labels: [backend, pipeline]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-008-pipeline-step-4b-shadow.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-008-pipeline-step-4b-shadow.report.md
commit: 57bedd1
depends_on: [STORY-002, STORY-003, STORY-004, STORY-005, STORY-006, STORY-007]
blocks: [STORY-009, STORY-011, STORY-013, STORY-014]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-008: Pipeline step 4b in shadow mode, semantic fields on every later row, embedding stored after block and success rows

## Description

As a security admin, I want a shadow mode that records what would have been held and answers every request, so that I can measure precision on our own traffic before enforcing.

## Acceptance Criteria

- [ ] Given mode `off`, when any request runs, then step 4b does nothing: no embed, no lookup, no insert, every `semantic_*` column `NULL`, and responses unchanged
- [ ] Given mode `shadow`, an eligible anchor and an exact miss at step 4, when a qualifying earlier row of the same user and context matches, then the request is answered and every row it writes after step 4b (pattern block/flag, failures, success) carries `semantic_outcome='shadow'`, `semantic_match_id`, `semantic_similarity`; with no match, the outcome is `vetoed` (with the best-but-vetoed id/similarity), `below`, `no_candidates` or `skipped_*`
- [ ] Given an exact hit at step 4, or any row written before step 4b (denials, usage/context refusals), when written, then its `semantic_*` columns are `NULL` and step 4b did not run
- [ ] Given mode ≠ `off`, when the success row (every success path: `/query`, `/v1` buffered and streamed, the chat UI, and the final attempt of a fallback chain) or a pattern-**block** row is committed with an `audit_id`, then `insert_dedup_embedding` stores the anchor's vector, context hash, `veto_hash` and `MODEL_VERSION`; never for failures, denials, flags, limit refusals or holds; never when the row was only journaled (`AuditRef.audit_id is None`)
- [ ] Given a lookup `StorageError`, when step 4b runs, then it surfaces as `DuplicateCheckError` (the exact tier's fail-closed path on every ingress); given an inference exception, then `semantic_outcome='error'`, an `ERROR` log, and the request continues; given an insert fault, then an `ERROR` log and the response is still delivered

## Technical Notes

- Orchestrator decision (STORY-006): use `semantic_duplicates.encode_embedding` for the stored BLOB and `veto_fingerprint(anchor)` for `veto_hash`; `eligibility()` returns `None` when eligible (and the pipeline never calls it when the mode is `off`); `best_match` returns `SemanticMatch` / `SemanticMiss(reason, audit_id, similarity)` with reasons from `SEMANTIC_REASONS`; `below` carries the best survivor (or best vetoed if none survived) so `semantic_similarity` holds a number; undecodable/wrong-dimension candidates are skipped (all skipped → `no_candidates`).
- `app/services/query_pipeline.py`: import `embed`/`token_count`/`MODEL_VERSION` **by name inside a function that only runs when mode ≠ off** (or a module attribute the tests replace) so the off-mode no-import invariant (STORY-007) holds, and tests can swap `query_pipeline.embed` for a deterministic fake (PRD 6.7, the `_redact` rule). The planner must reconcile "import by name" with "never imported when off" and state the mechanism.
- Step order: authorization → usage → context → exact (step 4) → **4b** → patterns (5) → redaction (6). Profile comes from the pipeline's resolved profile (`/v1` = `code`, else `PATTERN_PROFILE_DEFAULT`).
- The semantic state is computed once at 4b and threaded to every later `log_query` call; find them all (refusal helper, streaming arms from PRD-021, fallback attempts from PRD-022, step 8, the journal path from PRD-018).
- Use `dedup_parts` once at step 1 alongside `dedup_key` (STORY-002), and `dedup_context_hash` for the scope.
- `enforce` is wired in STORY-009; here `enforce` may behave as `shadow` or be guarded, but must not hold.
- Tests: `tests/test_semantic_pipeline.py` with a fake embedder and `temp_db`.

## Dependencies

- **Blocked by**: STORY-002, STORY-003, STORY-004, STORY-005, STORY-006, STORY-007
- **Blocks**: STORY-009, STORY-011, STORY-013, STORY-014

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Pipeline), 6.1, 6.5, 9.2 (T7–T9, invariants), F5, D10, D13
