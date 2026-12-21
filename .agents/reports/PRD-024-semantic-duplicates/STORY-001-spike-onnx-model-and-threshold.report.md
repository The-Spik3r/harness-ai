---
story: STORY-001
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-001-spike-onnx-model-and-threshold.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: fcccdb4
status: COMPLETE
completed: 2026-12-19
---

# Implementation Report - STORY-001: Spike - onnxruntime/tokenizers pins, ONNX model, measurements, threshold

**Plan**: `.agents/plans/PRD-024-semantic-duplicates/completed/STORY-001-spike-onnx-model-and-threshold.plan.md`
**Epic Branch**: `epic/PRD-024-semantic-duplicates`
**Commit**: `fcccdb4`

## Summary

Spike, no `app/` change. Pins `onnxruntime==1.32.0` and `tokenizers==0.23.3`; model `all-MiniLM-L6-v2` at commit `1110a243...` (sha256 pinned, `MODEL_VERSION = minilm-l6-v2@6fd5d72fe458`); latency measured (p50 3.9 / 13.5 / 59.5 ms at 17 / 64 / 256 wordpieces, GIL released, 7.6x on 32 threads); libSQL vector functions verified against the dev server on :8080; 60-pair seed corpus scored; chat default threshold 0.95 (PRD's provisional 0.92 fails F6: 3 false positives). Findings in `.agents/PRDs/PRD-024-semantic-duplicates/SPIKE.md`.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | Re-verify pins (`pip check`, wheel downloads, sizes identical) | `requirements.txt`, SPIKE.md s1 | done |
| 2 | Re-verify model hashes, `models/` ignored | SPIKE.md s2, `.gitignore` | done |
| 3 | Re-run bench, score, vector check (server now up: verified) | SPIKE.md s3-s5 | done |
| 4 | Facts test | `tests/test_prd024_spike_facts.py` | done |
| 5 | Report, archive plan, commits | this file | done |

## Validation Results

| Check | Result |
|-------|--------|
| Backend import | OK |
| `pip check` | No broken requirements found |
| Tests | 5 passed (`tests/test_prd024_spike_facts.py`) |
| E2E | 3/3: app import OK; model embeds to unit-norm 384-d vectors (bench/score); corpus at 0.95 gives hard-negative FP 0 |

Full suite: GitHub CI on push (user decision).

## Files Changed

| File | Action |
|------|--------|
| `requirements.txt` | UPDATE (2 pins) |
| `.gitignore` | UPDATE (`models/`) |
| `tests/fixtures/semantic_duplicates_corpus.yaml` | CREATE |
| `tests/test_prd024_spike_facts.py` | CREATE |
| `.agents/PRDs/PRD-024-semantic-duplicates/SPIKE.md` | CREATE |
| plan (archived), report, story + index | CREATE/UPDATE |

## Deviations from Plan

- AC4: the server check ran (Docker came up), so SPIKE.md s4 now records the server result instead of "not verified".
- The plan's `pip download` command fails for `tokenizers` with a lone `--platform manylinux_2_28_x86_64` (its wheel is `manylinux_2_17`); passing the three manylinux tags together works. Noted in SPIKE.md s1.
- Orchestrator decisions recorded in SPIKE.md: chat 0.95; `THRESHOLD_CODE` unset by default, 0.97 recommended and unmeasured; transitive deps unpinned; STORY-007 hash-checks both files.
- Not verified (stated in SPIKE.md): Linux image build and size delta, deployment-CPU latency, bit-equality under thread contention.

## Tests Written

| Test File | Test Cases |
|-----------|------------|
| `tests/test_prd024_spike_facts.py` | pins exact and installed; app imports no onnxruntime/tokenizers/numpy; `models/` git-ignored; seed corpus schema; model version string |

## Acceptance Criteria

- [x] AC1 pins, wheels, sizes (test_pins_are_exact_and_installed; SPIKE.md s1)
- [x] AC2 pinned model, URLs, hashes, MODEL_VERSION (SPIKE.md s2; test_model_version_string)
- [x] AC3 latency and GIL (SPIKE.md s3; hardware dependent, not a CI test)
- [x] AC4 libSQL vector functions: embedded and server verified (SPIKE.md s4)
- [x] AC5 corpus, distribution, threshold (SPIKE.md s5; test_seed_corpus_schema)
