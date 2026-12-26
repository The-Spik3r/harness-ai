---
story: STORY-003
prd: PRD-025
slug: audit-columns-and-summary
title: "Five audit columns, the stream-state index, and the failed-attempts rule"
type: ENHANCEMENT
complexity: medium
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-26
---

# Plan: Five audit columns, the stream-state index, and the failed-attempts rule

## Summary

Add five nullable `audit_logs` columns, their `AuditLog` fields and one index; carry them through insert, row mapper, summary JSON and (by dataclass introspection) the journal; stop `/stats` counting `open` rows as failed attempts. Nothing writes a non-NULL value yet, so behaviour is 0.6.0's (D13).

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-003-audit-columns-and-summary.md`
- PRD sections used: §4 (Schema), 6.4, 6.5, 6.10, 10
- Systems affected: `app/db/models.py`, `app/db/database.py`, tests

## Design Decisions

- "The five AuditLog fields are Optional with default None, appended after the PRD-024 fields in the same order everywhere (dataclass, CREATE TABLE, ADDED_COLUMNS, INSERT column list, value tuple, row mapper): stream_state, released_at, stream_owner, reasoning_hash, reasoning_chars." In the dataclass they sit before `id`. The row mapper does not read `semantic_*` today (`database.py:2075-2082` ends at `cache_write_tokens`), so there they follow it; do not add `semantic_*`.
- `_SUMMARY_SQL`'s `json_object` gains the five keys, or the mapper raises `KeyError`. 50 pairs become 55 (110 args); a 55-pair `json_object` was run on server A and works.
- "make the column list one tuple constant (_AUDIT_LOG_INSERT_COLUMNS) that _INSERT_AUDIT_LOG_SQL is built from" (57 names). The text stays equivalent modulo whitespace: still starts `INSERT INTO audit_logs (`, same order, one `?` per column. Recorders match the normalised prefix (`tests/db_faults.py:132-136`, `tests/test_db_resilience_write_id.py:68`). **No guard pins the literal** (`_INSERT_AUDIT_LOG_SQL` appears nowhere under `tests/`), so no literal is kept. The value tuple in `_insert_audit_row` stays hand-written. STORY-004 derives its `SET` list from the tuple.
- Index: `CREATE_AUDIT_LOGS_STREAM_STATE_INDEX` in `models.py`, non-unique, `IF NOT EXISTS`, executed in `init_db()` **after** `_add_missing_columns(conn, "audit_logs", …)`: the same mechanism as the write_id index (`database.py:1509-1511`).
- `_FAILED_ATTEMPTS_WHERE` gains `AND (stream_state IS NULL OR stream_state <> 'open')`. It feeds both `_count_failed_attempts` (`database.py:2340`) and `_SUMMARY_SQL` (`:2671`).
- No `CHECK` on `stream_state` (same as `provider_trust`); the vocabulary `open|closed|incomplete` is documented in the comment.
- `_PRIOR_QUERY_PREDICATES`, `find_duplicate_timestamp` and `audit_journal._is_prior_query` are not touched. `_ON_WRITE_ID_CONFLICT` stays `DO NOTHING` (STORY-004).

### Journal compatibility (no code change in `audit_journal.py`)

- `_encode` serialises every dataclass field (`audit_journal.py:143-156`), so the five survive.
- A 0.6.0 line lacks them; `AuditLog(**obj["audit"])` (`:180`) takes the `None` defaults.
- Unknown fields, today: `TypeError` → `undecodable` (`:183-184`) → the **whole file** is left on disk, one `journal file left on disk … reason=undecodable` error, `held_back_files` +1 (`:563-565`, `:617-622`); none of its entries is drained.
- **Rollback 0.7 → 0.6:** every 0.7 line carries the five keys, `null` included, even with all switches off. 0.6.0 therefore cannot drain any entry still pending at rollback; the file waits untouched until 0.7 runs again. Drain the journal (`entries == 0` on `/storage/status`) before rolling back. Same as every earlier added field. Report to the orchestrator for STORY-015's docs.
- Also for STORY-015: under 0.6.0 the extra columns are ignored, but leftover `open` rows count as failed attempts.

### Readers of `success = 0` / `attempt IS NOT NULL`

| Reader | Verdict for an `open` row |
|---|---|
| `_FAILED_ATTEMPTS_WHERE` (`/stats`, summary, fallback read) | **fixed here** |
| `successful_queries`, `success_rate` (`routers/admin.py:373-374`, console) | no change (PRD 6.5): not a success yet but in `total`, so the rate dips while a stream is live |
| `_FALLBACK_ANSWERS_WHERE`, `_ANSWERS_BY_PROVIDER_WHERE` | `success = 1`: excluded already |
| Provider status (`services/upstream/health.py:72-164`) | in-process counters, reads no rows |
| `derive_verdict` (`chat_ui/chat_ui/admin_formatting.py:198`, admin Register) | would show `fault`; **STORY-012** marks OPEN/INCOMPLETE. No change here |
| `GET /audit` `success` (`routers/admin.py`) | reads `false`; `stream_state` arrives in STORY-012 |
| total / unique users / top users / models / PII / token sums | count rows or values, no failure meaning |
| `find_duplicate_timestamp`, semantic lookup, `_is_prior_query` | need success: excluded already (D4) |
| `mark_audit_log_failed` (`database.py:1992`) | writer by id, not a reader |

## Skills In Use

none beyond the repo commands (`skills: []`).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Column + comment | `app/db/models.py:174-198` | `# PRD-0NN STORY-0NN (Dn)` block, NULL-is-truth sentence |
| Fields | `app/db/models.py:688-694` | appended before `id` with a comment |
| Index | `app/db/models.py:230-240`, `database.py:1511` | constant + execute after the column pass |
| Summary keys | `app/db/database.py:2555-2567`, `:2625-2633` | comment: keys, no new `?`, tuple unchanged |
| Legacy-DB test | `tests/test_semantic_storage.py:154-174` | raw legacy CREATE, `init_db()` twice |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/db/models.py` | UPDATE | CREATE, ADDED_COLUMNS, index, `AuditLog` |
| `app/db/database.py` | UPDATE | column tuple, values, mapper, summary, WHERE, `init_db` |
| `tests/test_audit_stream_columns.py` | CREATE | AC1-AC5 |
| `tests/test_db.py`, `test_semantic_storage.py`, `test_db_resilience_write_id.py`, `test_audit_characterization.py`, `test_migrate_to_turso_cli.py`, `test_action_audit.py` | UPDATE | inventory guards only |

Do **not** touch `storage_counters`, config or schemas (STORY-002 runs in parallel), `audit_logger.py` (STORY-004), routers or `chat_ui/` (STORY-012).

## Tasks

### Task 1: Schema and model (`app/db/models.py`)
- In `CREATE_AUDIT_LOGS_TABLE` add, one per line after `semantic_similarity REAL` (add its comma): `stream_state TEXT`, `released_at TEXT`, `stream_owner TEXT`, `reasoning_hash TEXT`, `reasoning_chars INTEGER`. One per line matters: `_declared_columns` (`tests/test_db.py:2131`) parses by line.
- Same five, same order, at the end of `AUDIT_LOGS_ADDED_COLUMNS` (no default, no backfill).
- `CREATE_AUDIT_LOGS_STREAM_STATE_INDEX`: `idx_audit_logs_stream_state ON audit_logs(stream_state, released_at)`.
- `AuditLog`: five `Optional[...] = None` fields between `semantic_similarity` and `id`.
- **Validate**: the import check below.

### Task 2: Storage (`app/db/database.py`)
- `_AUDIT_LOG_INSERT_COLUMNS` tuple (the 52 names at `:1613-1629` + five); build `_INSERT_AUDIT_LOG_SQL` with `", ".join(...)` and `", ".join("?" * len(...))`, with a comment citing PRD-025 D2.
- Append the five values after `entry.semantic_similarity` (`:1740`).
- `_row_to_audit_log`: five `row["…"]` reads after `cache_write_tokens`; `_SUMMARY_SQL`: five `'k', k` pairs after `'cache_write_tokens'` (mind the closing `))`), plus one comment line above.
- `_FAILED_ATTEMPTS_WHERE` and its comment (`:2319-2326`).
- `init_db()`: import the index constant, execute it after the write_id index, add a short docstring paragraph (PRD-025 STORY-003).
- **Validate**: Task 3 tests.

### Task 3: New tests (`tests/test_audit_stream_columns.py`)
- Names in the AC table. Fixtures `temp_db`, `uninitialized_db`, `db_connect`.
- Legacy DB = `CREATE_AUDIT_LOGS_TABLE` with the five lines filtered out, one seeded row.
- Round trip uses a distinct value per field and compares `get_audit_log`, `list_audit_logs` and `summary_snapshot().rows`; assert `errors == {}`.
- Column tuple test: tuple equals `PRAGMA table_info` names minus `id` as a set, and its last five are the new names; `?` count equals `len(tuple)`.
- 0.6.0 line: `audit_journal._encode` an entry, drop the five keys, recompute `sha256` with `_checksum`, `_decode` → reason `None`. Also pin an unknown key → `undecodable`.

### Task 4: Inventory guards (each edit with a `# PRD-025 STORY-003` comment)
- `tests/test_db.py`: field lists `:2315` (`[-35:]`→`[-40:]`), `:3294` (`[-30:]`→`[-35:]`), `:5711` (`[-11:]`→`[-16:]`), each gaining the five names before `id`; column slices shift by 5 at `:3065-3066` (`[-34:-26]`), `:3371-3372` (`[-26]`), `:5375-5376` (`[-24:-19]`), `:5532-5534` (`[-19:-15]`, `[-20]`), `:5707-5709` (`[-15:-8]`, `[-16]`); append five `ALTER TABLE` strings after `semantic_similarity REAL` at `:3125` and `:3418`.
- `tests/test_db_resilience_write_id.py`: five ALTERs after `:253`; `:350` `[-21:]`→`[-26:]` + names.
- `tests/test_semantic_storage.py:181-184`: `[-8:-5]` for both column lists; `names[-9:]` = semantic three + five + `id`.
- `tests/test_audit_characterization.py:~134` `FIELDS_ADDED_SINCE` and `tests/test_migrate_to_turso_cli.py:~181` DDL column list: add five.
- `tests/test_action_audit.py:250-270`: add `("index", "idx_audit_logs_stream_state")`.
- No test is renamed. If a guard not listed fails, extend it only if it is an inventory; otherwise report.

