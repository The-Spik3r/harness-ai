---
id: STORY-005
prd: PRD-024
slug: embedding-insert-prune-purge
title: "insert_dedup_embedding with per-user pruning, boot sweep and full purge when off"
type: technical
priority: high
complexity: medium
phase: "2 - Storage and matching"
status: done
labels: [backend, db, retention]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-005-embedding-insert-prune-purge.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-005-embedding-insert-prune-purge.report.md
commit: a639c67
depends_on: [STORY-004]
blocks: [STORY-008]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-005: insert_dedup_embedding with per-user pruning, boot sweep and full purge when off

## Description

As a compliance admin, I want embeddings kept only as long as the 24 h window plus one hour of slack, and all of them deleted when the feature is off, so that a derivative of prompt text never becomes a long-lived record.

## Acceptance Criteria

- [ ] Given `insert_dedup_embedding(audit_id, user_id, context_hash, timestamp, model_version, veto_hash, embedding)`, when called, then the row is stored and the same user's rows older than 25 h are deleted in the same call (served by the scope index); other users' old rows are untouched
- [ ] Given rows older than 25 h for several users, when `init_db()` runs with mode ≠ `off`, then all of them are deleted and newer ones stay
- [ ] Given any rows, when `init_db()` runs with `DUPLICATE_SEMANTIC_MODE=off`, then `dedup_embeddings` is empty
- [ ] Given a storage fault during insert, when called through the helper the pipeline will use, then it raises a `StorageError` the caller can catch (the fail-open logging is the pipeline's, STORY-008)

## Technical Notes

- `app/db/database.py`. The `init_db()` sweep/purge reads `settings.DUPLICATE_SEMANTIC_MODE`; check how `init_db()` already reads settings and how tests set them (monkeypatching settings is the existing pattern).
- Slack constant: 24 h + 1 h, one named constant cited to PRD-024 D5.
- An insert for an `audit_id` that already exists: `INSERT OR REPLACE` is not needed (the id is unique per row); a duplicate is a bug, let it raise.
- Tests in `tests/test_semantic_storage.py` (extend it).

## Dependencies

- **Blocked by**: STORY-004
- **Blocks**: STORY-008

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Storage), F5, D5, Risk 5, user story 6
