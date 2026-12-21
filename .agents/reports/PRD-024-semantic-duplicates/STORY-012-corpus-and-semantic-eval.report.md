---
story: STORY-012
prd: PRD-024
plan: .agents/plans/PRD-024-semantic-duplicates/completed/STORY-012-corpus-and-semantic-eval.plan.md
epic_branch: epic/PRD-024-semantic-duplicates
commit: 74e5c79
status: COMPLETE
completed: 2026-12-20
---

# Implementation Report — STORY-012: Full evaluation corpus and the semantic_eval precision gate

**Plan**: `.agents/plans/PRD-024-semantic-duplicates/completed/STORY-012-corpus-and-semantic-eval.plan.md`
**Commit**: `74e5c79`

## Summary

The corpus grew from 60 to 225 hand-written pairs (145 hard negatives = 64.4 %, 80 paraphrases). A no-model structural test (default suite) pins its shape. An opt-in real-model eval (`-m semantic_eval` or `--run-semantic-eval`) replays each pair through `eligibility`, `embedder.embed`, `Candidate`/`encode_embedding`/`veto_fingerprint` and `best_match`, with thresholds from `settings.semantic_threshold`. The decision procedure fired on the first run: **the shipped threshold is raised 0.95 → 0.98** (config, PRD §9.4, `test_config.py`). **OD4 was not needed.**

## Decision procedure (what the run showed)

First run, at 0.95 (chat) / 0.97 (code): 3 `answer` pairs held, all chat, none an entity swap: scope "pros vs cons" 0.9611, long-prefix conference 0.9630, long-prefix home buying 0.9562. Worst veto survivor 0.9630. Branch taken: step 3 "other classes" → raise to the lowest sweep value with a margin of at least 0.01 over the worst survivor: 0.9630 + 0.01 = 0.973, so **0.98** (0.97 would leave a 0.007 margin).
OD4: all 24 entity pairs survive the veto (proper names are not extracted), but the highest scores 0.926, below even 0.95; none was held, so the grammar and the `ANCHOR` literal at `tests/test_semantic_veto.py` are unchanged.
Sweep (both profiles, same threshold): 0.95 TP 61 FP 3 recall 0.763; 0.96 57/2; 0.97 48/0 recall 0.600; **0.98 37/0 recall 0.4625**; 0.99 24/0 recall 0.300.

Shipped (0.98, code inherits, `THRESHOLD_CODE` unset): chat TP 22 FP 0 of 61 holds, precision 1.00, recall 0.361; code TP 15 FP 0 of 19, precision 1.00, recall 0.789; overall precision 1.00, recall 0.4625. Hard negatives held: 0 of 145; all eligible (skipped 0). Code at 0.97 was also safe (FP 0, recall 0.842), so the old `0.97` code recommendation is moot (now below the base). OD8 holds (never below 0.95). Recall is low and is a real cost: it is the honest result of long-prefix/scope pairs at 0.96.
Next-nearest survivors at 0.98: 0.9630, 0.9611, 0.9562, 0.9464 (fr, refuse vs accept), 0.9442, 0.9402, 0.9392, 0.9382 (code, delete vs keep), 0.9373 (code).

Run count: the eval ran four times in total: the decision run, a re-run after fixing a mislabelled report column (the report said "vetoed" only when the vetoed candidate also reached the threshold), and two confirmation runs after the threshold change. The report column fix changed no decision.

## Tasks Completed

| # | Task | File | Status |
|---|------|------|--------|
| 1 | `semantic_eval` marker + `--run-semantic-eval`; selected by `-m` expression too | `tests/conftest.py`, `tests/test_semantic_eval_marker.py` | ✅ |
| 2 | Structural corpus test | `tests/test_semantic_corpus.py` | ✅ |
| 3 | Corpus 60 → 225 pairs | `tests/fixtures/semantic_duplicates_corpus.yaml` | ✅ |
| 4 | The eval | `tests/test_semantic_eval.py` | ✅ |
| 5 | Decision procedure: threshold 0.95 → 0.98 | `app/config.py`, PRD §9.4, `tests/test_config.py` | ✅ |
| 6 | Relax the seed-count guard | `tests/test_prd024_spike_facts.py` | ✅ |

## Validation Results

| Check | Result |
|-------|--------|
| App import | ✅ |
| Targeted tests (corpus, marker x3, eval, spike facts, veto, pipeline, off-no-import, chat hold, untouched app, PII integration) | ✅ 155 passed, 1 skipped (the eval, skipped by default) |
| `tests/test_config.py -k semantic` | ✅ 35 passed |
| `tests/test_v1_errors.py -k semantic` | ✅ 2 passed |
| Opt-in eval `-m semantic_eval -s` with the real model | ✅ 1 passed |
| Full suite | GitHub CI on push (user decision) |

## Deviations from Plan

- Orchestrator notes applied: model from `tests/_semantic_model.model_dir()` (no absolute `DUPLICATE_SEMANTIC_MODEL_DIR` branch); opt-in is `-m semantic_eval` (expression mentions it and does not say `not semantic_eval`) or `--run-semantic-eval`.
- Corpus has 225 pairs, not 220: language has 19 (15 non-English, 4 seed English), long-prefix 40, code profile 57 pairs (38 hard, 19 paraphrases).
- The seed-note rule (>= 5 words) applies to the 165 appended pairs only; the 60 seed pairs keep their short notes.
- Threshold change touched `tests/test_config.py` (default pin) with a STORY-012 comment. PRD §9.4 row, the PRD line 54 checklist and the `THRESHOLD_CODE` row updated. SPIKE.md and STORY-003 text are history and left alone.

## Tests Written

| Test File | Test Cases |
|-----------|------------|
| `tests/test_semantic_corpus.py` | 12: schema, labels, size/share, class quotas, code share, paraphrase subtypes, notes, no duplicates, language, long-prefix shape, boundary pairs, PRD §9.4 row vs Settings default |
| `tests/test_semantic_eval_marker.py` | 6: skipped by default, `-m` runs it, flag runs it, `not semantic_eval` stays skipped, other flags do not unskip, registered |
| `tests/test_semantic_eval.py` | 1 opt-in gate (hard negatives 0 held, overall precision >= 0.99, >= 90 % eligible, recall > 0) + printed report |

## Acceptance Criteria

- [x] AC1 corpus >= 200 pairs, >= 60 % hard negatives, every F6 class, non-English pairs are `answer`: `tests/test_semantic_corpus.py`
- [x] AC2 eval uses the pipeline's functions; 1.00 on hard negatives, >= 0.99 overall; recall printed; opt-in marker: `tests/test_semantic_eval.py`, `tests/test_semantic_eval_marker.py`
- [x] AC3 OD4 not needed (no entity swap held); report says so
- [x] AC4 the shipped threshold agrees across config, PRD §9.4 and the eval: `tests/test_semantic_corpus.py::test_prd_threshold_row_matches_the_settings_default`
- [x] AC5 structural test runs in the default suite

For STORY-015: document `pytest tests/test_semantic_eval.py -m semantic_eval -s` in `docs/testing.md`, and the 0.98 default and its recall cost in the README/roadmap.
