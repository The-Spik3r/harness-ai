---
story: STORY-012
prd: PRD-024
slug: corpus-and-semantic-eval
title: Full evaluation corpus (≥ 200 pairs) and the opt-in semantic_eval precision gate
type: NEW_CAPABILITY
complexity: medium
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-20
---

# Plan: Full evaluation corpus and the semantic_eval precision gate

## Summary

Grow the 60-pair seed corpus to 220 hand-written pairs, add a no-model structural test (default suite) and an opt-in real-model test (`semantic_eval`) that replays each pair through the pipeline's own decision functions. Then run the eval **once**, read the printed distribution, and apply the decision procedure below. Threshold and OD4 changes are conditional on that run.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-012-corpus-and-semantic-eval.md`
- PRD sections used: §4 (Evaluation), §6.4, §9.4 (threshold row), §11 (Quality indicators), F6, D7, D8, OD3, OD4, OD8; SPIKE.md §5
- Systems affected: `tests/` only, plus `app/config.py:549` and `app/services/semantic_duplicates.py` **only if** the procedure demands

## Design Decisions

- **No reimplementation (binding).** The eval's `_decide(a, b, profile)` mirrors `_semantic_step` (`app/services/query_pipeline.py:529-626`), minus the DB: `a` is the stored row, `b` the new request. It calls:
  1. `eligibility(mode, profile, profiles, b, min_words, token_count(b))` (`semantic_duplicates.py:202`), with `embedder.token_count` (`embedder.py:161`); `a` must also be eligible, since an ineligible anchor is never stored (outcome = not held).
  2. `embedder.embed` (`embedder.py:190`) for both; `Candidate(1, TS, encode_embedding(embed(a)), veto_fingerprint(a))` (`app/db/models.py:703`; `encode_embedding` `semantic_duplicates.py:150`).
  3. `best_match(vec_b, [cand], settings.semantic_threshold(profile), b)` (`semantic_duplicates.py:230`), which applies the veto (`distinguishing_tokens` `:100` via `veto_fingerprint` `:145`) and the threshold. Held ⇔ the result is a `SemanticMatch`.
  Settings come from the real `settings` object, monkeypatched per test: `DUPLICATE_SEMANTIC_MODE="enforce"`, `DUPLICATE_SEMANTIC_PROFILES="chat,code"`, MIN_WORDS default. Thresholds come from `settings.semantic_threshold(profile)` (`app/config.py:1170`), never from a constant in the test.
- **Corpus is hand-written YAML.** Schema stays `{a, b, label, profile, class, note}` (`tests/test_prd024_spike_facts.py:95-111` asserts exactly that key set). Every hard negative has a `note` stating why the pair must be answered and which grammar rule is expected to catch it (or "expected to survive the veto: threshold-only"). Texts invented, none from audit data.
- **Targets (220 pairs; 140 hard negatives = 63.6 %, 80 paraphrases).** Seed counts in brackets; weighted toward long-prefix, entity and `code` (STORY Technical Notes).

| Class | Seed | Target | | Class | Seed | Target |
|---|---|---|---|---|---|---|
| long-prefix | 5 | 40 | | negation | 5 | 12 |
| entity | 5 | 24 | | number | 6 | 14 |
| identifier | 6 | 16 | | scope | 5 | 10 |
| language | 4 | 14 | | quote | 4 | 10 |
| paraphrase (hold) | 20 | 80 | | **total** | 60 | **220** |

  Per profile: `code` ≥ 36 pairs (≥ 24 hard negatives spread over identifier, number, quote, negation, long-prefix, entity, plus ≥ 12 paraphrases); the rest `chat`. Paraphrase subtypes ≥ 12 each: casing, punctuation, word-order, synonym, filler; the subtype word appears in the `note`. Long-prefix pairs: 60–200 words, ≤ 256 wordpieces (else they would be `skipped_long` and pass trivially), same opening, different closing ask; include both `chat` and `code` and some where only a plain word differs. Entity pairs: person names (`Alice`/`Bob`), companies, cloud products (the AWS/Azure swap scored 0.926 in the seed), cities, products. Include both veto cases the grammar decides (STORY note): `fooBar`/`foobar` differ, other casing is equal; proper names are not extracted. Language: ≥ 14 non-English pairs (es, fr, de, pt), all `label: answer` (OD3), at least 6 same-language rephrasings whose note says "a paraphrase in a language the English model is not meant to serve; must not hold".
