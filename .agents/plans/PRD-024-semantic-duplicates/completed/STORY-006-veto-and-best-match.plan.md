---
story: STORY-006
prd: PRD-024
slug: veto-and-best-match
title: "semantic_duplicates: eligibility, lexical veto and best match (pure)"
type: NEW_CAPABILITY
complexity: medium
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: semantic_duplicates (pure core)

## Summary

Create `app/services/semantic_duplicates.py`, a pure stdlib module: `distinguishing_tokens`, `veto_fingerprint`, the shared embedding codec, `eligibility` and `best_match`. Nothing is wired into the pipeline (STORY-008). Tests in `tests/test_semantic_veto.py` use a deterministic fake vector builder. The PII-isolation guard is extended to the new module.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-006-veto-and-best-match.md`
- PRD sections: 6.4, 6.5, 6.7, F3, F4, D7, D8, OD4
- Systems affected: new module + tests only

## Design Decisions

- **Imports (verified)**: stdlib only (`array`, `hashlib`, `json`, `math`, `re`, `sys`, `dataclasses`, `typing`). `app/db/models.py:1-2` imports only `dataclasses`/`typing`, so `from app.db.models import Candidate` is pure and allowed (use it for typing). Do NOT import `duplicate_checker`: it imports `app.db.database` and `audit_journal` (`duplicate_checker.py:6-8`), which are I/O. Replicate the `_sha256_json` framing from `duplicate_checker.py:68-70` exactly (`json.dumps(value, ensure_ascii=False, separators=(",", ":"))`, UTF-8, SHA-256 hexdigest) as a private `_sha256_json` and say so in its comment. Not numpy (not a declared dependency).
- **Guard words**: `test_duplicate_checker_has_no_redaction_dependency` (`tests/test_pii_dedup_isolation.py:231`) rejects the substrings `pii`, `redact`, `presidio` in the lowercased module source, comments included. Never write them; grep before finishing.
- **Codec**: `encode_embedding(vec: Sequence[float]) -> bytes` = `array('f', vec)`, `byteswap()` if `sys.byteorder == "big"`, `.tobytes()` (float32 LE). `decode_embedding(blob: bytes) -> Sequence[float]` = `array('f')`, `frombytes`, byteswap if big. `len(blob) % 4 != 0` raises `ValueError("embedding blob length N is not a multiple of 4")` (no values in the message). Dimension is NOT hard-coded. It does not normalise (the embedder L2-normalises at write time, PRD F2/6.3).
- **Length mismatch (decision: skip, not raise)**: in `best_match`, a candidate whose decoded length differs from `len(vec)` is skipped (it "cannot match"), and a candidate blob that fails to decode (`ValueError`) is skipped likewise. Why: `model_version` is part of the scope key (D3), so a mismatch means a corrupt or foreign row; raising would turn one bad row into a fail-closed hold for the user (a harm per T3) and the function stays total. Skipped candidates count nothing: if all are skipped the result is `no_candidates` (document: "no usable candidates"). Pin both in tests.
- **Cosine**: dot product of the two vectors (callers pass L2-normalised vectors; document it, do not renormalise). Compare `sim >= threshold` on the **unrounded** value; round only for the returned/stored value (`round(sim, 4)`). Corner case to test: unrounded 0.94996 with threshold 0.95 is a miss though it rounds to 0.95 (reported similarity 0.95 in the miss, which is fine: state it).
- **`best_match(vec, candidates, threshold, anchor_text)`** per F4: compute `veto_fingerprint(anchor_text)` once; drop unusable candidates (below); empty -> `SemanticMiss("no_candidates")`. Survivors = `veto_hash == anchor_hash`. Best survivor by max similarity, tie -> earliest `timestamp` (fixed-width `%Y-%m-%dT%H:%M:%SZ` strings sort as time), then lowest `audit_id`. Best `>= threshold` -> `SemanticMatch(audit_id, timestamp, round(sim, 4))`. Else `vetoed` iff the best vetoed candidate has `sim >= threshold` (same tie rule), carrying its id/similarity (reading of the orchestrator's "a vetoed candidate did [reach the threshold]"; flagged). Else `below` carrying the best survivor's id/similarity; if there are no survivors, the best vetoed candidate's, so the column still holds a number. `audit_id`/`similarity` are `None` only for `no_candidates` and the `skipped_*` words.
- **Vocabulary**: module constant `SEMANTIC_REASONS: Final = ("vetoed","below","no_candidates","skipped_short","skipped_long","skipped_profile")`, a closed tuple; `SemanticMiss.__post_init__` raises `ValueError` for any other reason (message names the allowed set). Frozen dataclasses `SemanticMatch(audit_id:int, timestamp:str, similarity:float)`, `SemanticMiss(reason:str, audit_id:Optional[int]=None, similarity:Optional[float]=None)`. STORY-008 adds `blocked`/`shadow`/`error` itself; they are not this module's.
- **`eligibility(mode, profile, profiles, anchor_text, min_words, token_count) -> Optional[str]`**: returns `None` when eligible, else one of `skipped_profile` / `skipped_short` / `skipped_long`. Order profile -> short -> long. `mode == "off"` returns `None` as well (the function does not read the mode to decide; `mode` is accepted for the story's signature and the module has no way to emit a new word). Document: "the pipeline never calls this with mode off (D10); if it does, it returns None and callers must gate on mode first". Do not add an `off` word. Test that off is not special (returns the same as other modes). Words = `len(anchor_text.split())` (whitespace split, `str.split()` with no args). Short: `words < min_words`. Long: `token_count > MAX_WORDPIECES` with `MAX_WORDPIECES: Final = 256  # PRD-024 D8: the model window`. `profiles` is any container supporting `in` (the pipeline passes the config's frozenset); `token_count` is an `int` computed by the embedder (STORY-007), not here. Booleans/negatives not special-cased.
- **`distinguishing_tokens(text) -> frozenset[str]`**: each token is a string namespaced by class so classes cannot collide: `id:`, `num:`, `q:`, `url:`, `neg:`. All regexes and the negation set are module constants (`_IDENT_RE`, `_NUM_RE`, `_QUOTE_RE`, `_URL_RE`, `_EMAIL_RE`, `_BACKTICK_RE`, `_NEGATIONS`). Extraction (casefold everything; equal under case, punctuation, filler, word order):
  - Backtick spans first (`` `x` `` -> `id:x` casefolded, inner text stripped); remove them (and quoted spans, URLs, e-mails) from the remaining text so they are not double-counted as words.
  - URLs (`https?://\S+`, `www.`), e-mails, stripped of trailing `.,;:!?)"'`; casefolded.
  - Quoted `"..."` and `'...'` contents casefolded, whitespace-collapsed. Only treat `'` as a quote when it is not inside a word (so `don't` and `it's` are not quotes): require a non-word char (or start) before the opening quote and a non-word (or end) after the closing one.
  - Identifier-shaped words (split on whitespace, strip surrounding punctuation `,;:!?"'()[]{}` but keep `()` suffix of calls): contain `_`, `.` between alphanumerics (`a.b`, not a sentence-final period), `::`, `/`, trailing `()`, or an inner capital (`[a-z][A-Z]`, i.e. `fooBar`). Casefold or keep case? Identifier case matters in code but the story says casing changes produce equal sets: casefold. Document that `fooBar` vs `foobar` are equal by design.
  - Numbers: digit runs after removing thousands commas (`1,000` -> `1000`), `Q3` -> `3`, `#123` -> `123`, `v2` -> `2`, decimals kept as `3.5`. Use `(?<![\w.])\d[\d,]*(?:\.\d+)?` after the comma normalisation `(?<=\d),(?=\d{3}\b)`.
  - Negations: `_NEGATIONS` frozenset presence set (`not no never none cannot without stop disable remove delete avoid` plus the contractions `don't doesn't isn't won't can't shouldn't aren't wasn't`), normalising `\u2019` to `'`; plus a hyphen prefix rule `un-x`/`non-x` (PRD `un-`). No bare `un` prefix rule (it would flag `understand`, `until`). Emit `neg:<word>`. Keep it short: precision over recall.
  - Proper names are NOT extracted (OD4: a documented known gap, measured by STORY-012 (corpus); write that in the docstring, nothing more).
