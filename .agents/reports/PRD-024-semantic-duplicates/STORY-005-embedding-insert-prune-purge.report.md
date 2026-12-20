---
story: STORY-005
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-005-embedding-insert-prune-purge.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: a639c67
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report - STORY-005: insert_dedup_embedding with per-user pruning, boot sweep and full purge when off

## Summary

`app/db/database.py` gains `_DEDUP_EMBEDDING_RETENTION` (25 h), `insert_dedup_embedding()` (plain INSERT plus per-user prune in one NON_IDEMPOTENT unit; cutoff derived from the row's own timestamp) and, at the end of `init_db()`'s single session, a full purge when `DUPLICATE_SEMANTIC_MODE == "off"` or a global age sweep otherwise. Census registered. No pipeline call site (STORY-008).

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| tests/test_semantic_storage.py + test_db_resilience_retry.py + test_untouched_app.py | 217 passed |
| tests/test_db.py -k "init_db or bootstrap or guard" | 75 passed (after fixing 5 assertions, see Deviations) |
| test_action_audit.py + test_two_instance_smoke.py -k "init_db or both_instances or pre_prd or concurrent_queries" | 7 passed |
| Full suite | GitHub CI on push (user decision) |

## Files Changed

`app/db/database.py`, `tests/test_semantic_storage.py`, `tests/test_db_resilience_retry.py`, `tests/test_db.py`.

## Deviations from Plan

The plan said no `test_db.py` assertion targets init_db's statements. Five did: "no UPDATE/INSERT/DELETE during an upgrade" (pre-PRD015, PRD-020/021/022 convergence, and one more at ~3127/3416). They now exempt `DELETE FROM DEDUP_EMBEDDINGS` (comment cites PRD-024 STORY-005 D5); the no-backfill intent is intact.

## Acceptance Criteria

- [x] Insert stores and prunes same user's >25 h, others untouched: `test_insert_*`, `test_the_prune_*`
- [x] Boot sweep when mode != off: `test_init_db_sweeps_old_rows_when_the_mode_is_on`
- [x] Purge when off: `test_init_db_purges_everything_when_off` (+ bootstrap-disabled test)
- [x] Storage fault -> StorageError, rollback: `test_a_storage_fault_on_the_insert_raises_storage_error`, `test_a_failed_prune_rolls_the_insert_back`
- [x] Census: `test_db_resilience_retry.py` (46 -> 47)
