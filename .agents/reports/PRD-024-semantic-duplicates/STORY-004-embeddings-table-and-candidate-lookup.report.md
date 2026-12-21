---
story: STORY-004
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-004-embeddings-table-and-candidate-lookup.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: 12dc88a
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report - STORY-004: dedup_embeddings table, semantic audit columns, shared predicates, find_semantic_candidates

**Commit**: `12dc88a`

## Summary

Storage only. `dedup_embeddings` (+ two indexes) added to `init_db()`; three nullable `audit_logs.semantic_*` columns added (mapping, CREATE, `AuditLog`, insert SQL, `log_query` kwargs); `_PRIOR_QUERY_PREDICATES` constant; READ `find_semantic_candidates` returning frozen `Candidate`. Readers, `/audit`, journal code and `_is_prior_query` are untouched; `find_duplicate_timestamp` is byte-identical.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | table/index DDL, columns, `AuditLog` fields, `Candidate` | `app/db/models.py` | done |
| 2 | init_db statements + docstring | `app/db/database.py` | done |
| 3 | insert SQL/tuple, `log_query` kwargs | `app/db/database.py`, `app/services/audit_logger.py` | done |
| 4 | `_PRIOR_QUERY_PREDICATES`, `find_semantic_candidates` | `app/db/database.py` | done |
| 5 | new tests | `tests/test_semantic_storage.py` | done |
| 6 | census guards | retry, characterization, migrate CLI | done |
| 7 | positional re-anchors | `tests/test_db.py`, `tests/test_db_resilience_write_id.py` | done |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| `tests/test_semantic_storage.py` | 26 passed |
| overlay, retry, characterization, migrate CLI, audit_logger, audit_journal, write_id, audit_router (one run) | 354 passed, 1 skipped, 2 failed (both fixed below, re-run green) |
| `tests/test_db.py -k "audit_log or column or prd0 or migrat or declared or fields"` + semantic_storage | 135 passed, 2 failed (column counts 50 -> 53, fixed, re-run green) |
| the 4 fixed tests re-run | 4 passed |
| test_untouched_app | passed (in the first combined run) |
| Full suite | GitHub CI on push (user decision) |

## Deviations from Plan

- Orchestrator correction applied: `semantic_similarity: Optional[float]`; the overlay sweep gained an `elif base is float` rule.
- Extra mechanical guard updates found by the runs (each commented `PRD-024 STORY-004`): `_EXPECTED_KINDS` length 45 -> 46; the two full ADD COLUMN lists in `tests/test_db.py` and one in `tests/test_db_resilience_write_id.py`; two `len(columns) == 50` -> 53.
- `find_semantic_candidates` orders by `e.timestamp DESC, e.audit_id DESC` (deterministic tiebreak).
- Rollback note: a journal line written by this build carries the three keys, which an older build rejects as `undecodable`.

## Acceptance Criteria

- [x] AC1 table, indexes, columns, fresh and pre-PRD DB: schema tests in `tests/test_semantic_storage.py`
- [x] AC2 shared constant, exact tier unchanged: no-drift tests; overlay parity and `test_db.py` SQL snapshot pass unmodified
- [x] AC3 exclusions, order, limit, `Candidate`: lookup tests
- [x] AC4 `mark_audit_log_failed` removes the row: late-flip test
- [x] AC5 persisted / NULL; journal round trip: log_query + journal tests
