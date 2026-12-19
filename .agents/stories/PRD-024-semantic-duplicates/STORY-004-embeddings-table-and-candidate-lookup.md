---
id: STORY-004
prd: PRD-024
slug: embeddings-table-and-candidate-lookup
title: "dedup_embeddings table, semantic audit columns, shared prior-query predicates and find_semantic_candidates"
type: technical
priority: high
complexity: large
phase: "2 - Storage and matching"
status: done
labels: [backend, db, schema]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-004-embeddings-table-and-candidate-lookup.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-004-embeddings-table-and-candidate-lookup.report.md
commit: 12dc88a
depends_on: []
blocks: [STORY-005, STORY-008, STORY-013]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-004: dedup_embeddings table, semantic audit columns, shared prior-query predicates and find_semantic_candidates

## Description

As a security admin, I want the semantic tier's candidates drawn from exactly the rows the exact tier counts as prior queries, so that the two tiers can never disagree about what a prior query is.

## Acceptance Criteria

- [ ] Given a fresh database and a pre-PRD database, when `init_db()` runs, then `dedup_embeddings(audit_id INTEGER PRIMARY KEY, user_id TEXT NOT NULL, context_hash TEXT NOT NULL, timestamp TEXT NOT NULL, model_version TEXT NOT NULL, veto_hash TEXT NOT NULL, embedding BLOB NOT NULL)` exists with `idx_dedup_embeddings_scope(user_id, context_hash, timestamp)` and `idx_dedup_embeddings_ts(timestamp)`, and `audit_logs` has `semantic_outcome TEXT`, `semantic_match_id INTEGER`, `semantic_similarity REAL` (nullable, no default, not indexed) through `AUDIT_LOGS_ADDED_COLUMNS`
- [ ] Given the five prior-query predicates of `find_duplicate_timestamp`, when moved into one module-level constant, then both `find_duplicate_timestamp` and `find_semantic_candidates` interpolate it, a test asserts both SQL strings contain it verbatim, and the existing exact-tier tests (including the PRD-018 journal overlay parity test) pass unmodified
- [ ] Given embedding rows whose audit rows are failed, duplicate-blocked, denied, pattern-flagged, limit-refused, another user's, another context, another `model_version`, or older than `since`, when `find_semantic_candidates(user_id, context_hash, model_version, since, limit)` runs, then none is returned; qualifying rows come back newest first, at most `limit`, as `Candidate(audit_id, timestamp, embedding, veto_hash)`
- [ ] Given a qualifying row later flipped by `mark_audit_log_failed`, when looked up, then it is no longer a candidate (the JOIN, not a copy, decides)
- [ ] Given `log_query` / `AuditLog` / the audit write path, when the three semantic fields are passed, then they are persisted; when omitted, the row's columns are `NULL` (every existing call site unchanged)

## Technical Notes

- Files: `app/db/models.py` (DDL, indexes, added columns, `AuditLog` fields), `app/db/database.py` (constant, lookup), `app/services/audit_logger.py` (`log_query` kwargs). PRD line refs are stale (main moved after PRD-018..023): find the code with grep.
- **Orchestrator decision (stories):** PRD-018's audit journal can hold a row that is not yet committed. If the journaled entry format must carry every audit column, add the three fields there too so a drained row keeps them; check how PRD-018 added columns to the journal and follow it. The journal overlay (`audit_journal.pending_duplicate` / `_is_prior_query`) stays exact-tier only; the semantic lookup has no overlay (an embedding is only ever inserted for a committed row, STORY-005).
- **Orchestrator decision (stories): `veto_hash`.** The veto (6.4) compares the anchor's distinguishing tokens with the candidate's, but the PRD's table stores no text. `veto_hash` is the SHA-256 of the candidate anchor's sorted distinguishing-token set (computed by `semantic_duplicates.veto_fingerprint`, STORY-006); set equality is all the veto needs, and no text is stored. PRD 4/6.3 amended.
- Lookup SQL is PRD 6.3 plus `e.veto_hash` in the SELECT; `a.user_id = e.user_id` is in the WHERE. Wrap driver errors the way `find_duplicate_timestamp` does (it raises `StorageError` through the resilience layer).
- No insert/prune/purge here (STORY-005). New tests: `tests/test_semantic_storage.py`.

## Dependencies

- **Blocked by**: None
- **Blocks**: STORY-005, STORY-008, STORY-013

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Storage), 6.3, 6.5, 9.1, Risk 6, D4