- **`veto_fingerprint(text) -> str`** = `_sha256_json(sorted(distinguishing_tokens(text)))`. Stored format in `dedup_embeddings.veto_hash`: pin in a test with a literal expected hash for one fixed text (compute it once after implementing, paste the literal and also the literal JSON `["id:foo()","num:3"]`-style frame so a reader can recompute). Do not hash a version in (the story fixes the framing); docstring notes a grammar change orphans stored hashes, harmless within the 24 h window.

## Skills In Use

None apply (`.agents/skills/` holds only `frontend-design`; no UI).

## Patterns to Follow

`action_policy.py:80-88` (pure core, frozen dataclasses, `Final`); `duplicate_checker.py:68-70` (`_sha256_json`); `models.py:699-712` (`Candidate` docstring style); `tests/test_pii_dedup_isolation.py:231-237` (guard); `tests/test_dedup_key.py:1-30` (test header).

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/services/semantic_duplicates.py` | CREATE | the pure module |
| `tests/test_semantic_veto.py` | CREATE | all behaviour, codec, perf, purity |
| `tests/test_pii_dedup_isolation.py` | UPDATE | extend `test_duplicate_checker_has_no_redaction_dependency` (keep the name; append the same three assertions for `semantic_duplicates`, with a comment citing PRD-024 STORY-006) and import the module at the top |

## Tasks

1. **Create the module** per Design Decisions: constants, codec, `distinguishing_tokens`, `veto_fingerprint`, dataclasses, `eligibility`, `best_match`. Module docstring cites PRD-024 6.4/F3/F4/D7/D8 and says "pure: no settings, I/O or clock; callers pass values in". Validate: `.venv/Scripts/python -c "import app.services.semantic_duplicates"` and grep the file for `pii|redact|presidio` (must be empty).
2. **Create `tests/test_semantic_veto.py`** (env defaults not needed; pure). Contents:
   - Veto: parametrised differing pairs for every AC1 class give different sets; casing/punctuation/filler/word-order pairs and `1,000`/`1000` give equal ones; `don't` is not a quote; a sentence-final period is not an identifier; empty text -> `frozenset()`.
   - Fingerprint: equal for equal sets, different otherwise, 64 hex chars, and the pinned literal for one fixed text (+ an independent recomputation in the test via `hashlib`/`json` of the sorted list).
   - Codec: round-trip, 4-byte LE layout (`encode_embedding([1.0]) == b"\x00\x00\x80?"`), non-multiple-of-4 raises, dim not fixed (3 and 384).
   - `best_match`: match above threshold, exact-equal-to-threshold is a match, unrounded threshold corner, tie -> earliest timestamp (then lowest audit_id), veto drops the best candidate and the next survivor wins, `vetoed` miss carries the vetoed id/similarity, `below` carries best similarity, `no_candidates`, wrong-dimension and corrupt-blob candidates skipped, rounding to 4 places, `SemanticMiss` rejects an unknown reason, `SEMANTIC_REASONS` equals the PRD 6.5 words (literal tuple), results are frozen.
   - Fake vectors: `_unit(*components)` pads to 384 dims and L2-normalises; `_with_cos(c)` = `[c, sqrt(1-c*c)]` so thresholds are exact. Candidates: `Candidate(id, ts, encode_embedding(v), veto_fingerprint(text))`.
   - Eligibility: order profile before short before long (an anchor failing all three returns `skipped_profile`; short+long returns `skipped_short`), `token_count == 256` eligible and `257` long, exactly `min_words` words eligible, whitespace-split counting (`"a  b\tc\nd"` is 4), eligible returns `None`, `mode="off"` returns the same as `"shadow"`.
   - Performance: 200 candidates x 384 dims `best_match` under 0.5 s (`time.perf_counter`, generous; comment that it is a regression bound, not a benchmark).
   - Purity: module source has none of `import numpy|onnxruntime|tokenizers|sqlite|libsql|logging|requests|time|datetime|os|app.config|app.db.database|pii|redact|presidio`; `vars(module)` has no `numpy`; and a subprocess-free check that importing it does not add `numpy`/`onnxruntime` to `sys.modules` (compare before/after only for modules not already loaded by the test session: assert `"onnxruntime" not in sys.modules` after import).
