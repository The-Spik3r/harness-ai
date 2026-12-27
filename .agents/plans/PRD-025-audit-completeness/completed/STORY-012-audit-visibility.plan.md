---
story: STORY-012
prd: PRD-025
slug: audit-visibility
title: "Stream state in GET /audit and the Register"
type: ENHANCEMENT
complexity: medium
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: Stream state in GET /audit and the Register

## Summary

`GET /audit` gains `stream_state`, `released_at`, `reasoning_hash`, `reasoning_chars`, an owner-only-for-read-all `stream_owner` and a `?stream_state=` filter. The Register shows `OPEN`/`INCOMPLETE` marks beside `LIVE`, and an open row stops reading as a fault. No schema change, no new public function, no new route. Columns and `AuditLog` fields already exist (STORY-003).

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-012-audit-visibility.md`
- PRD: §4 Visibility, F8, 9.1, §10, OD6, OD8

## Design Decisions

- **`stream_owner` absent, not null.** On `AuditQueryEntry` (`app/models/schemas.py:260`): `stream_owner: Optional[str] = Field(None, description="Process holding the stream. Present only for a caller with audit:read:all; the key is absent otherwise.")` plus a `@model_serializer(mode="wrap")` that pops `stream_owner` when it is not in `self.model_fields_set`. The router passes the kwarg only when `scope_user_id is None` (read:all), so read:all gets `null` on rows without an owner and read:own gets no key, own rows included. No other field's serialisation changes (never `exclude_none`/`response_model_exclude*`). **No return annotation on the serializer**: a `-> dict` would erase the OpenAPI schema. Prototyped on fastapi 0.141.1 / pydantic 2.13.5: the key is absent/null/value as above (survives FastAPI's revalidation), and the schema keeps every property, `stream_owner` not required, with its description.
- **Filter.** `?stream_state=` typed `Literal["open","closed","incomplete"]` (else 422, empty string included), passed to BOTH `count_audit_logs` and `list_audit_logs` through `_audit_filter` (`app/db/database.py:2035`), a bound `stream_state = %s` ANDed. **Summary figures stay unfiltered**, as for `completion_id`/`request_id`: `_READS` and `_SUMMARY_SQL` call the readers without filters; touch neither.
- **Verdict.** New `VERDICT_OPEN = "open"` in `admin_formatting.py`, **not** added to `VERDICTS` (it is no outcome: no chip, no copy label). `derive_verdict` returns it when `log.stream_state == "open"`, placed after the limit arm and before `not log.success` (an open row is only written at a release, so held/denied cannot be open; a flag row can). `incomplete` (success=0) stays `fault`; `closed` and NULL unchanged.
- **Consumers of the verdict, for an `open` row** (`row.verdict`):

| Consumer | Behaviour |
|---|---|
| `to_audit_row` (`admin_formatting.py:350`) | sole caller of `derive_verdict` |
| stamp margin (`register.py:210`) | blank (add explicit `(VERDICT_OPEN, rx.fragment())`) |
| verdict tag (`register.py:241`) | renders nothing (explicit arm, else the default shows "—"); the OPEN mark is the word |
| chip filter (`admin_state.py:570`) | shown with no chip selected, hidden under any chip |
| free-text search | never matched the verdict; unchanged |
| verdict sort (`admin_state.py:391`) | existing "unrecognised" rank 1: after cleared |
| summary counts | DB-derived, not from `derive_verdict`; `_FAILED_ATTEMPTS_WHERE` already excludes open |
| detail view | does not show the verdict |
| CSV/export | none exists |

- **Marks.** `AuditRow.stream_state: str = ""` (`log.stream_state or ""`). `_stream_mark(row)` is an `rx.match` on it: `open` → `_tag(admin_copy.STREAM_OPEN_LABEL, theme.INK_HELD, title=…)` (amber), `incomplete` → `_tag(STREAM_INCOMPLETE_LABEL, theme.INK_DENIED, title=…)` (red), default `rx.fragment()`. Reuses `_tag`, as `_live_tag` does (`register.py:278`). Words carry the meaning; both inks already pass `tests/test_contrast.py` on PAPER, CARD and HOVER in light and dark, so no token or contrast change. They are also the held/denied inks; accepted (binding), the word tells them apart.
- **360 px.** The verdict track is a fixed 7.5rem (120px) (`register.py:128`) and the table scrolls sideways in its own container (min 77.75rem). FAULT + LIVE + INCOMPLETE is wider than the track, so `_verdict_cell` gets `flex_wrap="wrap"` with `row_gap="0.1rem"`, `column_gap="0.4rem"`. INCOMPLETE drops to a second line, no taller than the two-line time cell. `_GRID` and `_MIN_WIDTH` unchanged.
- **No new fields in the Register disclosure** and no export: story and PRD §4 ask for marks only. An incomplete row's `error_message` (the sweep's) already shows there.
- **OD6:** the four keys are always present, `null` on rows without them, switches off included.
- No concurrency: reads only.

## Skills In Use

| Skill | Rule | Tasks |
|---|---|---|
| frontend-design | "Let each element do exactly one job" (mark states the state; no duplicate verdict word); responsive to mobile; look at screenshots; no new controls | 3, 5 |

## Patterns to Follow

| Category | Source | Mirror |
|---|---|---|
| Filter | `app/db/database.py:2035-2101`; `app/routers/admin.py:47-55` | trailing defaulted kwarg, exact bound match |
| Literal query | `app/routers/admin.py:148-162` | comment naming the pinned vocabulary |
| Passthrough | `app/routers/admin.py:110-130` | verbatim, comment citing PRD-025 |
| Mark + copy | `register.py:278-304`, `admin_copy.py:108-111` | no literal strings in the component |
| Tests | `tests/test_audit_router.py:493+` (`_seed_request`), `tests/test_register.py:1494` | |

## Files to Change

UPDATE: `app/db/database.py`, `app/models/schemas.py`, `app/routers/admin.py`, `chat_ui/chat_ui/{admin_formatting,admin_models,admin_copy}.py`, `chat_ui/chat_ui/components/register.py`; guard tests (Task 4). CREATE: `tests/test_audit_visibility.py`. `admin_state.py` needs no code change (extend only its `_SORT_RANKS` comment if wanted).

## Tasks

1. **Readers** (`database.py:2035-2101`): `stream_state: Optional[str] = None`, last parameter of `_audit_filter`, `count_audit_logs`, `list_audit_logs`; extend the docstring (PRD-025 F8).
2. **API** (`schemas.py`, `admin.py`): after `cache_write_tokens` add `stream_state`, `released_at`, `reasoning_hash` (`Optional[str]`), `reasoning_chars` (`Optional[int]`), `stream_owner` and the serializer (import `Field`, `model_serializer`). In `get_audit`: `StreamStateFilter` Literal, pass to both readers, pass the four fields, and `**({"stream_owner": log.stream_owner} if scope_user_id is None else {})`.
3. **Register**: `VERDICT_OPEN` + arm + `stream_state` in `to_audit_row`; `AuditRow.stream_state`; `admin_copy`: `STREAM_OPEN_LABEL="OPEN"`, `STREAM_OPEN_TITLE="Released to the client, not finished yet"`, `STREAM_INCOMPLETE_LABEL="INCOMPLETE"`, `STREAM_INCOMPLETE_TITLE="Released to the client, never finished"`; `register.py`: `_stream_mark`, appended in `_verdict_cell` after LIVE, wrap, the two explicit `VERDICT_OPEN` arms. Update the comment above `derive_verdict`'s vocabulary.
4. **Guards** (each edit with a `PRD-025 STORY-012` comment; no other old assertion changes):

| Guard | Change |
|---|---|
| `test_pii_redaction_integration.py::test_audit_endpoint_contract_has_no_preview_fields` (:196) | +5 keys (admin caller) |
| `test_audit_router.py` entry key set (:80-135) | +5 keys (admin caller) |
| `test_schemas.py::test_audit_response_shape` | +4 keys (`stream_owner` absent: not passed) |
| `test_db.py::test_summary_snapshot_leaves_the_ten_standalone_signatures_unchanged` (:1982) | 2 signature strings |
| `test_admin_models.py` `AUDIT_ROW_FIELDS` | +1 (`stream_state`); add it to the `""` defaults loop |
| `test_admin_formatting.py` `_AttemptLog` | +1 attribute `stream_state = None` |
| `test_copy.py` census `asserted` set (:487) | +4 names |

   Expected unchanged: `test_reporting_invariance.py:567` (admin caller, so all `model_fields` present), `test_admin_palette.py`, `test_contrast.py`, `_MIN_WIDTH` pin. No test is renamed or removed.
5. **Tests**, then the visual check below.

New `tests/test_audit_visibility.py` (seed via `log_query`; users need read:own tokens):
- `test_entries_carry_the_four_stream_fields_and_null_without_them`
- `test_stream_state_filter_is_exact_and_total_agrees` (3 states + NULL row; `total == len(queries)`; ANDed with `request_id`)
- `test_stream_state_filter_stays_inside_the_own_scope` (another user's open row unseen, total 0)
- `test_any_other_stream_state_is_422` (`""`, `OPEN`, `done`)
- `test_stream_owner_present_with_read_all_and_absent_with_read_own` (null and set; `"stream_owner" not in entry`)
- `test_openapi_states_stream_owner_is_read_all_only`
Add to `test_admin_formatting.py`: `test_an_open_row_is_open_not_a_fault`, `test_incomplete_stays_fault_closed_and_legacy_unchanged`, `test_to_audit_row_carries_the_stream_state`. To `test_register.py`: `test_the_stream_marks_are_words_beside_live` (probe `rows_rendered` has both labels/titles; `_stream_mark(row)` and `flex_wrap="wrap"` in source). To `test_admin_state.py`: `test_an_open_row_passes_no_verdict_chip`.

## End-to-End / visual check

API: covered by the TestClient tests above. UI (implementer must look; steps not run by the planner):
1. Use server B, with no pytest running against it (tests wipe it). Env: `DATABASE_URL=$HARNESS_TEST_DATABASE_URL_B ADMIN_TOKEN=visual-check OPENROUTER_API_KEY=dummy PYTHONUTF8=1`; leave `AUDIT_STREAM_WRITE_AHEAD` unset (no sweep at boot). No `.env` in the worktree.
2. Seed with a scratchpad script (`sys.path` = WT_DIR; `init_db()`; `log_query`, signature `app/services/audit_logger.py:64`; all `streamed_realtime=True` but the legacy one): open; closed; legacy (no `stream_state`); incomplete = `open` with `released_at="2026-01-01T00:00:00Z", success=False`, then `sweep_stale_stream_rows(<later cutoff>)`; plus one long `user_id`/`model_used`.
3. In `WT_DIR/chat_ui`, background: `"$WT_PYTHON" -m reflex run --frontend-port 3125 --backend-port 8125` (reflex derives `api_url` from the backend port). First run builds `.web` (node/bun present; may need network). Stop it by its task id afterwards; do not stage `chat_ui/reflex.lock` or generated files (`git status`).
4. Open `http://localhost:3125/admin/audit`, sign in with `visual-check`. Capture 360, 768 and 1440 px, light and dark. Use device emulation for 360 (a desktop window may not shrink that far; a same-origin 360px iframe also works).
5. At 360: page has no horizontal overflow (`document.documentElement.scrollWidth <= 360`); scroll the table to the Verdict column; the verdict cell's `scrollWidth <= clientWidth` on the incomplete row; words legible; open row shows LIVE + OPEN, no verdict word or stamp.

