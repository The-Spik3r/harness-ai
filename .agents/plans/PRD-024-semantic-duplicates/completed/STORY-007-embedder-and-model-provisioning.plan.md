---
story: STORY-007
prd: PRD-024
slug: embedder-and-model-provisioning
title: "In-process embedder, model provisioning (Dockerfile, fetch script, CI) and the boot self-test"
type: NEW_CAPABILITY
complexity: large
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: In-process embedder, model provisioning and boot self-test

## Summary

Add three things and wire two boot hooks, with nothing in the pipeline (STORY-008).
(1) `app/services/semantic_model.py`: stdlib-only pins (URLs, both SHA-256s, file names, `MODEL_VERSION`, dim, default dir, hashing helper). (2) `app/services/embedder.py`: lock-guarded lazy singleton, imports `onnxruntime`/`tokenizers`/`numpy` only inside its loader; `warm_up`, `embed`, `token_count`, one `SemanticModelError`. (3) `scripts/fetch_semantic_model.py` + `Dockerfile` + CI cache/fetch/`HARNESS_REQUIRE_SEMANTIC_MODEL`. Hooks: `app/main.py` lifespan and `chat_ui/chat_ui/chat_ui.py` call `warm_up` only when mode != `off`.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-007-embedder-and-model-provisioning.md`
- PRD sections: section 4 (Embedding), 6.7, 8, F2, D1, D10, Risk 4; SPIKE.md sections 1, 2, 3, 7
- Systems: new services module x2, one script, Dockerfile, CI, `.dockerignore`, lifespan, chat UI import

## Design Decisions

- **Pins module** `semantic_model.py` (stdlib only): `MODEL_URL/SHA256`, `TOKENIZER_URL/SHA256`, `MODEL_FILE`, `TOKENIZER_FILE`, `MODEL_REVISION`, `MODEL_VERSION = "minilm-l6-v2@" + MODEL_SHA256[:12]`, `EMBEDDING_DIM=384`, `DEFAULT_MODEL_DIR="models/minilm-l6-v2"`, `sha256_file`, `resolve_model_dir(value)` (relative paths resolve against the repo root: the chat UI runs with cwd `chat_ui/`). Values from SPIKE.md section 2, cross-checked by a test. **Deviation from the brief**: no `MAX_WORDPIECES` here. `semantic_duplicates` pulls `app.db.models`, and the Dockerfile must COPY the pins and script before `COPY . .` (a 90 MB download must not rerun per code edit). `embedder.py` imports `MAX_WORDPIECES` from `semantic_duplicates` (still one source).
- **Off => no import (D10)**: `main.py` and `chat_ui.py` do `if settings.DUPLICATE_SEMANTIC_MODE != "off": from app.services import embedder; embedder.warm_up(settings.DUPLICATE_SEMANTIC_MODEL_DIR)` inline (a lifespan-local import; in `chat_ui.py` right after `init_db()` at module level, as the brief says, so a bad model stops the chat UI import like an unreachable DB does). Default mode is `off` in the Docker builder stage, so `reflex export` never loads it. In `main.py` the call goes after `chain_config.load()` and before `authz.check_bootstrap()` / `journal_drainer.start` (a refused boot leaks no journal).
- **Load + self-test**: `_load(model_dir)` under a `threading.Lock` (double-checked). Order: resolve dir; both files exist (`missing file`); `sha256_file` equals the pin (`hash mismatch`); `Tokenizer.from_file`, then **`no_truncation()` and `no_padding()` once at load** (the sentence-transformers `tokenizer.json` ships its own truncation/padding config: the implementer prints `tok.truncation`/`tok.padding` first and asserts both are off after); `InferenceSession(path, SessionOptions(intra_op_num_threads=1, inter_op_num_threads=1), providers=["CPUExecutionProvider"])`. `warm_up` then runs `_SELF_TEST`: a paraphrase pair >= `PARAPHRASE_MIN`, an unrelated pair <= `UNRELATED_MAX`. The implementer measures real scores and sets bounds with margin (SPIKE section 5 paraphrase min is 0.837, so pick a clearly high pair and a bound near 0.85; unrelated pair such as "how do I bake sourdough bread" / "what is the capital of Peru", bound about 0.35), recording the measured values in a comment.
- **One exception** `SemanticModelError(RuntimeError)`; message `DUPLICATE_SEMANTIC_MODEL_DIR=<path>: <check>: <detail>; run scripts/fetch_semantic_model.py`, `<check>` one of `missing file`, `hash mismatch`, `load failed` (library error; detail is the exception class name only, `from exc`), `self-test`. No text or vector in any message (T7). A failed load is never cached.
- **embed / token_count**: one shared `Tokenizer`, never mutated per call. `token_count(text)` = `len(tok.encode(text).ids)` **including `[CLS]`/`[SEP]`** (SPIKE section 3 counts that way; D8 skips when `> 256`), untruncated. `embed` encodes once and, if over `MAX_WORDPIECES`, slices `ids[:255] + ids[-1:]` (keeps the final `[SEP]`). Chosen over a second truncating tokenizer: one load, one encode, same result (test compares against a truncating instance built in the test). Inputs `input_ids`, `attention_mask` (ones), `token_type_ids` (zeros), int64 `[1, n]`; mean over the mask, L2-normalise (zero norm raises `ValueError`; the pipeline maps any inference exception to `semantic_outcome='error'`). Returns `array('f')` of 384; no byte format here (test: `len(encode_embedding(embed(x))) == 1536`).
- **Provisioning script**: stdlib `urllib.request` + `hashlib`; `--dir` (default `$DUPLICATE_SEMANTIC_MODEL_DIR`, else `DEFAULT_MODEL_DIR` resolved). It must not import `app.config` (required secrets) nor the `app` package: it loads `app/services/semantic_model.py` by path (`importlib.util.spec_from_file_location`). Per file: skip when present and hash matches; else stream to `<name>.part` while hashing, `os.replace` on match, delete `.part` and exit 1 on mismatch. `main(argv=None, opener=urllib.request.urlopen) -> int` so tests inject a fake opener.
- **Dockerfile** (final stage, after the spaCy `RUN`, before `COPY . .`): COPY `app/services/semantic_model.py` and `scripts/fetch_semantic_model.py` to the same paths, `RUN python scripts/fetch_semantic_model.py --dir /opt/models/minilm-l6-v2`, `ENV DUPLICATE_SEMANTIC_MODEL_DIR=/opt/models/minilm-l6-v2` (`/opt`, so a local `models/` copied by `COPY . .` cannot shadow it). Add `models/` to `.dockerignore` (absent today). Builder stage untouched.
- **CI** (`.github/workflows/ci.yml`): after "Install dependencies": `actions/cache@v4` (`path: models/minilm-l6-v2`, `key: semantic-model-${{ hashFiles('app/services/semantic_model.py') }}`), then step `Fetch semantic model` (`run: python scripts/fetch_semantic_model.py`, idempotent so a cache hit only re-verifies). In "Run tests" add `HARNESS_REQUIRE_SEMANTIC_MODEL: "1"` beside `HARNESS_REQUIRE_CADDY`. Do not put "Caddy" in either new step name (`test_caddy_pin.py:41` selects the install step by that substring).

## Skills In Use

None apply (`.agents/skills/` holds only `frontend-design`, UI visuals; no UI change).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Require flag | `tests/_caddy.py:23-44` | fail when `HARNESS_REQUIRE_*=="1"` else skip; read at call time |
| CI-flag test | `tests/test_caddy_pin.py:41-62` | step order, flag in "Run tests"; helper skip/fail test |
| Dockerfile text | `tests/test_dockerfile_healthcheck.py:28-45` | `_logical_lines()` |
| Lifespan / boot probes | `tests/test_main.py:153-182`, `tests/test_chat_ui_startup_guard.py:168` | `temp_db` + `TestClient`; subprocess probe |
| Boot comments | `chat_ui/chat_ui/chat_ui.py:58-63` | "same bypass" style |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/services/semantic_model.py` | CREATE | stdlib-only pins and helpers |
| `app/services/embedder.py` | CREATE | lazy loader, `warm_up`, `embed`, `token_count`, `SemanticModelError` |
| `scripts/fetch_semantic_model.py` | CREATE | download + verify |
| `tests/_semantic_model.py` | CREATE | `model_dir()` require/skip helper |
| `tests/test_semantic_model_pins.py` | CREATE | pins vs SPIKE.md, CI/Docker/gitignore/dockerignore text checks, fetch script (fake opener) |
| `tests/test_embedder.py` | CREATE | real-model tests + fake-session unit tests |
| `tests/test_semantic_off_no_import.py` | CREATE | fresh-interpreter off-mode census + lifespan/chat UI hook tests |
| `app/main.py` | UPDATE | gated `warm_up` in lifespan |
| `chat_ui/chat_ui/chat_ui.py` | UPDATE | gated `warm_up` after `init_db()` |
| `Dockerfile`, `.dockerignore`, `.github/workflows/ci.yml` | UPDATE | provisioning |
| `tests/test_prd024_spike_facts.py` | UPDATE | sanction `embedder.py` (below) |