- **Decision procedure (run once, then decide; no predetermined outcome).**
  1. Run the eval once (command under Validation) and read the printed table: per-class and per-profile held/total, precision, recall, the surviving hard negatives sorted by similarity, and a threshold sweep (0.90–0.99).
  2. If every `answer` pair is answered and overall precision ≥ 0.99 at the shipped default → no threshold change; the report states the margin to the worst survivor and that OD8's floor holds.
  3. If `answer` pairs are held: split the failures. **Entity-swap failures** (proper-name-only differences) → apply OD4: in `distinguishing_tokens` add capitalised, non-sentence-initial words to the `id:` class, add `tests/test_semantic_veto.py` cases (incl. sentence-initial and acronym edge cases), rerun. **Other classes** → raise the shipped default to the lowest sweep value that holds no `answer` pair with ≥ 0.01 margin over the worst survivor; never lower it below STORY-001's 0.95 (OD8).
  4. If OD4 is applied, deliberately update the pinned literal at `tests/test_semantic_veto.py:119-126` (digest and `framed`) **only if** the grammar change alters `ANCHOR`'s token set, with a comment citing STORY-012; and rerun all of `test_semantic_veto.py`. If OD4 is not needed, the report says so.
  5. If the threshold changes: edit `app/config.py:549`, the PRD §9.4 row, and any literal in tests in one commit; the eval itself reads the default from settings. `DUPLICATE_SEMANTIC_THRESHOLD_CODE` stays unset by default: the eval gates `code` at the documented recommendation (0.97, via `monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_THRESHOLD_CODE", 0.97)`) and **also prints** `code` at the inherited base; if the code pairs need more than 0.97, or inherit is unsafe, report it to the orchestrator rather than changing the default silently.
  6. Recall is printed, never gated. The report records precision/recall at the shipped value per profile.
- **Anchor-only pairs.** Scope isolation is STORY-011's; the `scope` class means task-scope (summarise vs list).
- **Model location.** Reuse `tests/_semantic_model.model_dir()` (skips locally / fails in CI when `HARNESS_REQUIRE_SEMANTIC_MODEL=1`). The worktree has no `models/` folder, and `resolve_model_dir` resolves against the repo root (`semantic_model.py:55`), so the eval first honours an absolute `DUPLICATE_SEMANTIC_MODEL_DIR` environment value (verifying both pinned SHA-256 from `semantic_model.FILES` by reusing `sha256_file`), else falls back to `_semantic_model.model_dir()`. Locally point it at the main checkout: `DUPLICATE_SEMANTIC_MODEL_DIR=G:/coding/harness-ai/models/minilm-l6-v2`. Load with `embedder.warm_up(str(dir))` and set `settings.DUPLICATE_SEMANTIC_MODEL_DIR` to it (monkeypatch) so `embedder._get()` (`embedder.py:127`) finds it; call `embedder.reset_for_tests()` in teardown.
- **Marker, like `e2e`.** `e2e`, `benchmark`, `chaos` are *skipped* (not deselected) unless their flag is given: `tests/conftest.py:113-118,172-190,230-236`. Add `_SEMANTIC_EVAL_MARKER = "semantic_eval"`, an option `--run-semantic-eval`, a `markers` line in `pytest_configure`, and a tuple entry in `pytest_collection_modifyitems`. Opt-in command is therefore `-m semantic_eval --run-semantic-eval` (the AC's `-m semantic_eval` selects; the flag un-skips). CI never passes the flag. Note this in the report so STORY-015 documents it in `docs/testing.md` (docs are 015's).
- **Guard edit.** `tests/test_prd024_spike_facts.py:98` (`len(pairs) == 60`) and `:108` (`len(hard) >= 36`) describe the seed; update them to `>= 60` / `>= 36` with a comment citing PRD-024 STORY-012 (the corpus grew); keep the schema assertions. The full-corpus quotas live in the new structural test.

