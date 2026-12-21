---
story: STORY-003
prd: PRD-024
slug: semantic-settings
title: "Semantic duplicate settings and their validators"
type: NEW_CAPABILITY
complexity: small
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: Semantic duplicate settings and their validators

## Summary

Add seven `DUPLICATE_SEMANTIC_*` fields to `Settings`, field/model validators in the existing style, two pure helpers (`semantic_profiles`, `semantic_threshold`), and the pattern-profile membership check, which cannot live in `config.py` (see Design). Off changes nothing: no existing test is edited.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-003-semantic-settings.md`
- PRD sections used: 4 (Settings), 9.4, D6, D7, D8, D9, D10
- Systems affected: `app/config.py`, `app/services/pattern_config.py`

## Design Decisions

- **DEVIATION (code makes the brief impossible): `config.py` cannot check profile membership.** `_validate_pattern_profile_default` (`app/config.py:698-720`) only checks non-empty; its docstring says membership "is not ours". The real check is `pattern_config._check_default_profile` (`app/services/pattern_config.py:533-546`), called from `load()` on both paths (`:587` built-in, `:611` file), because profiles come from `PATTERNS_FILE`. `pattern_config` imports `settings` (`:43`), so `config` cannot import it (cycle). So the membership rule goes into `pattern_config`, raising `PatternConfigError` at boot (not `ValueError`). Profile names are compared exact-case (`name not in profiles`, `:289`, `:542`), so **no casefold**.
- Names (binding for STORY-008): `settings.semantic_profiles -> frozenset[str]` (a `@property`, same shape as `break_glass_ingresses`, `app/config.py:1100`; pydantic-settings had no trouble with properties here) and `settings.semantic_threshold(profile: str) -> float` (a plain method, takes an argument). Both pure.
- Fields (exact): `DUPLICATE_SEMANTIC_MODE: Literal["off","shadow","enforce"]="off"`, `_PROFILES: str="chat"`, `_THRESHOLD: float=0.95`, `_THRESHOLD_CODE: Optional[float]=None`, `_MAX_CANDIDATES: int=200`, `_MIN_WORDS: int=4`, `_MODEL_DIR: str="models/minilm-l6-v2"`. Needs `Literal` added to the `typing` import (`app/config.py:3`).
- Mode: keep `Literal` (pydantic names the field and the accepted values). If its message lacks an example, switch to `str` plus a validator in the `OPENROUTER_BASE_URL` style (`app/config.py:636-678`) and say so; the test asserts the field name and `off|shadow|enforce` appear in the message.
- Thresholds: reject unless `0 < value <= 1` (written so NaN fails, as `:793-800` does). `THRESHOLD_CODE` validator passes `None` through (`:611-621` shape). `MAX_CANDIDATES`/`MIN_WORDS`: add both to the `_validate_positive_limit` field list (`:680-696`) and to `_POSITIVE_LIMIT_DESCRIPTIONS` (`:29`): one place, message already names variable, "at least 1", and the description (give each description an `e.g. DUPLICATE_SEMANTIC_MIN_WORDS=4` example, as `ACTION_MAX_ARGUMENT_CHARACTERS` does at `:38-43`).
- Profile string: `_validate_duplicate_semantic_profiles` is a **model validator** (needs MODE): `semantic_profiles` empty and `MODE != "off"` -> `ValueError` naming `DUPLICATE_SEMANTIC_PROFILES`, the rule, `Example: DUPLICATE_SEMANTIC_PROFILES=chat`. With mode off an empty string is accepted (D10). Parse with `_split_comma_list` (`:115`); dedup via frozenset.
- `semantic_threshold(profile)`: `THRESHOLD_CODE if profile == "code" and THRESHOLD_CODE is not None else THRESHOLD` (`"code"` is a literal profile name, as in `pattern_config.py:283`).
- Membership check, `pattern_config.py`: new `_check_semantic_profiles(profiles, source)` next to `_check_default_profile`; **skipped when `settings.DUPLICATE_SEMANTIC_MODE == "off"`** (off reads nothing new, D10); else every entry of `settings.semantic_profiles` must be in `profiles`, else `PatternConfigError` naming `DUPLICATE_SEMANTIC_PROFILES`, the entry, and `_allowed(profiles)`. Called right after each `_check_default_profile` (`:587`, `:611`), before `_policy` is rebound.
- `MODEL_DIR` is not checked for existence here (STORY-007's self-test does). Settings never imports the embedder.

## Skills In Use

None apply (`.agents/skills/` only holds `frontend-design`).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Field block + comment citing PRD | `app/config.py:446-465` (STREAMING / MCP blocks) | one comment block above the fields, cite PRD-024 and decisions, say who reads them |
| Optional float validator | `app/config.py:611-621` | `None` allowed, message with `Example:` |
| Range incl. NaN | `app/config.py:748-758` | `not (0 < v <= 1)` |
| Model validator over two fields | `app/config.py:1066-1082` | message names both settings, PRD ref |
| Parsed-set property | `app/config.py:1100-1102` | `frozenset(_split_comma_list(...))` |
| Membership check | `app/services/pattern_config.py:533-546` | sibling function, `_allowed(...)` in message |
| Tests, config | `tests/test_config.py:1718-1767` | `_settings(DATABASE_URL=_LOCAL_URL, X=v)`, assert var name, `got {value}`, `Example` in message, accept bounds |
| Tests, pattern_config | `tests/test_pattern_config.py:72-95` | autouse fixture pins `settings.PATTERN_PROFILE_DEFAULT`; `_write(tmp_path, text)` + `_VALID_FILE` |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/config.py` | UPDATE | `Literal` import, 7 fields + comment block (after `MCP_*` block, before `V1_TOOLS_ENABLED` `:467`, or after `READY_DB_TIMEOUT_SECONDS` `:529`), validators, `semantic_profiles`, `semantic_threshold` |
| `app/services/pattern_config.py` | UPDATE | `_check_semantic_profiles` + two call sites |
| `tests/test_config.py` | UPDATE (append a PRD-024 block) | defaults, validators, helpers |
| `tests/test_pattern_config.py` | UPDATE (append) | membership check, off skips it |

