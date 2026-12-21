---
story: STORY-015
prd: PRD-024
slug: docs-and-roadmap
title: "Docs: Semantic matching subsection, deployment notes, .env.example, roadmap and README"
type: ENHANCEMENT
complexity: small
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: Docs for semantic duplicate detection

## Summary

Docs only (+ `.env.example`, PRD status, index, one small docs test). Publish the feature where operators already look, with the measured costs stated plainly: shipped threshold **0.98**, recall 0.4625 (chat 0.361), and the step-4b p95 **miss at 200 candidates**. Every figure is copied from the STORY-012 / STORY-014 reports; no number is invented. No `app/` change.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-015-docs-and-roadmap.md`
- PRD sections used: §4 (Documentation), §6.2 (three populations), §6.5 (audit table), §9.2 (T1, T3, T6, T7), §9.4, §10, §11
- Systems affected: `docs/*`, `README.md`, `.env.example`, PRD frontmatter

## Design Decisions

- Threshold 0.98 everywhere; `DUPLICATE_SEMANTIC_THRESHOLD_CODE` unset, so `code` inherits 0.98 (the old "0.97 for code" is gone from the docs; SPIKE.md and STORY-003 stay as history). Say recall is low and is a real cost.
- Latency: p95 within 30 ms at 0 and 10 candidates (8.21 / 9.01 ms), **not** at the default cap of 200 (32.88 ms; 36.74 ms on a repeat run). Cost is the lookup (~21 ms p50) and pure-Python dot products (~5.5 ms), inference ~5 ms. Label: Windows 11, Ryzen 7 5700X3D, Python 3.12.10, onnxruntime 1.32.0, local libSQL dev server, 50 runs; "not the Linux container's". No setting changed. Levers: lower `DUPLICATE_SEMANTIC_MAX_CANDIDATES` (~100) or vectorise `best_match` (roadmap). OD5/int8 not recommended.
- Image: about +210 MB uncompressed (pip layer +119 MB, model +90.9 MB), +124.6 MB by `docker image inspect` (665,326,415 -> 789,907,351 B).
- `below` rows carry `semantic_match_id`/`semantic_similarity` (orchestrator override of PRD 6.5's table): the docs table names them.
- PRD-024 `status: done`, set by the implementer in the last step.

## Skills In Use

None apply (`.agents/skills/` holds only `frontend-design`; `skills: []` in the story).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Feature section | `docs/features.md:187-222` (*Usage limits*) | bold-lead paragraphs, a "What it costs" paragraph with measured p50/p95, the script and command, host caveat |
| Subsection placement | `docs/features.md:9-34` (*Duplicate detection scope*) | add `#### Semantic matching` before `### Multi-turn context` (line 36); `test_mcp_docs._section` splits on the next `### `, so keep it `####` |
| Settings test | `tests/test_mcp_docs.py:67-90` | `.env.example` line + `docs/configuration.md` row (`\| \`NAME\` \| No \| \`default\` \| ...`) per setting, default equals the field default |
| .env.example | `.env.example:184-205` (usage limits) | group heading comment, then comment line(s) immediately above each `NAME=` (the repo's tests use `(?m)^#.+\n{var}=`) |
| Deployment | `docs/deployment.md:97-102` (script in a fenced block) | operations section with a command block |
| Testing | `docs/testing.md:21-36` | opt-in marker listing (`-m e2e --run-e2e`) |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `docs/features.md` | UPDATE | `#### Semantic matching` under *Duplicate detection scope* (insert before line 36) |
| `docs/deployment.md` | UPDATE | new `### Semantic duplicate tier` (after `### Provider outages`, line ~131): image, CPU, model dir, fetch script, retention, shadow report |
| `.env.example` | UPDATE | seven settings, a new group after `BREAK_GLASS_INGRESSES` (line ~207), in `Settings` field order (`app/config.py:547-553`) |
| `docs/configuration.md` | UPDATE | seven rows (the file already lists every setting; `test_mcp_docs` shows the convention) |
| `docs/roadmap.md` | UPDATE | line 43 out of *Planned*; tick in *Shipped*; new items for the 200-candidate latency levers |
| `README.md` | UPDATE | line 418 *Planned* sentence; *Shipped* list (line 414); *Duplicate blocking* row (line 166); one clause in the line-62 flow |
| `docs/testing.md` | UPDATE | eval command in the opt-in block (`docs/testing.md:21-27`) |
| `docs/api.md` | UPDATE | `POST /query` — blocked (semantic similarity) after line 80, `/v1` table row after `docs/api.md:562` |
| `tests/test_semantic_docs.py` | CREATE | small docs pin (below) |
| `.agents/PRDs/PRD-024-semantic-duplicates/PRD.md` | UPDATE | `status: done`, `updated: 2026-12-19` |

## Tasks

### Task 1: `.env.example` + `docs/configuration.md`
- **Implement**: group `# Semantic duplicate tier (PRD-024)` with, in order, `DUPLICATE_SEMANTIC_MODE=off` (off|shadow|enforce; off is today), `_PROFILES=chat` (comma list of pattern profiles; code excluded by default), `_THRESHOLD=0.98` (cosine, (0,1]; 0.98 = precision 1.00 on the 225-pair corpus, recall 0.46; lowering it admits false holds), `# DUPLICATE_SEMANTIC_THRESHOLD_CODE=0.98` (**commented**: the field is `Optional[float]=None` and an empty value does not parse as a float; note unset inherits the base), `_MAX_CANDIDATES=200`, `_MIN_WORDS=4`, `_MODEL_DIR=models/minilm-l6-v2` (image sets `/opt/models/minilm-l6-v2`; `python scripts/fetch_semantic_model.py` fills it). One comment line directly above each.
- Add the seven rows to the `docs/configuration.md` table, the default cell exactly `` `0.98` `` / `` `off` `` etc.; unset THRESHOLD_CODE uses `—` (the `test_mcp_docs` empty-default form).
- **Validate**: `PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_config.py tests/test_mcp_docs.py tests/test_semantic_docs.py`

### Task 2: `docs/features.md` *Semantic matching*
Cover, as short bold-lead paragraphs: modes and rollout off -> shadow -> enforce (off = today: no model loaded, no embedding, columns NULL); what it compares (anchor, inside an exact context: same user, same prefix hash, model, 24 h, same prior-query predicates; exact tier runs first and is unchanged); the three populations (PRD 6.2) and that a follow-up after an answer is never compared; the veto (identifiers, numbers, quoted strings, paths/URLs, negation markers: any difference means no match, `vetoed` rows kept for the report); `code` profile excluded by default and why (T3), eligibility skips (`skipped_short` under 4 words, `skipped_long` over 256 wordpieces, `skipped_profile`); **what it is not** (T1: not a defence against a determined caller; appending a sentence, changing a number, another language; the bound stays the usage limits); the audit table incl. `below` (PRD 6.5, plus `no_candidates`, `error`); the response shapes (`/query` body with `"match": "semantic"`, reason `Similar query within 24 hours`, `/v1` 400 `semantic_duplicate_request`; similarity and matched id never in a response or `GET /audit`; `/stats` `blocked_duplicates` includes semantic holds in enforce); embeddings stored (T6/T7: raw text embedded in process, never sent anywhere, separate table, never in an API or log, kept up to 25 h by `_DEDUP_EMBEDDING_RETENTION` at `app/db/database.py:1787`, pruned at the same user's next insert and at `init_db()`, purged when `off`); the shadow report; **What it costs / how well it works**: the 0.98 sweep table (below), the recall cost and the latency miss, in the style of `docs/features.md:222`. Link the PRD at the end.

Sweep table (STORY-012 report, both profiles at the same threshold, 80 paraphrases, 145 hard negatives):

| Threshold | Held paraphrases (TP) | False holds (FP) | Recall |
|---|---|---|---|
| 0.95 | 61 | 3 | 0.763 |
| 0.96 | 57 | 2 | 0.713 (57/80; computed, the report lists only 57/2) |
| 0.97 | 48 | 0 | 0.600 |
| **0.98 (shipped)** | 37 | 0 | 0.4625 |
| 0.99 | 24 | 0 | 0.300 |

At 0.98: chat precision 1.00 / recall 0.361; code precision 1.00 / recall 0.789; 0 of 145 hard negatives held. Say the 0.96 recall is derived (57/80) or drop that row's recall; do not publish a figure the report lacks.

### Task 3: `docs/deployment.md`
New section (after line ~143's neighbours, before `### What a database outage does` is fine): image delta; CPU (one intra-op thread per inference, `app/services/embedder.py:97`; inference ~5 ms, parallelism comes from the pipeline workers); baked model at `/opt/models/minilm-l6-v2` via `Dockerfile:73`, `DUPLICATE_SEMANTIC_MODEL_DIR`; non-Docker: `python scripts/fetch_semantic_model.py` (git-ignored `models/`); a model that cannot load or fails the self-test stops the boot when mode != off; retention; the shadow report `python scripts/semantic_shadow_report.py [--since --until --threshold --csv --out]` (flags from the script docstring `scripts/semantic_shadow_report.py:8-12`; one line per request, `blocked` and `below` rows not listed, previews are the stored redacted text) and `scripts/measure_semantic_latency.py`.

### Task 4: `docs/testing.md`
Add to the opt-in block: `pytest tests/test_semantic_eval.py -m semantic_eval -s` (or `--run-semantic-eval`), needing the model (`python scripts/fetch_semantic_model.py`); skipped by default; asserts hard negatives 0 held and precision >= 0.99.

### Task 5: `docs/api.md`, `docs/roadmap.md`, `README.md`
- api.md: semantic hold body from PRD §10 and the `/v1` error row/body (`semantic_duplicate_request`, `x-should-retry: false`).
- roadmap.md: remove the Planned line (43), add a `[x]` Shipped entry (opt-in, off by default, 0.98, recall cost, link to features); add a Planned item for the 200-candidate p95 miss (lower cap or vectorise `best_match`).
- README.md: line 418 -> shipped wording, no "draft"; add to the Shipped sentence; *Duplicate blocking* row: exact-match by default, optional semantic tier (shadow/enforce).
- Grep afterwards: `grep -rn "PRD-024.*draft\|draft with no stories" README.md docs` must be empty.

### Task 6: `tests/test_semantic_docs.py` (CREATE)
Mirror `tests/test_mcp_docs.py:67-90`: for each of the seven names assert it is a `Settings` field, has an `.env.example` assignment (commented allowed for THRESHOLD_CODE), one `docs/configuration.md` row whose default equals the field default; assert `docs/roadmap.md` and `README.md` contain no "draft" next to PRD-024 and `docs/testing.md` names `semantic_eval`; assert `docs/features.md` names `0.98` and `semantic_duplicate_request`.

### Task 7: PRD status and index
Set PRD.md `status: done`, `updated: 2026-12-19`; the story's own frontmatter is the implementer's close-out. Then `PYTHONIOENCODING=utf-8 .venv/Scripts/python .agents/scripts/gen_index.py PRD-024` (`errors: none`).

## End-to-End Tests

- [ ] None needed (docs). The settings/docs tests below stand in; read the rendered markdown tables once for pipes and anchors (`features.md#semantic-matching`, `deployment.md#semantic-duplicate-tier`).

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_docs.py tests/test_mcp_docs.py tests/test_providers_docs.py tests/test_config.py -k "docs or env_example or semantic or documented or rule_counts or readme or roadmap"
```

Docs-checking tests found in `tests/`: `tests/test_mcp_docs.py` (FEATURES/ROADMAP/CONFIGURATION/API/README, rule counts, `.env.example` names), `tests/test_providers_docs.py`, and the `.env.example` tests in `tests/test_config.py` (comment-above-var, field order, defaults; semantic vars have none yet). Run all four files whole if the `-k` selection looks thin; `test_config.py` is large, so keep `-k`. `tests/test_untouched_app.py` is not needed (no `app/` change). Full suite: GitHub CI.

## Acceptance Criteria -> Tasks -> Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 features subsection | 2 | `tests/test_semantic_docs.py` (0.98, code name present); read-through |
| AC2 deployment notes | 3 | read-through (figures grepped against the two reports) |
| AC3 `.env.example` seven settings | 1 | `tests/test_semantic_docs.py::<env + configuration rows>`; `tests/test_config.py` env tests stay green |
| AC4 roadmap + README, no "draft" | 5 | `tests/test_semantic_docs.py::<no draft>` + the grep above |
| AC5 PRD `done`, docs tests pass | 7 | index `errors: none`; the validation command above |

## Risks

- Do not state a recall for 0.96 the report lacks (see Task 2). Do not call the 30 ms target met at 200 candidates.
- `.env.example`: an empty `DUPLICATE_SEMANTIC_THRESHOLD_CODE=` would break float parsing; keep it commented.
- Tables with `|` in cells (e.g. `off|shadow|enforce`) must be escaped or kept out of table cells.