## Tasks

### Task 1: Pins module
- **File**: `app/services/semantic_model.py` (CREATE). **Implement**: as in Design. Docstring cites PRD-024 F2, D10, SPIKE section 2. Frozen constants via `Final`.
- **Mirror**: `app/services/semantic_duplicates.py:21-34` (header, `Final`).
- **Validate**: `PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_model_pins.py`

### Task 2: Fetch script
- **File**: `scripts/fetch_semantic_model.py` (CREATE). Stdlib only; `argparse`; exit 0/1; prints one line per file (`ok`/`skipped`/`hash mismatch`), never the full URL query. Mirror arg style of `scripts/measure_usage_latency.py:1-10`. Run it once locally to fill `models/minilm-l6-v2/` (needed for Task 3 tests; the existing SPIKE copy may already be there, then it must print `skipped`).

### Task 3: Embedder
- **File**: `app/services/embedder.py` (CREATE). Module top imports only `array`, `threading`, `semantic_model`, `semantic_duplicates.MAX_WORDPIECES`; `onnxruntime`, `tokenizers`, `numpy` only inside `_load`/`embed`. Public: `SemanticModelError`, `warm_up(model_dir)`, `embed(text)`, `token_count(text)`, `MODEL_VERSION` (re-exported from `semantic_model`), `reset_for_tests()` (clears singleton). `embed`/`token_count` before `warm_up` lazily load from `settings.DUPLICATE_SEMANTIC_MODEL_DIR` (read inside the function, not at import: STORY-008 relies on it).
- **Validate**: `tests/test_embedder.py`.

