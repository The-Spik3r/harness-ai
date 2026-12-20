---
story: STORY-014
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-014-latency-and-image-measurement.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: 97f24ae
status: COMPLETE
completed: 2026-12-20
---

# Implementation Report — STORY-014: latency and image measurement

**Commit**: `97f24ae`

## Summary

`scripts/measure_semantic_latency.py` times step 4b's work (`token_count` + `embed` + `find_semantic_candidates` + `best_match`, parts timed separately) over 50 runs at 0, 10 and 200 candidates. Candidates are seeded through `log_query` + `insert_dedup_embedding` and removed afterwards. No `app/` or `Dockerfile` change; nothing is asserted as a latency.

## Measurements

Machine: AMD Ryzen 7 5700X3D (8 cores / 16 threads), 39.9 GB RAM, Windows 11 Pro 10.0.26300, Python 3.12.10, onnxruntime 1.32.0, model `minilm-l6-v2@6fd5d72fe458`, libSQL dev server in Docker at 127.0.0.1:8103 (local). Probe anchor: 16 wordpieces (window 256). Single process, no pytest running. **Windows figures, not the CI/Linux container's.**

Run 1 (ms):

| cands | n | min | p50 | p95 | max | embed p50 | lookup p50 | match p50 |
|---|---|---|---|---|---|---|---|---|
| 0 | 50 | 6.31 | 7.23 | 8.21 | 8.73 | 4.39 | 2.75 | 0.10 |
| 10 | 50 | 7.35 | 8.23 | 9.01 | 9.06 | 4.27 | 3.60 | 0.36 |
| 200 | 50 | 25.08 | 31.09 | 32.88 | 34.01 | 4.80 | 20.68 | 5.47 |

Run 2 (repeat; the 200 arm's p95 moved 12%, under the 20% threshold): 0 → p50 7.03 / p95 8.04 / max 8.73; 10 → 8.53 / 9.47 / 11.39; 200 → 32.20 / 36.74 / 38.70 (lookup p50 20.88, match p50 5.50).

Each lookup was exactly one SQL statement. Both runs cleaned up their rows (3 bench users, 210 + 210 rows).

**p95 <= 30 ms (PRD section 11): met at 0 and 10 candidates (about 8-9 ms); NOT met at 200 candidates (32.9 and 36.7 ms).**
The 200 arm is the worst case, `DUPLICATE_SEMANTIC_MAX_CANDIDATES`. The cost is the lookup (about 21 ms: transferring and decoding 200 x 1.5 KB BLOBs over HTTP to libSQL) plus 5.5 ms of pure-Python dot products. Inference is about 5 ms and flat.

**OD5 recommendation (int8): do not switch.** Inference is about 5 ms of 31, so int8 would not recover the miss. If the 30 ms target must hold at 200, lower `DUPLICATE_SEMANTIC_MAX_CANDIDATES` (about 100 would halve lookup and match cost) or vectorise `best_match` — a design choice for the orchestrator, not made here. A user with 200 embedded rows in 24 h inside one context is rare (it is the cap, not the typical case).

## Image delta

`git archive fcccdb4^ | docker build` (before) vs `git archive HEAD | docker build` (after), throwaway tags, removed afterwards; no other image touched.

- `docker image inspect` Size: before 665,326,415 B, after 789,907,351 B: **+124.6 MB** (on this Docker's image store this is the compressed size, which is why it is below the layer sum).
- Uncompressed layers (`docker history`): pip layer 565 MB → 684 MB (+119 MB: onnxruntime, tokenizers and their deps, numpy and others already present), model layer +90.9 MB, `COPY . .` +0.5 MB. Total about **+210 MB uncompressed**, matching STORY-001's estimate (190-220 MB fp32).

## For STORY-015

Publish beside the usage-limit figures (`docs/features.md:222`) and in `docs/deployment.md`: p95 about 8-9 ms at 0-10 candidates and about 33-37 ms at 200 on a Windows desktop (Ryzen 7 5700X3D), the 30 ms target met except at the 200-candidate cap, and the image delta (+~210 MB uncompressed layers, +125 MB by `docker image inspect`). Say the figures are not the Linux container's.

## Tasks / files

| File | Action |
|---|---|
| `scripts/measure_semantic_latency.py` | CREATE |
| `tests/test_measure_semantic_latency.py` | CREATE (11 cases incl. parametrised) |
| `tests/conftest.py` | UPDATE (`_DB_NODEIDS`, 2 nodeids) |

## Validation

Backend import OK. Targeted pytest (`test_measure_semantic_latency.py`, `test_measure_usage_latency.py`, `test_embedder.py`, `test_db_isolation_harness.py`): 99 passed, 0 failed, 0 skipped. Full suite: GitHub CI on push (user decision). E2E: 50-run measurement and image builds done.

## Deviations

None of substance. The probe window is 256 wordpieces (the real `MAX_WORDPIECES`), not 64 as the plan said; the probe is 16. Image builds used `git archive HEAD` (not the working directory) so the gitignored local `models/` did not inflate the after image.

## Acceptance Criteria

- [x] Script measures step 4b, 50 runs, counts 0/10/200, min/p50/p95/max
- [x] Figures, machine, p95 verdict and OD5 advice recorded here
- [x] Image delta measured before/after
- [x] Importing/parsing opens no connection and loads no onnxruntime (`test_importing_the_script_and_parsing_arguments_opens_no_connection`)
