---
story: STORY-007
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-007-embedder-and-model-provisioning.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: pending
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report - STORY-007: Embedder and model provisioning

## Summary

Added `app/services/semantic_model.py` (stdlib pins), `app/services/embedder.py` (lazy singleton, `warm_up`, `embed`, `token_count`, `SemanticModelError`), `scripts/fetch_semantic_model.py`, Dockerfile/.dockerignore/CI provisioning, and gated `warm_up` hooks in `app/main.py` and `chat_ui.py`. Nothing in the pipeline (STORY-008).

## Measured (real model, 2026-12-19)

- Shipped `tokenizer.json`: truncation `max_length=128, longest_first`, padding `length=128, [PAD]`. After `no_truncation()` and `no_padding()` both are `None`.
- Self-test pair "How do I reset my password?" / "What is the way to reset my password?": 0.9704 (bound >= 0.85). "how do I bake sourdough bread" / "what is the capital of Peru": -0.0696 (bound <= 0.35). Another paraphrase 0.9645; cross-topic 0.0665.
- `token_count("hello") == 3`; `"word " * 300` gives 302 (untruncated).

## Tests

- New: `test_semantic_model_pins.py`, `test_embedder.py` (real-model tests run locally, model fetched), `test_semantic_off_no_import.py`; updated `test_prd024_spike_facts.py` (embedder sanctioned, laziness enforced by AST).
- Run: 36 passed (new files + spike facts); 38 passed, 1 skipped (caddy pin, dockerfile healthcheck, chat UI startup guard, untouched app); `test_main.py -k lifespan` 22 passed.
- Full suite: GitHub CI on push (user decision).

## Deviations

- `MAX_WORDPIECES` stays in `semantic_duplicates` (embedder imports it); pins module does not hold it.
- `.dockerignore` gains `models/`.
- Off-mode subprocess test asserts on onnxruntime, tokenizers, embedder only, not numpy.
- Self-test publishes the loaded model only after it passes (no thread sees an unverified model).

## Acceptance Criteria

All five (embed/token_count/1,536 bytes; off => no import; boot load/hash/self-test; fetch script + Dockerfile; CI cache + require flag) pass; tests per the plan's AC table. Docker build not run (STORY-014).
