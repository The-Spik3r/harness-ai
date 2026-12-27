---
story: STORY-004
prd: PRD-025
slug: keyed-close-and-journal-precedence
title: "One row per write_id: the closing upsert, journal supersede and drain precedence"
type: ENHANCEMENT
complexity: large
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: keyed close, journal supersede, drain precedence

## Summary

A `closed` entry upserts over its `open`/`incomplete` row; the journal lets it supersede a pending `open`; the drainer marks the exact entry it drained; `log_query` passes the stream fields through and counts the two counters. No caller passes them yet (STORY-006).

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-004-keyed-close-and-journal-precedence.md`
- PRD: §6.2, 6.4, 6.6, §11, D2, D6, D13
- Touched: `app/db/{database,audit_journal,journal_drainer}.py`, `app/services/audit_logger.py`
- Skills: none (story `skills: []`; backend only).

## Design Decisions

**Statement (binding point 1)**
- `_ON_WRITE_ID_CLOSE` = ` ON CONFLICT(write_id) DO UPDATE SET c = excluded.c, ... WHERE excluded.stream_state = 'closed' AND audit_logs.stream_state IN ('open','incomplete') RETURNING id`. SET is generated from `_AUDIT_LOG_INSERT_COLUMNS` minus `{write_id, released_at, stream_owner}`.
- In `_insert_audit_row`: unkeyed -> `_RETURNING_ID` (as today); keyed and `stream_state == "closed"` -> close; every other keyed entry -> `_ON_WRITE_ID_CONFLICT`, text unchanged. No row returned -> existing `_keyed_row_id` SELECT. Kind stays IDEMPOTENT: a replayed close meets `closed`, fails the WHERE and reads the id back.

**Concurrency (point 2; READ COMMITTED, no isolation set)**
- Uncommitted `open`, then `closed`: the close waits on the unique index, then updates the committed row.
- Uncommitted `closed`, then `open`: `DO NOTHING` waits; the fallback SELECT is a new statement and sees the row.
- Sweep vs close: the row lock serialises them and the loser re-checks `stream_state`; final `closed` either way.
- First transaction rolls back: the waiter inserts.

**Journal supersede (point 3)**
- `supersedes(new, old)`: both have `audit`, `new.stream_state == "closed"`, `old.stream_state == "open"`. Every other duplicate on `append` stays `ValueError` (closed/closed, open/open, open after closed, `stream_state` None, decisions-only).
- **Decisions:** an entry whose audit is `open` carries none: `_validate` raises `ValueError` otherwise (an open row is written before any decision is recorded). The `closed` entry carries its own. So superseding never has to merge or drop decisions.
- **Durability order:** write + flush + fsync the closed line, append its record, `_index` it, and only THEN retire the open record. Retiring first could compact (truncate) the own file holding the new line. A crash before fsync leaves `open` pending (torn tail discarded); after it, the reload finds both lines and the rule below picks `closed`. File format unchanged (v1).
- **Records:** `_pending[write_id]` becomes `(entry, jfile, record)`. Open and close share a `write_id` and usually a file, so today's "first record with this id" loop (`audit_journal.py` `mark_drained`) would leave the close's record undrained forever: flag the held `record` instead.
- **Retire** = `_unindex(write_id)` (drops the open from `_by_key`; do it before indexing the close), `record[2] = True`, then advance checkpoint / compact that file (the existing tail of `mark_drained`, extracted to `_advance(jfile)`).
- **Adoption is order independent** (files load sorted by name, not by age): pending id and `supersedes(entry, pending)` -> retire the pending one, index the new one; otherwise the new record is dead (`True`), as today. Never `_advance` the file being loaded: its own tail (`while jfile.records[0][2]`) does it.
- **Bytes:** unchanged rule (file sizes); the superseded line counts until its file compacts, and the close must still fit `AUDIT_BUFFER_MAX_BYTES`. A refused append leaves `open` pending.
- A dead `open` line replayed after its close was drained is a `DO NOTHING` no-op (6.4).
- `storage_counters.journal_appended` counts both lines; a superseded entry counts no `journal_drained`.

**Exact-entry drain (point 4)**
- `mark_drained(drained: str | JournalEntry)`. A string behaves as today (existing tests). An entry: if the pending object for its id `is not` it, return (nothing to retire or count); unknown id -> `KeyError`. One positional argument, so the `lambda _wid` patch at `tests/test_db_resilience_drain.py:325` still works.
- Drainer `_held_back` becomes `dict[str, JournalEntry]` (`.clear()` callers still work); skip only when `_held_back.get(e.write_id) is e`. Under `_lock`, `drain_once` drops keys whose held entry is no longer pending, so `held_back()` does not count superseded ones.

**`log_query` (points 5, 6)**
- Keyword-only, default None: `write_id, stream_state, released_at, stream_owner, reasoning_hash, reasoning_chars`. `write_id` used as is when not None, else `_new_write_id()`.
- `timestamp = released_at` when `stream_state == "open"` and `released_at` is set (6.4: they are equal while open); otherwise `now`, as today. The close stamps `now`.
- Counter once per call: after `insert_audit_log` returns, or after `audit_journal.append` returns: `open` -> `stream_row_opened()`, `closed` -> `stream_row_closed()`. Nothing if either raises. Never in drain, retry or `database.py`. A close counts even if no open row existed. STORY-009's timeout-journal path must call the same helper.
- The duplicate rule (`_PRIOR_QUERY_PREDICATES`, `find_duplicate_timestamp`, `_is_prior_query`) is not touched (point 6).

## Change approved by the orchestrator (supersedes the text above)

- A **decisions-only** entry also supersedes a pending `open` entry with its `write_id`: it carries the `audit_id` of a row already committed under that key, so the `open` insert is a `DO NOTHING` no-op. `supersedes(new, old)` is: `old` is `open`, and `new` is decisions-only or `closed`. Same durability order, on append and on adoption. Every other duplicate is still a `ValueError`. The comment in `action_audit.record` is updated. This resolves the first risk below; nothing is left for STORY-006.
- `released_at` passed to `log_query` is stored as given, in `_TIMESTAMP_FORMAT` text form (the sweep compares text).

## Patterns to Follow

| Category | Source | What to mirror |
|---|---|---|
| Suffix constants + comment | `app/db/database.py:1405-1415` | beside `_ON_WRITE_ID_CONFLICT` |
| One column tuple | `database.py:1417-1441` | derive SET from it |
| Durable append | `audit_journal.py` `append` | fsync, then index, under `_mutex` |
| Two-thread tests | `tests/test_db_concurrency.py:53-120` | `held`, `_second` |
| Drain tests | `tests/test_db_resilience_drain.py:46-90` | `_audit`, `journal` fixture, `_count` |

## Files to Change

| File | Action |
|---|---|
| `app/db/database.py` | UPDATE |
| `app/db/audit_journal.py` | UPDATE |
| `app/db/journal_drainer.py` | UPDATE |
| `app/services/audit_logger.py` | UPDATE |
| `tests/test_audit_keyed_close.py` | CREATE |
| `tests/test_audit_journal_supersede.py` | CREATE |

## Tasks

### Task 1: close statement — `app/db/database.py`
Add `_CLOSE_KEPT_COLUMNS`, `_ON_WRITE_ID_CLOSE`; select the suffix in `_insert_audit_row`; update the docstrings of it, `insert_audit_log` and `drain_journal_entry` (cite PRD-025 D2). No new public function.
**Validate:** `tests/test_audit_stream_columns.py tests/test_db_resilience_write_id.py`

### Task 2: journal — `app/db/audit_journal.py`
`_supersedes`, `_retire`, `_advance`, 3-tuple `_pending` (also `pending`, `_oldest_locked`, `_unindex`), `append`, `_validate`, `_adopt_one`, `mark_drained`; module docstring line citing D6.
**Validate:** `tests/test_audit_journal.py tests/test_db_resilience_overlay.py tests/test_storage_status.py`

### Task 3: drainer — `app/db/journal_drainer.py`
`journal.mark_drained(entry)`; identity-keyed `_held_back` with pruning.
**Validate:** `tests/test_db_resilience_drain.py`

### Task 4: `log_query` — `app/services/audit_logger.py`
As decided above; import `storage_counters` from `app.db`.
**Validate:** `tests/test_audit_logger.py tests/test_query_pipeline_audit_fields.py`

### Task 5: `tests/test_audit_keyed_close.py`
- `test_log_query_uses_the_given_write_id_and_fields`; `test_without_new_arguments_the_statement_is_todays` (record the SQL: `_INSERT_AUDIT_LOG_SQL + _ON_WRITE_ID_CONFLICT`; also for `open`)
- `test_precedence_table` (parametrised: none/open/incomplete/closed x open/closed; id, `released_at`, `stream_owner`, all other columns)
- `test_orderings` (five). Sweep = raw `UPDATE ... SET stream_state='incomplete' WHERE stream_state='open'` (STORY-005 not merged). "Close journaled then open drained": drain an `open` through `drain_journal_entry` both before and after the pending close.
- `test_a_close_racing_an_uncommitted_open_waits_and_overwrites`, `test_an_open_racing_an_uncommitted_close_waits_and_changes_nothing` (`held`/`_second` imported from `tests.test_db_concurrency`)
- `test_set_list_is_the_insert_columns_but_three` (parse `_ON_WRITE_ID_CLOSE`)
- `test_counters_count_once_per_log_query` (commit; journal via patched `insert_audit_log`; retry with `faulty_db`; drain adds none; refused append adds none)

### Task 6: `tests/test_audit_journal_supersede.py` (no DB except the last)
- supersede + overlay (`pending_audit_rows` returns only the close) + bytes == file size
- every refused duplicate, and `open` with decisions
- reopen/adopt of one file with both lines; open and close in two files in both name orders; fsync failure and torn close line leave `open`
- `mark_drained(old_entry)` after a supersede keeps the close; draining the close compacts to 0 bytes, also with an earlier pending entry ahead of both
- drainer: supersede inside a fake drain (in flight); held-back open does not hold back its close, `held_back()` returns to 0
- DB: supersede a journaled open, drain, one `closed` row

## End-to-End Tests
- [ ] `log_query` open then closed against the real database: one row, same id (Task 5)
- [ ] `TestClient(app)` `/query` still 200 with all new columns NULL (existing `tests/test_integration.py`)

## Validation

```bash
"$WT_PYTHON" -c "from app.main import app; print('OK')"
"$WT_PYTHON" -m pytest -q -p no:cacheprovider tests/test_audit_keyed_close.py tests/test_audit_journal_supersede.py \
  tests/test_audit_journal.py tests/test_audit_logger.py tests/test_audit_stream_columns.py tests/test_db.py \
  tests/test_db_concurrency.py tests/test_db_resilience_drain.py tests/test_db_resilience_overlay.py \
  tests/test_db_resilience_retry.py tests/test_db_resilience_write_id.py tests/test_storage_status.py \
  tests/test_query_pipeline_audit_fields.py tests/test_integration.py tests/test_untouched_app.py
```
Env and two-server split per SUBAGENT_BRIEF.

## Acceptance Criteria -> Tasks -> Tests

| AC | Tasks | Proof |
|---|---|---|
| AC1 passthrough / minting / text | 1, 4, 5 | `test_log_query_uses_...`, `test_without_new_arguments_...` |
| AC2 6.4 table | 1, 5 | `test_precedence_table`, two race tests |
| AC3 five orderings | 1-3, 5 | `test_orderings` |
| AC4 journal supersede | 2, 6 | supersede / refused / reopen tests |
| AC5 drain in flight, held back | 2, 3, 6 | mark_drained and drainer tests |
| AC6 SET list | 1, 5 | `test_set_list_is_the_insert_columns_but_three` |

## Risks
- **For STORY-006:** `action_audit.py:383-390` assumes a decisions-only entry "cannot collide with a pending entry". With write-ahead it can: `open` still pending, the close commits directly, then the decisions insert fails -> `append` raises `ValueError` (kept, per binding point 3). Narrow window (recovery before the drain, then a second failure); STORY-006 must handle it. Not changed here.
- A process serving a close whose `open` is pending in ANOTHER live process cannot happen (one request, one process); adoption covers dead ones.