### Task 4: Boot hooks
- `app/main.py:19-38` and `chat_ui/chat_ui/chat_ui.py:63`. Comment cites the same-bypass reasoning. Update `tests/test_prd024_spike_facts.py:44-59`: skip exactly `app/services/embedder.py` for `onnxruntime`/`tokenizers`/`numpy` (the file's own comment at line 51 reserves this), and add an assertion that embedder's imports of those names occur only inside a function body (`ast`: parent chain contains a `FunctionDef`), so "lazy" is enforced, not trusted. Comment cites PRD-024 D10 / STORY-007.

### Task 5: Dockerfile, `.dockerignore`, CI (see Design). Update nothing in `test_caddy_pin.py`; its checks must stay green.

### Task 6: Tests
- `tests/_semantic_model.py::model_dir()`: dir if both files exist with matching hashes, else `pytest.fail` under `HARNESS_REQUIRE_SEMANTIC_MODEL=="1"`, else `pytest.skip("semantic model missing: run python scripts/fetch_semantic_model.py")`; test both branches (as `test_caddy_pin.py:65-75`).
- `test_semantic_model_pins.py`: pins equal SPIKE.md section 2 text; `ci.yml` has the cache step keyed on `hashFiles('app/services/semantic_model.py')`, the fetch step before "Run tests", the flag `str(...)=="1"` in "Run tests"; Dockerfile (via `_logical_lines` style) runs the fetch in the final stage only, sets the ENV, and `.gitignore`/`.dockerignore` list `models/`; fetch script cases with a fake opener.
- `test_embedder.py`: real model (`model_dir()`): dim 384, unit norm, 1,536 bytes, deterministic, paraphrase > unrelated, truncation equals a truncating tokenizer, `token_count("hello") == 3`, 32-thread concurrent embeds equal serial, session thread options 1 (spy). Without the real model (tmp dirs): missing file, either file tampered, self-test bounds monkeypatched; each raises `SemanticModelError` naming `DUPLICATE_SEMANTIC_MODEL_DIR`, the path and the check; a failure does not poison the next `warm_up`.
- `test_semantic_off_no_import.py`: fresh interpreter (`sys.executable`, cwd repo, env as `test_chat_ui_startup_guard.py:168`), mode off, `TestClient(app)` as a context manager plus `GET /health`, print `sys.modules` hits for `onnxruntime`, `tokenizers`, `app.services.embedder`, assert none (orchestrator: do NOT assert on `numpy` at runtime -- the PII stack (spaCy/Presidio) already imports it; the static AST guard still forbids numpy imports under app/ outside embedder.py) (if the lifespan's `init_db` cannot run in the subprocess, follow the startup-guard env form and state it). In-process: mode `shadow` -> lifespan calls the monkeypatched `embedder.warm_up(settings.DUPLICATE_SEMANTIC_MODEL_DIR)` once; a raising `warm_up` stops startup; chat UI import (probe form) with mode shadow and a missing dir fails with the message.
- **Guard greps run, no hit expected**: `tests/` for `Dockerfile` (only `test_dockerfile_healthcheck.py`, `e2e/test_docker_smoke.py`, neither pins layers), `ci.yml` (only `test_caddy_pin.py`, ok), `lifespan` (`test_main.py`, runs with mode off), `requirements.txt` (`test_prd024_spike_facts.py:32`, untouched). No `scripts/` directory inventory exists. The one guard that collides is the spike-facts import census (Task 4): the design is not dodged, the sanctioned exception its own comment names is registered, with a laziness assertion.

## End-to-End Tests
- [ ] Real model `warm_up` passes. Off-mode fresh interpreter boot + request imports nothing. Fetch twice: second run downloads nothing; mismatch exits 1 leaving no file. Docker build not run (STORY-014 measures): text tests only.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_model_pins.py tests/test_embedder.py tests/test_semantic_off_no_import.py tests/test_prd024_spike_facts.py tests/test_caddy_pin.py tests/test_dockerfile_healthcheck.py tests/test_chat_ui_startup_guard.py tests/test_untouched_app.py
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_main.py -k lifespan
```

## Acceptance Criteria -> Tasks -> Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 embed/token_count/1,536 bytes/MODEL_VERSION | 1, 3 | `test_embedder.py::test_embed_is_unit_384_and_encodes_to_1536_bytes`, `::test_token_count_*`, `::test_truncation_keeps_final_sep` |
| AC2 off => no import | 3, 4 | `test_semantic_off_no_import.py::test_off_mode_boot_imports_neither_embedder_nor_onnxruntime`, `test_prd024_spike_facts.py::test_app_never_imports_onnxruntime_or_tokenizers` |
| AC3 boot load/hash/self-test, message names setting and path | 3, 4 | `test_embedder.py::test_missing_file_*`, `::test_hash_mismatch_*` (both files), `::test_self_test_failure_*`; `test_semantic_off_no_import.py::test_lifespan_calls_warm_up_when_on`, `::test_chat_ui_boot_stops_on_bad_model` |
| AC4 fetch script + Dockerfile | 1, 2, 5 | `test_semantic_model_pins.py::test_fetch_*` (idempotent, mismatch refused, no file left), `::test_dockerfile_runs_fetch_and_sets_model_dir` |
| AC5 CI cache + require flag | 5, 6 | `test_semantic_model_pins.py::test_ci_caches_fetches_and_requires_model`, `::test_helper_skips_or_fails_when_model_absent` |

## Risks
- `tokenizer.json` ships truncation 128: guarded by `no_truncation()` at load plus a >128-wordpiece real-model test.
- Relative default dir vs cwd: `resolve_model_dir`. A model bump changes `MODEL_SHA256` and forces a self-test re-measure.
