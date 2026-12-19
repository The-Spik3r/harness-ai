---
story: STORY-001
prd: PRD-024
slug: spike-onnx-model-and-threshold
title: "Spike — pin onnxruntime/tokenizers, pin the ONNX MiniLM model, measure, and set the provisional threshold"
type: NEW_CAPABILITY
complexity: large
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: Spike — onnxruntime/tokenizers pins, ONNX model, measurements, threshold

## Summary

A spike: no `app/` code. The research was run during planning (the planner had to, to pick pins and the corpus) and its results are already on disk, uncommitted: `SPIKE.md`, the two pins in `requirements.txt`, `models/` in `.gitignore`, and the 60-pair corpus. The implementer re-verifies the facts that can drift (hashes, wheels, numbers), adds one facts test in the PRD-023 spike style, writes the report and commits. The venv already has `onnxruntime 1.32.0` and `tokenizers 0.23.3` installed and the model in `models/minilm-l6-v2/` (git-ignored).

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-001-spike-onnx-model-and-threshold.md`
- PRD sections used: §8, §12 Phase 1, §15 Not verified, F2, F6, OD5, OD8, D7, D8
- Systems affected: `requirements.txt`, `.gitignore`, `tests/fixtures/`, one new test, docs under `.agents/`. Nothing under `app/`.

## Design Decisions (binding, from the orchestrator)

- Pins: exact `onnxruntime==1.32.0` and `tokenizers==0.23.3` (wheels exist for cp311 manylinux x86_64, cp311 win_amd64, cp312 win_amd64; resolves cleanly with `requirements.txt`; `pip check` clean). `tokenizers` was not pinned or constrained by anything before; it pulls an unpinned `huggingface-hub>=0.16.4,<3.0` stack (flagged to the orchestrator, not pinned here).
- Model: `sentence-transformers/all-MiniLM-L6-v2` at commit `1110a243fdf4706b3f48f1d95db1a4f5529b4d41`, files `onnx/model.onnx` (sha256 `6fd5d72f...6452`, 90,405,214 B) and `tokenizer.json` (sha256 `be50c362...2037`, 466,247 B), Apache-2.0. `MODEL_VERSION = "minilm-l6-v2@6fd5d72fe458"`. No PyTorch export. Inputs: `input_ids`, `attention_mask`, `token_type_ids` (all required, int64).
- Measurement protocol: tokenizers truncation 256, padding off; `intra_op_num_threads=1`; mean pooling over the attention mask; L2 norm. Result: p50/p95 3.90/4.16 ms (17 wp), 13.92/14.65 ms (64), 59.83/61.65 ms (256); GIL released (32 threads: 7.45x speedup over serial vs 0.98x control).
- Threshold: lowest value with no `answer` pair held is just above 0.9402; recommended `chat` default **0.95** (margin about 0.01); `code` safe default 0.97 (not measured, only 3 code pairs). The PRD's provisional 0.92 fails F6 on the seed (3 FPs, precision 0.842).
- libSQL vector check: **not verified against the server** (Docker engine down, :8080 refused). Embedded engine of `libsql==0.1.11` supports `F32_BLOB`, `vector32`, `vector_distance_cos`. Image delta: not built, estimated, STORY-014 measures.

## Skills In Use

None. `.agents/skills/` has only `frontend-design`; the story touches no UI (PRD §8 "Skill constraints").

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Spike facts as tests | `tests/test_prd023_mcp_sdk_facts.py:1-30` (docstring), `:45` (`_REPO_ROOT`), `:294-301` (`test_pin_is_exact_and_installed`) | A spike's findings kept as offline tests; exact-pin regex plus `importlib.metadata.version` |
| Import boundary | `tests/test_prd023_mcp_sdk_facts.py:304-` (`test_app_never_imports_mcp`) | Scan `app/**/*.py` with `ast`, fail on a forbidden import |
| requirements pin tests | `tests/test_config.py:656-658` | Regex over `requirements.txt` read as UTF-8; the file is CRLF, so use `\s*$` with `(?m)` |
| Fixture location | `tests/fixtures/` (existing: `prd021_gate_corpus.py`) | Corpus is data under `tests/fixtures/` |
| Commit / report flow | `.agents/PRDs/PRD-024-semantic-duplicates/SUBAGENT_BRIEF.md` "Commits" | Two commits, SHA filled by a chore commit |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `requirements.txt` | UPDATE (done by planner) | Two exact pins, CRLF kept |
| `.gitignore` | UPDATE (done by planner) | `models/` |
| `tests/fixtures/semantic_duplicates_corpus.yaml` | CREATE (done by planner) | 60-pair seed, F6 schema |
| `.agents/PRDs/PRD-024-semantic-duplicates/SPIKE.md` | CREATE (done by planner) | The findings; implementer re-verifies, corrects, completes |
| `tests/test_prd024_spike_facts.py` | CREATE | Facts that must not drift (below) |
| `.agents/reports/PRD-024-semantic-duplicates/STORY-001-spike-onnx-model-and-threshold.report.md` | CREATE | Report per implement.md |

## Tasks

### Task 1: Re-verify the pins
- **Implement**: confirm `requirements.txt` ends with the comment + `onnxruntime==1.32.0` + `tokenizers==0.23.3` (CRLF). Re-run `.venv/Scripts/python -m pip check` and `pip download --no-deps --only-binary=:all: --platform manylinux_2_28_x86_64 --python-version 3.11 --implementation cp -d <scratch> onnxruntime==1.32.0 tokenizers==0.23.3`. Fix SPIKE.md §1 if sizes differ.
- **Validate**: `.venv/Scripts/python -m pip check` prints "No broken requirements found."

### Task 2: Re-verify the model files
- **Implement**: `sha256sum models/minilm-l6-v2/model.onnx models/minilm-l6-v2/tokenizer.json` must equal SPIKE.md §2. If `models/` is missing, refetch from the `resolve/1110a243.../` URLs. `git check-ignore models/minilm-l6-v2/model.onnx` must print the path.

### Task 3: Re-run the measurements
- **Implement**: scripts are in the scratchpad (`scripts/emb.py`, `bench.py`, `score.py`, `vec.py`; if cleared, rewrite from SPIKE.md §3 and §5, they are about 60 lines). Run `bench.py` and `score.py` once more; numbers may differ by a few percent, but the recommendation (0.95) must still hold: no non-vetoed `answer` pair at or above 0.95, 14 of 20 paraphrases held. If `harness-libsql-dev` is reachable now (`docker ps`; do not start Docker), run `vec.py` and replace SPIKE.md §4's "not verified" with the server result and error text; use only a scratch table and drop it, never touch the test DB.
- **Validate**: update the SPIKE.md numbers that changed; keep "not verified" wording for what you could not observe.

### Task 4: Facts test
- **File**: `tests/test_prd024_spike_facts.py` (CREATE). **Mirror**: `tests/test_prd023_mcp_sdk_facts.py:294-325`.
- **Implement** (no network, no model needed, no DB; module docstring cites PRD-024 STORY-001):
  1. `test_pins_are_exact_and_installed`: regexes `(?m)^onnxruntime==1\.32\.0\s*$` and `(?m)^tokenizers==0\.23\.3\s*$`; `importlib.metadata.version` equals both; the existing pins `libsql==0.1.11`, `spacy==3.8.16` unchanged.
  2. `test_app_never_imports_onnxruntime_or_tokenizers`: `ast` scan of `app/`, assert no import of `onnxruntime`, `tokenizers`, `numpy` (STORY-007 will register `app/services/embedder.py` as the one sanctioned importer of the first two; leave a comment saying so).
  3. `test_model_dir_is_git_ignored`: `.gitignore` contains the line `models/`.
  4. `test_seed_corpus_schema`: `yaml.safe_load` the corpus; 60 entries; keys exactly `{a,b,label,profile,class,note}`; `label` in `{hold,answer}`; `profile` in `{chat,code}`; `class` in the eight hard-negative classes plus `paraphrase`; at least 36 hard negatives, all `answer`; every `paraphrase` is `hold`; every hard-negative class present; no empty text.
  5. `test_model_version_string`: a constant in the test, `"minilm-l6-v2@" + "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452"[:12]` equals `minilm-l6-v2@6fd5d72fe458` (documents the string STORY-007 builds; no file read, the model is not in CI).
- **Validate**: `PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_prd024_spike_facts.py`

### Task 5: Report and commits
- **Implement**: write the report (implement.md format). Commit 1: `docs(PRD-024): STORY-001 spike findings, pins, seed corpus` containing `requirements.txt`, `.gitignore`, the corpus, `SPIKE.md`, the test, the plan archived per implement.md, the report. Stage files explicitly. Commit 2: `chore(PRD-024): STORY-001 report; update status + index` with the SHA. Never stage `models/`. Regenerate the index.
- **Validate**: `git status --short` shows nothing under `models/`; `PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/gen_index.py PRD-024` prints `errors: none`.

## End-to-End Tests

- [ ] `.venv/Scripts/python -c "from app.main import app; print('OK')"` (the new wheels did not break the import; app still does not import them).
- [ ] Load the model once with the pinned wheels: `scripts/emb.py` embeds "hello" to a unit-norm 384-vector (spike E2E; no app route changes).
- [ ] The corpus scored with the real model at 0.95 gives hard-negative FP 0 (Task 3).

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
.venv/Scripts/python -m pip check
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_prd024_spike_facts.py tests/test_config.py -k "spike_facts or requirements or pyyaml or yaml"
```

