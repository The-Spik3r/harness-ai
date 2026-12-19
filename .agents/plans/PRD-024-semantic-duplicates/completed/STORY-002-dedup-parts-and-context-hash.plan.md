---
story: STORY-002
prd: PRD-024
slug: dedup-parts-and-context-hash
title: "dedup_parts and dedup_context_hash without moving a key byte"
type: REFACTOR
complexity: small
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: dedup_parts and dedup_context_hash without moving a key byte

## Summary

Split `dedup_key` into `dedup_parts` (all validation + the two halves) and a one-line composition, and add `dedup_context_hash` (the semantic tier's scope key, consumed by STORY-008). The key's bytes do not move: both branches of today's `dedup_key` (`app/services/duplicate_checker.py:116-131`) already compute `hash_prompt(<anchor content>)` and a `prefix_hash` string and feed them to the same `_sha256_json([DEDUP_KEY_VERSION, user_id, <hash>, prefix_hash])`. I confirmed the tool-shaped branch composes without a byte change: it differs from the tool-free one only in how `anchor` and `prefix_hash` are derived, not in the final frame.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-002-dedup-parts-and-context-hash.md` (ACs live there)
- PRD sections used: 6.2 (lines 156-173), F1 (line 253), D3 (line 30, 61)
- Systems affected: `app/services/duplicate_checker.py` only. `dedup_key` has no other app caller beyond `query_pipeline`; its signature is unchanged.

## Design Decisions

- `@dataclass(frozen=True) class DedupParts: anchor_text: str; prefix_hash: str` (exactly these two fields, in this order). Public contract for STORY-008.
- `dedup_parts(user_id, turns) -> DedupParts` does ALL of today's validation, with the same `ValueError` types and the same message text, verbatim, including the "dedup_key" prefix (`:106`, `:108`, `:110`, `:125`). The pinned tests match on `final user turn`, `needs a user turn`, `no rule for this role` (`tests/test_dedup_key.py:230,263,268`), and `at least one turn` is also in the story. Do not reword for "dedup_parts".
- `user_id` is accepted for signature symmetry with `dedup_key` and must not influence the output (it is in neither half: the key and the context hash add it themselves). Say so in the docstring; test it.
- Tool-free: `anchor_text = last.content`; `prefix_hash = "" if no prefix else _sha256_json([[role, content] ...])` (as `:117-118`). Tool-shaped: `anchor_text = turns[anchor_index].content` (last user turn, PRD-017 D4); `prefix_hash` from the marked-slot frame (`:126-128`). A tool-final conversation's anchor is the last user turn, never the tool turn.
- `dedup_key(user_id, turns)` = `p = dedup_parts(user_id, turns)`; `return _sha256_json([DEDUP_KEY_VERSION, user_id, hash_prompt(p.anchor_text), p.prefix_hash])`. Keep its docstring (the prose about PRD-017, `npm test`) so the history survives, but move the validation comment (`:111-115`) with the code into `dedup_parts`.
- `SEMANTIC_CONTEXT_VERSION = "s1"` next to `DEDUP_KEY_VERSION` (`:59`). `dedup_context_hash(user_id, parts) = _sha256_json([SEMANTIC_CONTEXT_VERSION, user_id, parts.prefix_hash])`. The anchor is deliberately absent, so two conversations differing only in the anchor share it.
- Guards that constrain the wording of new code and comments: `tests/test_pii_dedup_isolation.py:231-237` lower-cases the module source and fails on the substrings `pii`, `redact`, `presidio` (so no such word in any new docstring/comment, e.g. avoid "redaction"); `tests/test_dedup_key.py:278-289` asserts `inspect.getsource(dedup_key)` contains neither `settings` nor `datetime` (keep the slimmed docstring free of both). Keep new functions pure (no storage, no clock, no settings).

## Skills In Use

None apply. `.agents/skills/` holds only `frontend-design` (UI; not this story). `skills: []` in the story.

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Dataclass | `app/services/duplicate_checker.py:18-21` | dataclass style in this module (new one is `frozen=True`, per PRD 6.2) |
| Constants | `duplicate_checker.py:59-65` | version const + module-private helpers with a PRD-cited comment |
| Hash framing | `duplicate_checker.py:68-70` | reuse `_sha256_json`; do not re-implement |
| Errors | `duplicate_checker.py:105-110` | bare `ValueError` with a message naming the rule |
| Test style | `tests/test_dedup_key.py:51-54, 295-308` | independently rebuilt framing (`_framed_sha256`), local `_Turn` frozen dataclass, `Message`/`ToolCallSpec` builders |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/services/duplicate_checker.py` | UPDATE | `DedupParts`, `SEMANTIC_CONTEXT_VERSION`, `dedup_parts`, `dedup_context_hash`; `dedup_key` composes |
| `tests/test_dedup_parts.py` | CREATE | contract + property tests |

`tests/test_dedup_key.py` and `tests/test_query_pipeline_dedup_key.py` are pinned: never edited.

## Tasks

### Task 1: Extract `dedup_parts` and recompose `dedup_key`
- **File**: `app/services/duplicate_checker.py`
- **Action**: UPDATE (insert after `_has_tool_fields`, `:84-85`; rewrite the body of `dedup_key`, `:88-131`)
- **Implement**: Move the four validations and both branches into `dedup_parts`, each branch returning `DedupParts(anchor_text=..., prefix_hash=...)`. Reduce `dedup_key` to the composition above. Add `DedupParts` (needs `dataclass` already imported at `:3`), `SEMANTIC_CONTEXT_VERSION`, and `dedup_context_hash` with a docstring citing PRD-024 6.2 / D3.
- **Mirror**: `duplicate_checker.py:88-131` itself (move, do not rewrite logic).
- **Validate**: `PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_dedup_key.py tests/test_pii_dedup_isolation.py -k "dedup_key or no_redaction_dependency or hash_prompt or is_pure or pinned or tool or anchor"` (first run the pinned file whole; it is pure and fast).

### Task 2: Add `tests/test_dedup_parts.py`
- **File**: `tests/test_dedup_parts.py`
- **Action**: CREATE
- **Implement**: header as `tests/test_dedup_key.py:11-14` (env defaults) then imports. Reuse its case data rather than copying: `from tests.test_dedup_key import _TOOL_FREE_PINS, _loop_turns, _npm_test_loop, _a_calls, _tool, _call, _LS, _LS_OUT, _Turn, _JUAN, _MARIA` (`tests.` imports are an existing pattern, `tests/_balancer_stack.py:29`; underscore names are not collected as tests). Cases:
  1. Property: build `CASES` = every `_TOOL_FREE_PINS` pair-list (as `_Turn`, and as `Message`), `_loop_turns()`, `_loop_turns() + [Message("user", "now run the tests")]`, all five `_npm_test_loop()` requests, plus the tool-in-prefix and assistant-empty-tool_calls shapes from `tests/test_dedup_key.py:249-250,332`. For each, assert `dedup_key(u, t) == _framed_sha256([DEDUP_KEY_VERSION, u, hash_prompt(p.anchor_text), p.prefix_hash])` computed independently (rebuild the framing in the test, as `_framed_sha256` does at `:51`), for both `_JUAN` and `_MARIA`. Also assert the four literal pinned digests (`:76,:85`, `_TOOL_FREE_PINS`) still equal the composition.
  2. AC2: tool-free single turn -> `DedupParts("x", "")`; multi-turn -> `prefix_hash == _framed_sha256([[r, c], ...])`; tool-shaped with a trailing user -> anchor is that user turn, `prefix_hash == _framed_sha256([["user","list files"], *_FRAMES, None])` (use the literal `_FRAMES` at `:297`); tool-final -> anchor is the only/last user turn, prefix `[None, *_FRAMES]`, never the tool turn's content.
  3. AC3: `dedup_context_hash` equals `_framed_sha256(["s1", u, prefix_hash])`; equal for two conversations differing only in the anchor (tool-free and tool-shaped); differs across users; differs when any prefix turn changes (role, content, an added turn, a tool-call argument `"{}"` vs `"{ }"`); `SEMANTIC_CONTEXT_VERSION == "s1"`; context hash differs from `dedup_key`.
  4. AC4: parametrized refusals, `pytest.raises(ValueError, match=...)` with the exact messages: empty -> `at least one turn`; unknown role (`function`, `User`, `""`) -> `no rule for this role`; final assistant/system -> `final user turn`; tool-shaped with no user turn (`[_a_calls(_call()), _tool("c1","out")]`) -> `needs a user turn`; and `dedup_key` raises the identical message for each (compare `str(exc)`).
  5. Contract: `dataclasses.fields(DedupParts)` names == `["anchor_text","prefix_hash"]`; frozen (assigning raises `dataclasses.FrozenInstanceError`); `list(inspect.signature(dedup_parts).parameters) == ["user_id","turns"]`, same for `dedup_context_hash` -> `["user_id","parts"]`; `dedup_parts(_JUAN, t) == dedup_parts(_MARIA, t)` for every case (user_id does not change the output).
  6. Purity: like `tests/test_dedup_key.py:278-289`: monkeypatch `find_duplicate_timestamp` and `datetime` to raise, call all three functions; `inspect.getsource` of both new functions lacks `settings` and `datetime`.
- **Mirror**: `tests/test_dedup_key.py:51-54, 228-231, 262-270, 278-289, 300-321`.
- **Validate**: `PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_dedup_parts.py`

## End-to-End Tests

- [ ] `tests/test_query_pipeline_dedup_key.py` unmodified: `run_query` writes the same `dedup_key` per arm (DB tests; needs the libSQL dev server).
- [ ] No new route and no chat_ui change; nothing else to drive.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
# one pytest call; DB tests need harness-libsql-dev on :8080 (test_query_pipeline_dedup_key.py)
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_dedup_parts.py tests/test_dedup_key.py tests/test_query_pipeline_dedup_key.py tests/test_duplicate_checker.py tests/test_pii_dedup_isolation.py tests/test_untouched_app.py
```

No test is renamed or removed, so `test_pii_redaction_integration.py` is not needed. Grep result: nothing in `tests/` snapshots `duplicate_checker`'s public names (only `vars(duplicate_checker) & {...}` at `test_pii_dedup_isolation.py:237`, which the new names do not hit).

## Acceptance Criteria -> Tasks -> Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 pinned tests pass unmodified, `dedup_key` byte-identical | 1 | `tests/test_dedup_key.py`, `tests/test_query_pipeline_dedup_key.py` (unmodified); `test_dedup_parts.py::test_dedup_key_is_the_composition_for_every_pinned_case` |
| AC2 anchor/prefix_hash per branch | 1, 2 | `test_dedup_parts.py` tool-free / tool-shaped / tool-final tests |
| AC3 context hash equal across anchors, differs across user/prefix | 1, 2 | `test_dedup_parts.py` context-hash tests |
| AC4 same `ValueError`s | 1, 2 | `test_dedup_parts.py` parametrized refusal test |

## Risks

- Reworded error messages would break `match=` pins in the unmodified test file: keep them verbatim.
- New comment/docstring words `pii`/`redact`/`presidio` would fail `test_duplicate_checker_has_no_redaction_dependency`; the substring `settings`/`datetime` in `dedup_key`'s source would fail `test_is_pure`.
- Importing from `tests.test_dedup_key` couples the new file to that module's private helper names; they are pinned files, so they will not move.