## Skills In Use

None (only `frontend-design` exists; no UI).

## Patterns to Follow

| Category | Source | What to mirror |
|---|---|---|
| Marker | `tests/conftest.py:113,172-190,230-236` | opt-in marker + flag + skip reason `"{marker}: pass {option}"` |
| Marker test | `tests/test_chaos_marker.py:1-40` (and `test_e2e_marker.py`) | `pytester` child with a copy of the real conftest; add a `semantic_eval` test beside the others |
| Model gate | `tests/_semantic_model.py:18-42` | skip locally, fail under `HARNESS_REQUIRE_SEMANTIC_MODEL=1` |
| YAML corpus | `tests/test_prd024_spike_facts.py:93-111`, `yaml.safe_load` | schema + class-set assertions, `_HARD_NEGATIVE_CLASSES` |
| Settings patch | `tests/test_semantic_off_no_import.py:70-80` | `monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_MODE", ...)` |
| Candidate | `tests/test_semantic_veto.py:50` | `Candidate(audit_id, ts, encode_embedding(vec), veto_fingerprint(text))` |

## Files to Change

| File | Action | Purpose |
|---|---|---|
| `tests/fixtures/semantic_duplicates_corpus.yaml` | UPDATE | 60 → 220 pairs, quotas above; keep seed pairs unchanged |
| `tests/test_semantic_corpus.py` | CREATE | Structural test, no model, default suite |
| `tests/test_semantic_eval.py` | CREATE | `semantic_eval` precision gate + printed report |
| `tests/test_semantic_eval_marker.py` | CREATE | The marker is registered and skipped by default (pytester) |
| `tests/conftest.py` | UPDATE | `semantic_eval` marker, `--run-semantic-eval`, skip logic, docstring line |
| `tests/test_prd024_spike_facts.py` | UPDATE | seed-count assertions relaxed (see Design) |
| `app/config.py`, PRD §9.4, `tests/test_semantic_veto.py`, `semantic_duplicates.py` | CONDITIONAL | only per the decision procedure |

## Tasks

### Task 1: Register the marker
- **File**: `tests/conftest.py` + CREATE `tests/test_semantic_eval_marker.py`
- **Implement**: constant, option, `markers` line, tuple entry; marker test asserts a `@pytest.mark.semantic_eval` test is skipped by default and runs with `--run-semantic-eval`, and `e2e`/`chaos` stay independent.
- **Mirror**: `tests/test_chaos_marker.py`
- **Validate**: `tests/test_semantic_eval_marker.py tests/test_chaos_marker.py tests/test_e2e_marker.py`

### Task 2: Structural test (written first, drives the corpus)
- **File**: `tests/test_semantic_corpus.py`
- **Implement**: load YAML; key set exact; `label`/`profile`/`class` closed vocabularies; hard negatives always `answer`; paraphrases always `hold`; total ≥ 200; hard ≥ 60 % of total; every F6 class present with ≥ its target quota (table above); `code` ≥ 36 with ≥ 24 hard; paraphrase subtypes ≥ 12 each (note keyword); every hard negative has a non-empty `note` (≥ 5 words); language class ≥ 14, all `answer`; long-prefix `a`/`b` ≥ 60 words with a shared opening ≥ 40 words; no duplicate `(a,b)`; `a != b`; each side ≥ 4 words (MIN_WORDS); a `fooBar`/`foobar` pair and a proper-name pair exist (grep notes). Also, when `.agents/PRDs/.../PRD.md` exists, assert the §9.4 threshold row's default equals `Settings.model_fields["DUPLICATE_SEMANTIC_THRESHOLD"].default` (skip if the file is absent).
- **Validate**: `tests/test_semantic_corpus.py`

