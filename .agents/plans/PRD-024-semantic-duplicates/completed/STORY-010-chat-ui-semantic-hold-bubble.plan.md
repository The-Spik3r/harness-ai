---
story: STORY-010
prd: PRD-024
slug: chat-ui-semantic-hold-bubble
title: "Chat UI: semantic hold bubble and copy, restored on reload"
type: NEW_CAPABILITY
complexity: small
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: Chat UI semantic hold bubble

## Summary

Add an explicit `QueryBlockedSemanticDuplicateResponse` arm in `ChatState._do_send` that builds a HELD bubble of a **new `kind`, `"semantic_duplicate"`**, with the two F8 strings. The `kind` column is the existing closed vocabulary, so reload distinguishes it with no schema change. A shared private helper renders the held card; the exact renderer keeps its bytes.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-010-chat-ui-semantic-hold-bubble.md`
- PRD sections used: F8 (PRD.md:267), D11 (:478), §8 skill note (:290). `frontend-design` does not apply (copy inside an existing component; nothing to invoke).
- Systems affected: `chat_ui/chat_ui/{state,copy,formatting}.py`, `components/{bubbles,chat}.py`. No `app/` change, so no `/query` or `/v1` change and no `test_untouched_app.py`.

## Design Decisions

- **How the exact hold is stored today.** `_to_stored_message` (`state.py:123-138`) writes `kind=bubble.kind`, `content`=the reason, `prompt`, and `first_query_at`; the two derived lines have no column (`state.py:107-110`, `app/db/models.py:403-406`). The table is `chat_messages` (`models.py:415-433`): `kind TEXT NOT NULL` **with no CHECK**; there is no marker/status column. `StoredMessage.kind: str` (`models.py:794`). Reload is `_to_chat_message` (`state.py:141-201`): copies `kind` verbatim and recomputes the relative/release lines **only** `if row.kind == "duplicate"` (`state.py:175-176`) via `format_duplicate_info`.
- **Marker choice: a new value of `kind`, not a migration.** The closed vocabulary is `kind`: the `rx.match` in `components/chat.py:36-48` (default `render_fallback`), the `_KINDS`/`_EXPECTED_RENDERERS` censuses in `tests/test_chat_components_import.py:19-60`, and the round-trip parametrizations in `tests/test_chat_state.py`. `detail` was rejected: it is free text per kind (`models.py:22-25` of chat_ui), not a vocabulary. **No migration**: `init_db`, `CREATE_CHAT_MESSAGES_TABLE`, `StoredMessage` and every `app/` file stay untouched. `app/services/chat_history.py:112` reads only `kind == "assistant"` rows, so a new kind never enters model history (no deny-list to update, per its docstring :18-25).
- **Older rows.** Exact holds are stored `kind="duplicate"` and take the unchanged `state.py:175` branch and the unchanged renderer: they reload exactly as before.
- **Unknown/legacy kinds on reload (kept, not changed).** `_to_chat_message` does no validation: it builds a `ChatMessage` with whatever `kind` string is stored, and `rx.match` falls to `render_fallback` (`chat.py:47`). No crash. This also covers an older build reading a `semantic_duplicate` row (rollback). The plan changes none of this and adds a test pinning it.
- **Time formatting.** Reuse the exact hold's helpers, not a copy: add a keyword-only `semantic: bool = False` to `format_duplicate_info` (`formatting.py:67-86`), choosing the semantic templates for the relative line, the empty-timestamp fallback and the unparseable fallback. Same parse, same `_humanize`, same `release` line ("24h window releases at …" stays true). With `semantic=False` it is byte-identical (`test_copy.py:227-270` and `test_chat_state.py:2087` still pass untouched).
- **New copy** in `copy.py` beside `:168-172`; the five existing constants stay byte-identical:
  `SEMANTIC_DUPLICATE_RELATIVE_TIME_TEMPLATE = "Very close to a question you asked {relative} ({absolute})."`, `SEMANTIC_DUPLICATE_CHANGE_NOTICE = "If you're asking something different, say what's different — a name, a number, a file."`, plus `SEMANTIC_DUPLICATE_FALLBACK_TEXT = "Very close to a question you asked recently."` and `SEMANTIC_DUPLICATE_UNPARSEABLE_TEMPLATE = "Very close to a question you asked at {absolute}."` (the last two are the empty and unparseable timestamps; the story did not specify them, so they follow the exact hold's pair). The em dash is U+2014, as in the PRD.
- **Renderer.** Extract the body of `render_duplicate` (`bubbles.py:270-309`) into `_render_held(message, *, notice, fallback)`; `render_duplicate` passes `DUPLICATE_CHANGE_NOTICE`/`DUPLICATE_FALLBACK_TEXT` and the new `render_semantic_duplicate` passes the semantic pair. Same tag (`copy.TAG_DUPLICATE`), same ink pair (`INK_HELD`/`TINT_HELD`; no new colour, so no contrast test change), same "Edit and resend" action. The compiled exact output must not change.
- **Live arm.** `elif isinstance(result, QueryBlockedSemanticDuplicateResponse)` directly **before** `state.py:1461`. Builds `ChatMessage(kind="semantic_duplicate", content=result.reason, prompt=text, first_query_at=result.first_query_at, duplicate_relative_info/release_info from format_duplicate_info(..., semantic=True))`. The `else` comment at `state.py:1535-1539` ("six members of QueryResponse") becomes stale: update it (seven members; STORY-009 added the type before `QueryBlockedUsageLimitResponse`, `schemas.py:254`). Add the import at `state.py:15`.
- **Reload.** `state.py:175`: `if row.kind in ("duplicate", "semantic_duplicate")`, calling `format_duplicate_info(..., semantic=row.kind == "semantic_duplicate")`. Update the docstring (:152-160) and the `chat.py:36` docstring. Name the kind once as a module constant (`SEMANTIC_DUPLICATE_KIND`) only if the file already does so for kinds; it does not (literals everywhere), so use literals.
- Chat UI only: do not touch `ChatMessage` fields (`models.py`), `app/db/*`, or any admin file (OD6).

## Skills In Use

| Skill | Why | Tasks |
|-------|-----|-------|
| none | `.agents/skills/` has only `frontend-design`; copy inside an existing component (PRD §8 :290). `chat_ui/AGENTS.md` lists Reflex plugin skills (`reflex-docs`); consult only if the `rx.match` arm needs more than a tuple. | Task 4 |

## Patterns to Follow

| Category | Source | Mirror |
|----------|--------|--------|
| New bubble kind, one arm | `chat.py:43-44` (usage_limit added beside context_limit) | add `("semantic_duplicate", render_semantic_duplicate(message))` right after `duplicate` |
| Arm shape | `state.py:1461-1472` | same fields, plus the semantic flag |
| Copy beside its sibling | `copy.py:166-172` | constants with the PRD comment |
| Kind census | `tests/test_chat_components_import.py:19-60` | add renderer name and kind |
| Round trip per kind | `tests/test_chat_state.py:1528-2038` | one case per kind, `_fields` equality |
| Fake embedder | `tests/_semantic_fakes.py` (`fake_embedder`) | only if a test drives the real pipeline (not needed: stub `run_query` with `_capturing_run_query`) |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `chat_ui/chat_ui/copy.py` | UPDATE | four semantic constants |
| `chat_ui/chat_ui/formatting.py` | UPDATE | `semantic` keyword; import new constants |
| `chat_ui/chat_ui/state.py` | UPDATE | import, live arm, reload branch, two docstrings/comments |
| `chat_ui/chat_ui/components/bubbles.py` | UPDATE | `_render_held`, `render_semantic_duplicate` |
| `chat_ui/chat_ui/components/chat.py` | UPDATE | one `rx.match` arm + docstring |
| `tests/test_chat_semantic_hold.py` | CREATE | live/reload/exact-unchanged/unknown-kind tests |
| `tests/test_chat_components_import.py` | UPDATE | add `render_semantic_duplicate` and kind `semantic_duplicate` (comment: PRD-024 STORY-010) |
| `tests/test_copy.py` | UPDATE | assert the new constants (non-empty, exact F8 wording, placeholders) |

## Tasks

1. **copy.py**: add the four constants after `:172`, commented "PRD-024 F8".
   Validate: `tests/test_copy.py`.
2. **formatting.py** (`:67-86`, imports `:~17`): `format_duplicate_info(first_query_at, *, semantic=False)`; pick templates by flag; docstring cites PRD-024 F8.
3. **bubbles.py** (`:270-309`): extract `_render_held`; add `render_semantic_duplicate`; keep `render_duplicate`'s signature.
4. **chat.py** (`:40`): add the arm directly after `duplicate` (above `render_fallback`).
5. **state.py**: the import (`:15`), the live arm before `:1461`, the reload branch (`:175`), stale docstring/comment updates.
6. **Tests**, new `tests/test_chat_semantic_hold.py`, mirroring `test_chat_state.py` helpers (`_make_state`, `_send`, `_restore`, `_stub_pipeline`, `_capturing_run_query`; import them from that module the way other test files borrow fixtures, including `temp_db`'s own dependencies):
   - live: stub `run_query` to return `QueryBlockedSemanticDuplicateResponse(first_query_at=<2 h ago>)` → last bubble `kind == "semantic_duplicate"`, `content == "Similar query within 24 hours"`, `duplicate_relative_info == "Very close to a question you asked 2 hours ago ({ts})."`, release line starts "24h window releases at".
   - exact unchanged: an exact hold still yields `kind == "duplicate"` and `"Already sent 2 hours ago ({ts})"`; `DUPLICATE_CHANGE_NOTICE == "Change the wording before you send it again."`.
   - `first_query_at` formatting parity: `format_duplicate_info(ts, semantic=True)` and `(ts)` give the same release line and the same humanized span, differing only in the template; empty and unparseable fall back to the semantic strings.
   - reload of a semantic hold: round trip like `test_every_bubble_kind_survives_the_round_trip` → restored kind and `_fields` equal the live ones, relative info recomputed (a 20 h-old stamp differs from a 2 h one) and the stored row has kind `semantic_duplicate`; reload of an exact hold restores kind `duplicate` with the exact copy. Mixed session with both kinds restores each correctly.
   - legacy: a `StoredMessage(kind="duplicate")` written directly (an older build's row) restores byte-identically to today; an unknown kind (`"something_new"`) restores without raising and keeps the kind, with empty derived lines.
   - render: the subprocess probe (extended `_KINDS`/renderers) proves the new kind renders a component; add a check that the compiled `render_semantic_duplicate` tree contains the semantic notice and not `DUPLICATE_CHANGE_NOTICE`, and the reverse for `render_duplicate`, if the tree's string form allows it (use `str(component)` / `.render()` inside the same subprocess pattern; fall back to asserting the module-level wiring if not).
   - Source guard: `QueryBlockedSemanticDuplicateResponse` arm appears before `QueryBlockedDuplicateResponse` in `_do_send` source (index comparison), matching AC4.
7. Update `test_chat_components_import.py` and `test_copy.py`.

## End-to-End Tests

- [ ] `ChatState` send with stubbed `run_query` returning the semantic hold, then `_restore` of the session: bubble and copy survive (Task 6).
- [ ] Reflex compile of the chat page imports and renders both held kinds (`test_chat_components_import.py` probe; `test_chat_ui_startup_guard.py`).
- [ ] No server run needed: the story changes no route.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider \
  tests/test_chat_ui_startup_guard.py tests/test_chat_semantic_hold.py \
  tests/test_chat_components_import.py tests/test_copy.py tests/test_chat_state.py \
  tests/test_chat_history.py tests/test_formatting.py tests/test_usage_bubble.py
```

`test_chat_state.py` is the file that covers the exact hold bubble and its round trip. It is DB-backed (`temp_db`), so run it alone, never alongside another pytest. If it is too slow, `-k "duplicate or kind"`.

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Test |
|----|---------|------|
| AC1 semantic bubble, tag, two strings | 1, 2, 3, 4, 5 | `test_chat_semantic_hold.py` live test + `test_copy.py` wording + render probe |
| AC2 exact copy unchanged | 3 (shared helper keeps bytes) | existing `test_chat_state.py:256` & `test_copy.py:211,227,261` unmodified, plus the exact-unchanged test |
| AC3 reload restores semantic copy | 5 | `test_chat_semantic_hold.py` round-trip and mixed-session tests |
| AC4 arm beside and before the exact `isinstance` | 5 | source-order guard test |

## Open risks

- A new `kind` means an older build reading these rows shows `render_fallback` (accepted; same as any kind added by PRD-010/013). Mention in Phase 6 rollback notes.
- `render_*` extraction must not change the exact bubble's compiled output; the existing `test_chat_components_import.py` and bubble tests are the guard.
