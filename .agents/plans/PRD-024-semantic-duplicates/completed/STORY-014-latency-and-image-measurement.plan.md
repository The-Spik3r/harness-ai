---
story: STORY-014
prd: PRD-024
slug: latency-and-image-measurement
title: "scripts/measure_semantic_latency.py and the measured latency and image-size figures"
type: NEW_CAPABILITY
complexity: small
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-20
---

# Plan: scripts/measure_semantic_latency.py and the measured figures

## Summary

A spike script in the shape of `scripts/measure_usage_latency.py`: it times step 4b's work (`token_count` + `embed` + `find_semantic_candidates` + `best_match`) over `--runs` (default 50) for a typical (<= 64-wordpiece) anchor at candidate counts 0, 10, 200, prints min/p50/p95/max, and records nothing as pass/fail. Candidates are seeded through the pipeline's own insert path and removed afterwards. The implementer then runs it, builds the image before/after, and writes the figures into the story report for STORY-015. No app code changes.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-014-latency-and-image-measurement.md` (AC text lives there)
- PRD sections used: 4 (Evaluation and operations), 11 (Quality indicators: p95 <= 30 ms target, image delta), Risk 3, OD5, D3/D4/D13
- Systems affected: `scripts/`, `tests/`; report only. No `app/`, `Dockerfile` or docs edits (docs are STORY-015).

## Design Decisions (binding from the orchestrator, plus edge cases)

- **Database**: measures against whichever local libSQL the env names. In this run that is `http://127.0.0.1:8103` (`HARNESS_TEST_LIBSQL_URL` = `DATABASE_URL`, empty `TURSO_AUTH_TOKEN`), not :8080. "The local libSQL dev server" in the AC means a local libSQL. URL resolution is copied from the usage script (`--database-url`, else `HARNESS_TEST_LIBSQL_URL`, else `http://127.0.0.1:8080`), bootstrapped into `os.environ` before the first `app.` import. Same `_guard_local` / `--allow-remote-database`.
- **Seeding uses the pipeline's insert path**: each candidate = `audit_logger.log_query(...)` (a plain success row, `success=True`, no block/denial/limit, so it passes `_PRIOR_QUERY_PREDICATES`, `app/db/database.py:1775-1781`) returning an `AuditRef`, then `database.insert_dedup_embedding(ref.audit_id, user_id, context_hash, ref.timestamp, MODEL_VERSION, veto_fingerprint(text), encode_embedding(vec))` exactly as `_store_embedding` does (`app/services/query_pipeline.py:629-655`). No raw `INSERT INTO dedup_embeddings`. A `ref.audit_id is None` (journal-only) aborts the run with exit 1: such a row would not be a candidate.
- **Scope that cannot collide**: one bench user id per arm, `f"{prefix}-{uuid4().hex[:8]}"` (default prefix `story014-bench`), and the lookup uses a `context_hash` from `dedup_context_hash(user_id, dedup_parts(user_id, [turn]))` for that same user. Lookup scope is `user_id + context_hash + model_version + window`, so no real row can match and no real user's lookup can see these rows.
- **Cleanup**: `finally` deletes `dedup_embeddings` then `audit_logs` rows `WHERE user_id = ?` for each bench id (raw, because no public delete exists; same justification as `_cleanup` in `scripts/measure_usage_latency.py:262-272`). Prints the row counts; `--keep` skips it. Cleanup runs even when seeding or timing raised.
- **Candidate counts**: arms `0, 10, 200` by default (`--counts 0,10,200`); each arm seeds exactly N rows for its own user and calls `find_semantic_candidates(..., limit=N or default)` with `limit=settings.DUPLICATE_SEMANTIC_MAX_CANDIDATES`. 0 is a user with no rows. Seed vectors are `embed()` of N distinct word-only sentences (no digits, so veto hashes are equal and every candidate survives the veto and `best_match` decodes and dots all N, the worst case). The probe anchor is a different sentence, 8-14 words, asserted <= 64 wordpieces via `token_count` before timing.
- **Timed = step 4b's work, not the pipeline**: per run, one `_timed` over `token_count(anchor)` + `embed(anchor)` + `find_semantic_candidates` + `best_match` (mirrors `query_pipeline.py:566-607`). Also time the three parts separately (`embed`, `lookup`, `match`) so the report says where the cost sits. One warm-up (`warm_up(model_dir)` + one discarded full run) before timing: model load and the self-test are boot cost, not request cost. Statement check, like the usage script: record SQL via `Recording` and refuse to report unless the lookup issued exactly one statement (PRD 11: "one lookup").
- **No assertion on latency** (spike, as the usage script). The report line states `p95 <= 30 ms: met / NOT met` per arm; if any arm misses, it says so and recommends OD5 (int8) or not, with no switch made. Max is printed (AC) in addition to min/p50/p95.
- **Model**: `--model-dir` (default env `DUPLICATE_SEMANTIC_MODEL_DIR`, else `models/minilm-l6-v2`); missing model = clear exit 1 naming `python scripts/fetch_semantic_model.py` (no traceback). Imports `app.services.embedder` inside the command, never at module top, so import-time stays free (AC4) and the module honours "only the embedder imports onnxruntime".
- **Single process, one thread, never concurrent with pytest** (shared libSQL, and the orchestrator holds the implement step until no other slot runs the model). `PYTHONUTF8=1` on every run.
- **Image-size delta**: `docker build` before/after, throwaway tags, no push, removed afterwards.
  - before: `git archive fcccdb4^ | docker build -t harness-sem-measure:before -` (`fcccdb4` is STORY-001, the commit that first pins onnxruntime/tokenizers in `requirements.txt:20-21`; its parent has neither the runtime nor the model layer).
  - after: `docker build -t harness-sem-measure:after .` at this worktree's HEAD (the Dockerfile bakes the model: `Dockerfile:62-68`).
  - delta = `docker image inspect --format '{{.Size}}'` of the two, plus the `docker history` size of the new layers (pip layer, model layer) to split runtime from model. Layer cache is shared (builder, apt, spaCy), so the cost is roughly the delta itself plus any cache miss. Run with a long timeout in the background; if the engine is down or a build fails (network, `reflex export`), do NOT start Docker Desktop: record "not measured: <reason>" and quote STORY-001's estimate, **190-220 MB fp32 (120-150 MB int8)** (`SPIKE.md` section 6), labelled as an estimate. Remove both tags (`docker rmi`) and touch no other image (`harness-ai-harness-ai:latest` etc. are not ours).

