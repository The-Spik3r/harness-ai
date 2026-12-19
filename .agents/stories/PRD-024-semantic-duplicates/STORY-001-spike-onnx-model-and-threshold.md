---
id: STORY-001
prd: PRD-024
slug: spike-onnx-model-and-threshold
title: "Spike — pin onnxruntime/tokenizers, pin the ONNX MiniLM model, measure, and set the provisional threshold"
type: spike
priority: high
complexity: large
phase: "1 - Spike and pin"
status: done
labels: [spike, embeddings, dependencies]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-001-spike-onnx-model-and-threshold.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-001-spike-onnx-model-and-threshold.report.md
commit: fcccdb4
depends_on: []
blocks: [STORY-007, STORY-012, STORY-014]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-001: Spike — pin onnxruntime/tokenizers, pin the ONNX MiniLM model, measure, and set the provisional threshold

## Description

As a platform operator, I want the facts the PRD marks unverified settled with numbers, so that the embedder, the image and the threshold are built on measurements and not guesses.

## Acceptance Criteria

- [ ] Given PyPI, when the spike is done, then `requirements.txt` pins exact `onnxruntime` and `tokenizers` versions that install on Python 3.11 for Windows and Linux (CI's `pip install -r requirements.txt` succeeds), and the findings file records the wheel sizes
- [ ] Given `sentence-transformers/all-MiniLM-L6-v2`, when the ONNX model and `tokenizer.json` are obtained from a pinned source (a Hugging Face revision SHA, not `main`), then the findings record the download URLs, each file's SHA-256 and size, and the `MODEL_VERSION` string `minilm-l6-v2@<sha256[:12]>`
- [ ] Given a throwaway script in the scratchpad running the model with `intra_op_num_threads=1`, mean pooling and L2 normalisation, when measured, then the findings record per-inference latency (p50/p95 on 16-, 64- and 256-wordpiece inputs, 50 runs) and whether `InferenceSession.run` releases the GIL (wall time of 32 threads vs serial)
- [ ] Given the digest-pinned libSQL test server and `libsql==0.1.11`, when `vector32` / `vector_distance_cos` are tried, then the findings say whether they work (recorded, not used: D4)
- [ ] Given a 60-pair seed corpus (at least 36 hard negatives across the F6 classes), when scored with the real model and a scratch implementation of the D7 veto, then the findings give the similarity distribution of each label and recommend the shipped default threshold (OD8: never below the value at which no hard negative would be held without the veto's help on the paraphrase-like negatives), and the seed corpus is committed as the start of `tests/fixtures/semantic_duplicates_corpus.yaml` (F6 schema)

## Technical Notes

- Findings go in `.agents/PRDs/PRD-024-semantic-duplicates/SPIKE.md` (the source later stories cite). No application code in `app/`; the measurement scripts stay in the scratchpad or are summarised in SPIKE.md.
- Image delta: if `docker build` is feasible on this machine within ~20 min, measure the delta of adding the two wheels + model; otherwise record the wheel + model sizes as the estimate and leave the build measurement to STORY-014.
- Prefer an ONNX file already published by the model repo (e.g. its `onnx/model.onnx`) at a pinned commit over exporting it yourself (no PyTorch in the venv). Record its license (Apache-2.0 expected).
- Corpus YAML schema (F6): a list of `{a, b, label: hold|answer, profile: chat|code, class, note}`; `class` is the hard-negative class (`identifier`, `number`, `quote`, `negation`, `entity`, `language`, `scope`, `long-prefix`) or `paraphrase`.
- Do not download anything into the repo tree except the corpus; model files go to a git-ignored directory (see STORY-007, `models/` is the proposed local dir; add it to `.gitignore` here).

## Dependencies

- **Blocked by**: None
- **Blocks**: STORY-007, STORY-012, STORY-014

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 8, 12 (Phase 1), 15 (Not verified), F2, F6, OD5, OD8