No census test lists every setting (grep of `tests/` for `model_fields` found only per-group checks), so nothing is registered. `.env.example` and docs are STORY-014/015's: do not touch.

## Tasks

### Task 1: Fields and helpers in `app/config.py`
- **Implement**: the fields, comment block, `Literal` import, `_MAX_CANDIDATES`/`_MIN_WORDS` in the positive-limit list and descriptions dict, threshold field validators, the profiles model validator, the two helpers (see Design).
- **Mirror**: patterns table above.
- **Validate**: `.venv/Scripts/python -c "from app.config import Settings; print(Settings.model_fields['DUPLICATE_SEMANTIC_THRESHOLD'].default)"`

### Task 2: Membership check in `pattern_config.py`
- **Implement**: see Design; docstring cites PRD-024 D6 and explains why it is not in `config.py` (same reason as `_check_default_profile`).
- **Validate**: `PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_pattern_config.py -k semantic`

### Task 3: Tests (append blocks headed `# --- PRD-024 STORY-003 ---`)
- `test_config.py`: defaults (clear the 7 env vars with `monkeypatch.delenv`, as `:1721`); bad mode; threshold parametrized `[0, -0.1, 1.01, nan]` rejected and `[0.01, 0.95, 1.0]` accepted, same for `_CODE` plus `None`; MAX_CANDIDATES/MIN_WORDS `0` rejected, `1` accepted (assert var name, `got 0`, `Example`); empty/whitespace profiles with `shadow`/`enforce` -> error, with `off` -> ok; `semantic_profiles` strips, drops empties, dedups, is a `frozenset`; `semantic_threshold`: `code` unset -> base, set -> override, `chat` and any other name -> base even when override set; off with defaults leaves `semantic_profiles == {"chat"}`.
- `test_pattern_config.py`: `monkeypatch.setattr(settings, ...)` MODE=`shadow`, PROFILES=`chat,nope` -> `PatternConfigError` mentioning `DUPLICATE_SEMANTIC_PROFILES` and `nope`, on both paths (built-in, file) and the previous policy intact; `chat` OK; `code` OK on built-in; MODE=`off` with `nope` -> loads (D10).
- **Validate**: command below.

## End-to-End Tests

- [ ] `from app.main import app` still imports with no env change (off).
- [ ] `Settings(...)` with `DUPLICATE_SEMANTIC_MODE=shadow DUPLICATE_SEMANTIC_PROFILES=` raises `ValidationError` naming the variable.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_config.py tests/test_pattern_config.py tests/test_untouched_app.py
```
Guard check: `grep -rn "DUPLICATE_SEMANTIC" tests/` shows only the new blocks. Full suite: GitHub CI on push (user decision).

## Acceptance Criteria -> Tasks -> Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 defaults | 1 | `test_config.py::test_duplicate_semantic_defaults` |
| AC2 invalid values name var/rule/example | 1, 2 | `test_config.py::test_duplicate_semantic_*_is_a_startup_error`; `test_pattern_config.py::test_semantic_profile_not_in_policy_is_rejected` (boot-time `PatternConfigError`, deviation) |
| AC3 `semantic_threshold` | 1 | `test_config.py::test_semantic_threshold_code_override` |
| AC4 off changes nothing | 1, 2 | `test_pattern_config.py::test_semantic_profiles_unchecked_when_off`; existing tests unmodified |

Plus: follows `PATTERN_PROFILE_DEFAULT` / `STREAMING_ENABLED` patterns; no existing test edited.