## Skills In Use

None (`frontend-design` is the only skill; no UI).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Module docstring, bootstrap, guard | `scripts/measure_usage_latency.py:1-140` | env bootstrap before `app.` imports, `_guard_local`, docstring that explains what is and is not measured |
| Recording, Samples, `_timed` | `scripts/measure_usage_latency.py:150-215` | copy as the usage script does from `measure_history_latency.py`; extend `Samples.summary()` to also return max |
| Report block + `--keep` cleanup + parser + `main(argv)` | `scripts/measure_usage_latency.py:300-440` | same CLI shape: `--runs`, `--database-url`, `--user-id`, `--keep`, `--allow-remote-database`; add `--counts`, `--model-dir` |
| Step 4b under measurement | `app/services/query_pipeline.py:529-612` | the exact call sequence and the `MODEL_VERSION`/threshold/`MAX_CANDIDATES` it uses |
| Insert path | `app/services/query_pipeline.py:629-655`, `app/services/audit_logger.py:51-` | `log_query` then `insert_dedup_embedding` with `encode_embedding` |
| Tests | `tests/test_measure_usage_latency.py:26-120` | fresh-interpreter import probe, `p95` nearest-rank, guard, in-process `main(["--runs","3"])` |
| Real-model skip | `tests/_semantic_model.py:16-40` | `model_dir()` skips locally, fails in CI |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `scripts/measure_semantic_latency.py` | CREATE | the benchmark |
| `tests/test_measure_semantic_latency.py` | CREATE | import/args smoke (AC4), percentile/max, guard, short run, cleanup |
| `tests/conftest.py` | UPDATE | add the short-run test nodeids to `_DB_NODEIDS` (`tests/conftest.py:131-146`), because it reaches storage without a storage fixture |
| `.agents/reports/PRD-024-semantic-duplicates/STORY-014-latency-and-image-measurement.report.md` | CREATE (implement) | figures, machine, p95 verdict, OD5 recommendation, image delta |

## Tasks