## Validation

```bash
"$WT_PYTHON" -c "from app.main import app; print('OK')"
# with the brief's env; split in two halves over servers A and B
pytest tests/test_audit_visibility.py tests/test_audit_router.py tests/test_schemas.py tests/test_db.py \
  tests/test_db_resilience_retry.py tests/test_audit_request_id.py tests/test_reporting_invariance.py \
  tests/test_pii_redaction_integration.py tests/test_admin_formatting.py tests/test_admin_models.py \
  tests/test_admin_state.py tests/test_register.py tests/test_render_invariants.py tests/test_copy.py \
  tests/test_admin_palette.py tests/test_contrast.py tests/test_untouched_app.py \
  tests/test_chat_ui_startup_guard.py
```

## Acceptance Criteria → Tasks → Tests

| AC | Tasks | Test |
|---|---|---|
| AC1 four fields, null without | 1, 2 | `test_entries_carry_the_four_stream_fields_and_null_without_them` |
| AC2 filter, ANDed, 422 | 1, 2 | `test_stream_state_filter_*`, `test_any_other_stream_state_is_422` |
| AC3 `stream_owner` | 2 | `test_stream_owner_present_...absent...`, openapi test |
| AC4 marks, 360 px | 3 | `test_the_stream_marks_are_words_beside_live`, formatting tests; screenshots |