`tests/test_untouched_app.py` is not needed: nothing under `app/` changes. DB tests are not needed (the dev server is down; this story does not touch storage). Full suite: GitHub CI on push (user decision).

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 pins, wheels, sizes | 1 | `test_prd024_spike_facts.py::test_pins_are_exact_and_installed`; SPIKE.md §1 (pip download, `pip check`) |
| AC2 pinned model, URLs, hashes, `MODEL_VERSION` | 2, 4 | SPIKE.md §2 hashes (`sha256sum`); `test_model_version_string` |
| AC3 latency + GIL | 3 | SPIKE.md §3 (scratch `bench.py`); not a CI test (hardware dependent) |
| AC4 libSQL vector | 3 | SPIKE.md §4: **embedded works; server not verified** (Docker down) unless Task 3 finds it up |
| AC5 corpus, distribution, threshold | 3, 4 | SPIKE.md §5; `test_seed_corpus_schema` |

Plus: no `app/` change (`test_app_never_imports_onnxruntime_or_tokenizers`), `models/` ignored (`test_model_dir_is_git_ignored`).

## Risks

- **Server vector check unverifiable now**: AC4 can only be fully met when Docker is up; fallback is the recorded "not verified" plus the embedded result.
- **`huggingface-hub` transitive floats** via `tokenizers`: orchestrator decision whether to pin it.
- **0.95 rests on 5 long-prefix + 5 entity pairs**: STORY-010 must grow those classes; OD4 if an entity swap reaches the threshold.
- **CRLF**: `requirements.txt` is CRLF; do not rewrite it with an editor that converts line endings.