### Task 1: Script
- **File**: `scripts/measure_semantic_latency.py` (CREATE)
- **Implement**: as in Design Decisions. Imports: `database`, `audit_logger`, `semantic_duplicates` (pure), `duplicate_checker.dedup_parts/dedup_context_hash` at top (none loads onnx); `embedder` only inside functions. Report header `--- PRD-024 STORY-014 semantic step-4b latency ---` with endpoint, host/OS, CPU count (`os.cpu_count()`), python, onnxruntime version, model version, runs, one line per arm (`count  n  min  p50  p95  max`, plus embed/lookup/match p50), statement count, and the 30 ms verdict.
- **Mirror**: `scripts/measure_usage_latency.py:300-440`
- **Validate**: `PYTHONUTF8=1 python scripts/measure_semantic_latency.py --runs 3 --counts 0,3` against :8103, then confirm 0 leftover rows (below).

### Task 2: Tests
- **File**: `tests/test_measure_semantic_latency.py` (CREATE); `tests/conftest.py` (UPDATE `_DB_NODEIDS`)
- **Implement**: (a) fresh-interpreter probe: importing the script and `_build_parser().parse_args(["--runs","5","--counts","0,10"])` leaves `database._client is None` and `"app.services.embedder"`, `"onnxruntime"` not in `sys.modules` (subprocess, per the brief's `sys.modules` rule); (b) `--counts` parsing rejects non-integers/negatives; (c) `Samples.summary()` nearest-rank p95 and max; (d) guard refuses a remote host; (e) short run `main(["--runs","3","--counts","0,3"])` using `tests/_semantic_model.py::model_dir()` skip: report contains `p50 ms`, `p95 ms`, a `30 ms` verdict line, and `audit_logs` + `dedup_embeddings` have 0 rows for `story014-bench%` afterwards (query `user_id LIKE`); (f) cleanup runs when the lookup is monkeypatched to raise (exit non-zero, 0 rows left). Keep the `os.environ` DATABASE_URL restore dance from `tests/test_measure_usage_latency.py:20-31`.
- **Validate**: `PYTHONUTF8=1 ... pytest -q -p no:cacheprovider tests/test_measure_semantic_latency.py`

### Task 3: Measure latency (implement step, quiet machine)
- Run `python scripts/measure_semantic_latency.py --runs 50` against :8103 (pytest not running). Capture the output verbatim for the report; run twice and report both if p95 differs by > 20%. Check afterwards: `SELECT COUNT(*) FROM audit_logs WHERE user_id LIKE 'story014-bench%'` and the same for `dedup_embeddings` are 0.

### Task 4: Measure image delta
- As in Design Decisions; foreground is not viable, so run the builds with `run_in_background` and wait for the notification. Record sizes in MB (decimal, as Docker prints) and bytes.

### Task 5: Report
- Write the report (`.agents/commands/implement.md` format): machine (CPU model, cores, RAM, OS via `platform` + `wmic`/PowerShell), figures per arm, p95 <= 30 ms met or not per arm, OD5 recommendation (no switch), image delta (measured or estimate, labelled), what STORY-015 should publish in `docs/features.md` (beside the usage-limit figures at `docs/features.md:222`) and `docs/deployment.md`. Remind that Windows figures are not the CI/Linux container's.

## End-to-End Tests

- [ ] `scripts/measure_semantic_latency.py --runs 50` against :8103 prints all arms and cleans up 100% of its rows
- [ ] Image builds (or "not measured" with reason) recorded

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider \
  tests/test_measure_semantic_latency.py tests/test_measure_usage_latency.py \
  tests/test_embedder.py tests/test_db_isolation_harness.py
```
(Worktree form: use `WT_PYTHON` and the 8103 env prefix. `test_untouched_app.py` not needed: no `app/` file touched. `test_db_isolation_harness.py` covers the `conftest.py` `_DB_NODEIDS` edit. No test renamed or removed.)

## Acceptance Criteria -> Tasks -> Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 script measures step 4b, 50 runs, counts 0/10/200, p50/p95/max | 1, 3 | `test_measure_semantic_latency.py` short run; Task 3 output in report |
| AC2 report: figures, machine, p95 <= 30 ms verdict, OD5 advice | 3, 5 | report (no test; no latency asserted) |
| AC3 image delta before/after, or STORY-001 figure stated as such | 4, 5 | report |
| AC4 import/arg parse without touching the DB | 1, 2 | `test_importing_the_script_and_parsing_arguments_opens_no_connection` (name to choose) |

## Risks

Windows figures differ from the Linux container (say so). `log_query` journal-only exits 1. Docker builds may fail: use the labelled estimate.
