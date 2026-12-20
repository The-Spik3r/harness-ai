---
id: STORY-006
prd: PRD-024
slug: veto-and-best-match
title: "semantic_duplicates: eligibility, lexical veto and best match (pure)"
type: feature
priority: high
complexity: medium
phase: "2 - Storage and matching"
status: done
labels: [backend, matching]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-006-veto-and-best-match.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-006-veto-and-best-match.report.md
commit: a7dac25
depends_on: []
blocks: [STORY-008, STORY-012]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-006: semantic_duplicates: eligibility, lexical veto and best match (pure)

## Description

As an integrating developer, I want two prompts that differ in an identifier, a number, a quoted string, a URL or a negation never to match, whatever their similarity, so that semantic matching cannot hold a request that asks for something different.

## Acceptance Criteria

- [ ] Given `distinguishing_tokens(text)`, when applied to the PRD 6.4 classes, then `foo()`/`bar()`, `src/a.ts`/`src/b.ts`, `fooBar`, backticked spans, `Q3`/`Q4`, `#123`/`#124`, `v2`/`v3`, `1,000`→`1000`, `"alpha"`/`"beta"`, URLs and e-mails (casefolded) and the negation set (`not`, `no`, `never`, `don't`, `disable`, `remove`, `without`, `stop`, `un-`…, as a presence set) produce different sets, and casing, punctuation, filler and word-order changes produce equal ones
- [ ] Given `best_match(vec, candidates, threshold, anchor_text)`, where each candidate carries `veto_hash` and the anchor's is `veto_fingerprint(anchor_text)` (SHA-256 of the sorted `distinguishing_tokens` set, JSON-framed), over L2-normalised float32 little-endian vectors, when the best candidate at or above the threshold passes the veto, then it returns `SemanticMatch(audit_id, timestamp, similarity)`; equal best similarities go to the earliest timestamp
- [ ] Given candidates whose best similarity is vetoed, below the threshold, or no candidates, when matched, then it returns `SemanticMiss` with reason `vetoed` (carrying the best-but-vetoed id and similarity), `below` or `no_candidates`; similarity is rounded to 4 places
- [ ] Given `eligibility(mode, profile, profiles, anchor_text, min_words, token_count)`, when the profile is not listed, the anchor has fewer than the minimum words, or the token count exceeds 256, then it returns `skipped_profile`, `skipped_short` or `skipped_long`; otherwise eligible
- [ ] Given the module, when imported, then it imports nothing from the PII stack and no I/O or settings module (`test_duplicate_checker_has_no_redaction_dependency` extended to it)

## Technical Notes

- New `app/services/semantic_duplicates.py`, pure (PRD 6.7: the `action_policy.evaluate_all` split). Use the `array`/`struct` stdlib or numpy (onnxruntime brings numpy; but this module must import without onnxruntime installed or loaded — numpy alone is fine only if it is already a declared dependency; prefer stdlib if candidate counts ≤ 200 make it fast enough, measure in the test).
- **Orchestrator decision (stories): `veto_fingerprint`.** The embeddings table stores no text, so the veto compares fingerprints: `veto_fingerprint(text) -> str` is the SHA-256 of the sorted `distinguishing_tokens` set (stable framing, e.g. `_sha256_json`-style JSON of the sorted list). STORY-004 stores it as `dedup_embeddings.veto_hash`; the pipeline computes it for the anchor. PRD 4/6.3/6.4 amended.
- Tests: `tests/test_semantic_veto.py` with a deterministic fake vector builder (no model).

## Dependencies

- **Blocked by**: None
- **Blocks**: STORY-008, STORY-012

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Matching), 6.4, F3, F4, D7, D8