## End-to-End Tests

- [ ] Upgrade path on server A: legacy table → `init_db()` twice (AC1 test).
- [ ] `tests/test_stats_router.py` (drives `/stats` via `TestClient`) and `tests/test_two_instance_smoke.py` pass unchanged.

## Validation

Form of the brief (WT_PYTHON, cwd WT_DIR, own servers, `PYTHONUTF8=1`). No full suite. `tests/test_db.py` is slow: run it on one server and the rest on the other, at once.

```bash
"$WT_PYTHON" -c "from app.main import app; print('OK')"
# half A
"$WT_PYTHON" -m pytest -q -p no:cacheprovider tests/test_db.py
# half B
"$WT_PYTHON" -m pytest -q -p no:cacheprovider tests/test_audit_stream_columns.py \
  tests/test_semantic_storage.py tests/test_db_resilience_write_id.py tests/test_db_resilience_overlay.py \
  tests/test_db_resilience_retry.py tests/test_db_resilience_breaker.py tests/test_audit_journal.py \
  tests/test_audit_characterization.py tests/test_migrate_to_turso_cli.py tests/test_action_audit.py \
  tests/test_stats_router.py tests/test_audit_router.py tests/test_reporting_invariance.py \
  tests/test_two_instance_smoke.py tests/test_untouched_app.py
```

