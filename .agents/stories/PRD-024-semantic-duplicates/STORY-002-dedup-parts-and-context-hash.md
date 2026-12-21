---
id: STORY-002
prd: PRD-024
slug: dedup-parts-and-context-hash
title: "dedup_parts and dedup_context_hash without moving a key byte"
type: technical
priority: high
complexity: small
phase: "1 - Spike and pin"
status: done
labels: [backend, dedup]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-002-dedup-parts-and-context-hash.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-002-dedup-parts-and-context-hash.report.md
commit: 75e2e96
depends_on: []
blocks: [STORY-008]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-002: dedup_parts and dedup_context_hash without moving a key byte

## Description

As a security admin, I want the duplicate key split into its anchor and its context, so that the semantic tier can fuzz only the anchor inside an exact context, and no existing key changes.

## Acceptance Criteria

- [ ] Given every case pinned in `tests/test_dedup_key.py` and `tests/test_query_pipeline_dedup_key.py`, when run **unmodified** after the refactor, then they pass (`dedup_key` composes `dedup_parts` and is byte-identical)
- [ ] Given a tool-free conversation, when `dedup_parts` runs, then `anchor_text` is the last turn's content and `prefix_hash` is `""` for a single turn, as today; given a tool-shaped one, `anchor_text` is the last `user` turn (PRD-017 D4) and `prefix_hash` the marked-slot prefix hash
- [ ] Given `dedup_context_hash(user_id, parts)` = SHA-256 JSON of `["s1", user_id, prefix_hash]`, when two conversations differ only in the anchor, then their context hashes are equal; when they differ in user or in any prefix turn, then they differ
- [ ] Given `dedup_parts`, when given the inputs `dedup_key` rejects (empty, bad role, wrong final role, tool-shaped with no user turn), then it raises the same `ValueError`s

## Technical Notes

- `app/services/duplicate_checker.py`: frozen dataclass `DedupParts(anchor_text, prefix_hash)`, `SEMANTIC_CONTEXT_VERSION = "s1"`, `dedup_parts`, `dedup_context_hash` (PRD 6.2 sketch). Reuse `_sha256_json`.
- New tests in `tests/test_dedup_parts.py`. Do not edit the two pinned test files.
- `test_duplicate_checker_has_no_redaction_dependency` must keep passing.

## Dependencies

- **Blocked by**: None
- **Blocks**: STORY-008

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Key decomposition), 6.2, F1, D3
