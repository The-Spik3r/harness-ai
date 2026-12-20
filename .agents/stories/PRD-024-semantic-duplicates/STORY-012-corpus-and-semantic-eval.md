---
id: STORY-012
prd: PRD-024
slug: corpus-and-semantic-eval
title: "Full evaluation corpus (≥ 200 pairs) and the opt-in semantic_eval precision gate"
type: technical
priority: high
complexity: medium
phase: "4 - Evaluate, report, document"
status: done
labels: [tests, evaluation]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-012-corpus-and-semantic-eval.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-012-corpus-and-semantic-eval.report.md
commit: 74e5c79
depends_on: [STORY-001, STORY-006, STORY-007]
blocks: [STORY-015]
skills: []
created: 2026-12-19
updated: 2026-12-20
---

# STORY-012: Full evaluation corpus (≥ 200 pairs) and the opt-in semantic_eval precision gate

## Description

As a security admin, I want a labelled corpus and a test that runs the real model against it, so that enforcement is justified by a measured precision and the shipped threshold is never below the value that meets it.

## Acceptance Criteria

- [ ] Given `tests/fixtures/semantic_duplicates_corpus.yaml`, when counted, then it has ≥ 200 pairs, ≥ 60% hard negatives covering every F6 class (identifier, number, quote, negation, entity-swap, language-swap, scope-swap, long-prefix-same-opening), and the rest paraphrases (casing, punctuation, word order, synonyms, filler); non-English pairs are hard negatives (OD3)
- [ ] Given `tests/test_semantic_eval.py` marked `semantic_eval` and deselected by default like `e2e`, when run with `-m semantic_eval` and the real model, then it applies eligibility, veto and threshold exactly as the pipeline does (`semantic_duplicates` + `embedder`), fails if any `answer` pair in the hard-negative subset is held (precision 1.00) or overall precision < 0.99, and prints recall
- [ ] Given the corpus result, when entity-swap pairs (`Alice`/`Bob`) are held at the shipped threshold, then OD4's proposed default is applied (capitalised non-sentence-initial tokens join the identifier class in `distinguishing_tokens`) with tests, otherwise the report records that OD4 was not needed
- [ ] Given the measured distribution, when the shipped default `DUPLICATE_SEMANTIC_THRESHOLD` differs from STORY-001's provisional value, then `app/config.py`, the PRD 9.4 table and the corpus test agree, and the report gives precision/recall at the shipped value
- [ ] Given a structural test that runs without the model (in the default suite), when run, then it validates the YAML schema, the class quotas and the 60% ratio

## Technical Notes

- Orchestrator decision (STORY-006): the veto grammar is case-sensitive for camelCase only (`fooBar` is an identifier, `foobar` is a plain word, so the two differ); other casing changes are equal. Proper names are not extracted (OD4). Include pairs exercising both in the corpus. `veto_fingerprint` is pinned by a literal test: a grammar change from corpus findings must update that literal deliberately.
- Extend the seed corpus from STORY-001; keep `note` explaining each hard negative.
- Marker registration: follow how `e2e` is registered and deselected (grep `conftest.py` / `pytest.ini` / `pyproject.toml`). CI must not run `semantic_eval` by default.
- Run `-m semantic_eval` locally once for the report (it needs the model; `scripts/fetch_semantic_model.py`, STORY-007).

- Orchestrator note (STORY-001 spike): the seed has only 5 long-prefix and 5 entity-swap pairs and 3 `code` pairs; weight the additions toward those classes and the `code` profile (measure 0.97 for `code`). An AWS/Azure-style product swap scored above 0.92 on the seed: watch the entity class for OD4.
- Orchestrator decision (STORY-008): `below` rows also carry `semantic_match_id`/`semantic_similarity` (the best survivor, else best vetoed), as do `vetoed` and `shadow`/`blocked`. PRD 6.5's table lists only blocked/shadow/vetoed: the docs must name `below` too. `error` and `skipped_*` rows carry neither.

## Dependencies

- **Blocked by**: STORY-001, STORY-006, STORY-007
- **Blocks**: STORY-015

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Evaluation), 11 (Quality indicators), F6, D7, OD3, OD4, OD8
