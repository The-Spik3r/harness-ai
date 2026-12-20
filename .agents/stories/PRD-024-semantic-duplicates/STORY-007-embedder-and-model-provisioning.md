---
id: STORY-007
prd: PRD-024
slug: embedder-and-model-provisioning
title: "In-process embedder, model provisioning (Dockerfile, fetch script, CI) and the boot self-test"
type: feature
priority: high
complexity: large
phase: "2 - Storage and matching"
status: done
labels: [backend, embeddings, docker, ci]
epic_branch: epic/PRD-024-semantic-duplicates
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-007-embedder-and-model-provisioning.plan.md
report: .agents/reports/PRD-024-semantic-duplicates/STORY-007-embedder-and-model-provisioning.report.md
commit: 9f1516a
depends_on: [STORY-001, STORY-003]
blocks: [STORY-008, STORY-012, STORY-014]
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-007: In-process embedder, model provisioning (Dockerfile, fetch script, CI) and the boot self-test

## Description

As a platform operator, I want the pinned model baked into the image, fetched and hash-checked for local runs and CI, loaded only when the feature is on, and refusing to boot when it is wrong, so that the embedder never downloads at runtime and never runs silently broken.

## Acceptance Criteria

- [ ] Given `app/services/embedder.py`, when `embed(text)` is called, then it returns the 384-dim L2-normalised float32 little-endian vector (1,536 bytes) from `onnxruntime` (`intra_op_num_threads=1`) + `tokenizers`, mean-pooled over the attention mask, with truncation at 256 wordpieces; `token_count(text)` returns the untruncated wordpiece count; `MODEL_VERSION = "minilm-l6-v2@<sha256[:12]>"` from STORY-001
- [ ] Given mode `off`, when the app boots and serves requests, then neither `app.services.embedder` nor `onnxruntime` is in `sys.modules` (the embedder imports onnxruntime lazily, and nothing imports the embedder at module level when off)
- [ ] Given mode ≠ `off`, when the app boots, then the model loads from `DUPLICATE_SEMANTIC_MODEL_DIR`, its SHA-256 is checked, and a fixed self-test pair (a paraphrase above and an unrelated pair below fixed bounds) passes; a missing file, a wrong hash or a failed self-test stops the boot with a message naming the setting and the path
- [ ] Given `scripts/fetch_semantic_model.py`, when run, then it downloads the pinned files to the model dir and verifies their SHA-256 (refusing a mismatch); the `Dockerfile` runs the same fetch at build time and sets `DUPLICATE_SEMANTIC_MODEL_DIR` to the baked path
- [ ] Given CI, when the workflow runs, then the model is fetched (cached by `actions/cache` keyed on the pinned hash) and the embedder's real-model tests run; locally a missing model skips only those tests with a message naming the fetch script, while in CI (an env flag like `HARNESS_REQUIRE_SEMANTIC_MODEL=1`, the `HARNESS_REQUIRE_CADDY` pattern) a missing model fails them

## Technical Notes

- Orchestrator decision (STORY-006): the float32 little-endian codec lives in `app/services/semantic_duplicates.py` (`encode_embedding` / `decode_embedding`); the embedder returns L2-normalised vectors as a float sequence and does not define its own byte format. `semantic_duplicates` is stdlib-only (numpy is not a declared dependency); keep it importable without onnxruntime.
- Pins, URLs and hashes come from `.agents/PRDs/PRD-024-semantic-duplicates/SPIKE.md` (STORY-001). One module-level constant per pinned fact, shared by the fetch script, the embedder and the Dockerfile (the Dockerfile can call the script).
- Load once per process (a lock-guarded lazy singleton); the session is thread-safe for `run`.
- Boot hook: the FastAPI `lifespan` in `app/main.py`; check whether the chat UI process (Reflex, `chat_ui/`) runs the pipeline in-process too — if it does, it needs the same warm-up; follow how `init_db()` is called there.
- `.gitignore` the local model dir (if STORY-001 did not).
- Tests: `tests/test_embedder.py` (real model, skip/require as above) and an off-mode `sys.modules` test.

- Orchestrator decision (STORY-001 spike): hash-check **both** pinned files (`model.onnx` and `tokenizer.json`) in the fetch script, the Dockerfile and the boot self-test; `MODEL_VERSION` keeps only the model hash. The model needs `token_type_ids` as an input (zeros). Transitive dependencies of `onnxruntime`/`tokenizers` (huggingface-hub, protobuf, flatbuffers, …) stay unpinned, as the repo does for every other package's transitive deps; the embedder never imports `huggingface_hub` and never downloads at runtime.

## Dependencies

- **Blocked by**: STORY-001, STORY-003
- **Blocks**: STORY-008, STORY-012, STORY-014

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Embedding), 6.7 (Baked models), 8, F2, D1, D10, Risk 4