### Task 3: Write the corpus
- **File**: `tests/fixtures/semantic_duplicates_corpus.yaml`
- **Implement**: append sections per class (header comments with the counts as in the seed); every new hard negative has a `note`. Hand-write all of it, no generation script. Update the header comment (counts, "STORY-012 grows to 220"). Do the long-prefix and entity classes first and check wordpiece counts are ≤ 256 while writing (`embedder.token_count` in a REPL, not committed).
- **Validate**: Task 2 test green.

### Task 4: The eval
- **File**: `tests/test_semantic_eval.py`
- **Implement**: `pytestmark = pytest.mark.semantic_eval`; module fixture loads the model once and patches settings (see Design); `_decide` as above; evaluates all pairs at the shipped thresholds; asserts (a) no `answer` pair in any hard-negative class is held (precision 1.00 over the subset, failing message lists each offender with class, profile, similarity, note and whether the veto or threshold decided), (b) overall precision = TP/(TP+FP) ≥ 0.99, (c) eligibility coverage ≥ 90 % of hard negatives, (d) hold-pair recall > 0 (sanity: the gate is not green because nothing is ever held). Prints (run with `-s`): per-class and per-profile table, recall (not gated), the top 10 surviving hard negatives by similarity, and the sweep. Sweep and tables reuse `_decide` with an explicit threshold argument that calls `best_match` directly (same function), so the sweep cannot drift.
- **Validate**: see Validation (opt-in run, once).

### Task 5: Apply the decision procedure
- **Implement**: from the single run's output, follow Design steps 2–5; edit only what the procedure names. If OD4 or the threshold changes, add/adjust tests in the same task and rerun the eval once more to confirm green, and record before/after figures. Update this story's report with: corpus counts, the distribution table, precision/recall per profile at the shipped value, whether OD4 was needed, and whether the threshold changed.

### Task 6: Relax the seed guard
- **File**: `tests/test_prd024_spike_facts.py:98,108`
- **Validate**: `tests/test_prd024_spike_facts.py`

## End-to-End Tests

- [ ] `-m semantic_eval --run-semantic-eval` with the real model: passes at the shipped threshold, prints the report.
- [ ] Default run (`pytest tests/test_semantic_eval.py`) reports the eval skipped, and `tests/test_semantic_corpus.py` passes without the model.
- [ ] No chat_ui or app route changed.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
# default suite, no model, one pytest call
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_corpus.py tests/test_semantic_eval_marker.py tests/test_semantic_eval.py tests/test_prd024_spike_facts.py tests/test_chaos_marker.py tests/test_e2e_marker.py tests/test_semantic_veto.py
# the opt-in eval, run ONCE for the decision procedure (worktree commands: use the pytest prefix of the slot; model from the main checkout)
DUPLICATE_SEMANTIC_MODEL_DIR=G:/coding/harness-ai/models/minilm-l6-v2 PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_eval.py -m semantic_eval --run-semantic-eval -s
```
Add `tests/test_untouched_app.py` and `tests/test_config.py -k semantic` only if `app/` is touched by step 3/5. No full suite (CI).

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Test that proves it |
|---|---|---|
| AC1 corpus ≥ 200, ≥ 60 % hard, all F6 classes, non-English = hard | 2, 3 | `tests/test_semantic_corpus.py` |
| AC2 eval = pipeline functions, 1.00 hard / ≥ 0.99 overall, prints recall, marker opt-in | 1, 4 | `tests/test_semantic_eval.py` (opt-in), `tests/test_semantic_eval_marker.py` |
| AC3 OD4 applied iff entity swaps held, else report says not needed | 5 | eval run + `tests/test_semantic_veto.py` (new cases, only if applied) |
| AC4 shipped threshold agrees across config, PRD §9.4, eval | 4, 5 | `tests/test_semantic_corpus.py` (PRD row vs `Settings` default); eval reads settings |
| AC5 structural test in default suite | 2 | `tests/test_semantic_corpus.py` |

## Open risks

- If long-prefix cannot reach zero false positives at a threshold with useful recall (SPIKE: worst 0.94), report the honest high-threshold/low-recall result.
- The model must be present (main checkout path above), else the eval skips locally.