## Acceptance Criteria → Tasks → Tests

Tests are in `tests/test_audit_stream_columns.py` unless named.

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 upgrade, index, idempotent | 1, 2 | `test_a_pre_prd025_database_converges_and_a_second_boot_changes_nothing` (types, notnull 0, no default, old row NULL, index columns, second boot: no ALTER, same schema), `test_fresh_database_has_the_columns_and_index` |
| AC2 round trip / NULL | 2 | `test_the_five_fields_round_trip_on_every_read_shape`, `test_a_row_that_sets_none_stores_null`, `test_the_insert_is_built_from_one_column_tuple` |
| AC3 journal | 1 | `test_the_five_fields_survive_the_journal`, `test_a_0_6_0_journal_line_decodes_with_none`, `test_an_unknown_journal_field_is_undecodable` |
| AC4 failed attempts | 2 | `test_an_open_row_is_not_a_failed_attempt` (open, incomplete, closed-failed, legacy → 3, batched and standalone) |
| AC5 duplicate rule untouched | — | `tests/test_semantic_storage.py::test_prior_query_predicates_text_is_pinned`, `tests/test_db.py::test_find_duplicate_timestamp_sql_is_the_planned_shape` (both unedited), new `test_an_open_row_is_never_a_prior_query` (SQL and journal overlay); `git diff` shows no change to those functions |

## Risks

- `test_db.py` slice arithmetic: line numbers above are from `deed4ad`; verify each by running.
- A larger journal line could move a byte-limit assertion in `test_audit_journal.py`; report rather than retune silently.