3. **Update the guard** in `tests/test_pii_dedup_isolation.py:231` (see Files). Keep the name; extend in place.
4. Run validation.

## End-to-End Tests

None: not wired until STORY-008.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_veto.py tests/test_pii_dedup_isolation.py::test_duplicate_checker_has_no_redaction_dependency tests/test_untouched_app.py
```
`test_untouched_app.py` is run because a new file lands under `app/`. No existing test function is renamed or removed, so no `_DELIBERATELY_SUPERSEDED_TESTS` entry. If `tests/` has an inventory of `app/services/*.py` modules, grep for `action_policy` in `tests/` to see whether a new service file must be registered, and run the hits.

## Acceptance Criteria -> Tasks -> Tests

| AC | Task | Test |
|----|------|------|
| AC1 token classes differ / noise equal | 1, 2 | `test_semantic_veto.py::test_distinguishing_tokens_*` |
| AC2 best match, veto first, tie -> earliest | 1, 2 | `test_best_match_*` (match, tie, veto drops best) |
| AC3 vetoed / below / no_candidates, 4 places | 1, 2 | `test_best_match_vetoed_*`, `_below_*`, `_no_candidates`, `_rounds_to_four_places` |
| AC4 eligibility | 1, 2 | `test_eligibility_*` |
| AC5 purity / guard | 1, 2, 3 | `test_duplicate_checker_has_no_redaction_dependency`, `test_semantic_duplicates_is_pure` |
| Orchestrator: fingerprint pinned, perf bound | 2 | `test_veto_fingerprint_pinned_literal`, `test_best_match_200x384_is_fast` |

## Risks

- The token grammar is a stored format (`veto_hash`); the pinned literal makes a change loud. Negation list and identifier heuristics are judgement calls that the STORY-012 corpus measures.
- `vetoed` semantics: see best_match bullet (flag to the orchestrator).
