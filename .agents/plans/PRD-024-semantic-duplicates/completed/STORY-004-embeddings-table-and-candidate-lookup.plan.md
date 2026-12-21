---
story: STORY-004
prd: PRD-024
slug: embeddings-table-and-candidate-lookup
title: "dedup_embeddings table, semantic audit columns, shared prior-query predicates and find_semantic_candidates"
type: NEW_CAPABILITY
complexity: large
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: dedup_embeddings table, semantic audit columns, shared predicates, find_semantic_candidates

> **Orchestrator correction (3.2):** `semantic_similarity` is annotated plainly `Optional[float] = None` (NOT `Optional[Union[int, float]]`, which the sweep would treat as int and never exercise as a float). Extend `_sweep_cases()` in `tests/test_db_resilience_overlay.py` with an `elif base is float:` rule (a set value such as `0.9375` and, when optional, `None`), commented `# PRD-024 STORY-004: first float AuditLog field (semantic_similarity); the sweep's "no rule" failure is the hook for this`. This is a guard extension, allowed. Shared predicates: the plan's option is approved — `find_duplicate_timestamp` stays byte-identical; the containment test is the anti-drift guarantee.

## Summary

Storage only. Add the `dedup_embeddings` table and its two indexes to the one `init_db()` block (like `action_decisions`), append three nullable `semantic_*` columns to `audit_logs` (mapping + CREATE + `AuditLog` + insert SQL + `log_query` kwargs), add one `_PRIOR_QUERY_PREDICATES` constant, and a READ `find_semantic_candidates` returning a frozen `Candidate`. No insert/prune/purge (STORY-005), no reader/`/audit` change.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-004-embeddings-table-and-candidate-lookup.md`
- PRD sections used: 4 Storage, 6.3, 6.5, 9.1, D3, D4, D5, D13, Risk 6 (section 14)
- Systems affected: `app/db/models.py`, `app/db/database.py`, `app/services/audit_logger.py`; tests only elsewhere.

## Design Decisions

- **Shared predicates: the brief's "both interpolate" is impossible for `find_duplicate_timestamp` without editing PRD-018/009 tests.** Two source-scanning tests read its text: `tests/test_db_resilience_overlay.py:194-199` (`re.findall(r'"""(.*?)"""', inspect.getsource(find_duplicate_timestamp))` expects exactly one literal, splits the WHERE on ` AND `, and requires each clause in `_SHAPES`, so a `{_PRIOR_QUERY_PREDICATES}` placeholder would be an unknown clause) and `tests/test_db.py:2614-2621` (normalized SQL `==` the literal `_DEDUP_LOOKUP_SQL`). **Least invasive option (planned):** `find_duplicate_timestamp` stays byte-for-byte as is (literal SQL, existing comment block, `_is_prior_query` cross-reference; its result cannot change). `_PRIOR_QUERY_PREDICATES` is a module constant declared just above it, holding the five predicates, unqualified, in the same order. Only `find_semantic_candidates` interpolates it. No-drift is enforced mechanically by a new test: whitespace-normalized constant is a substring of whitespace-normalized `find_duplicate_timestamp` SQL literal (via `inspect.getsource`, same extraction as the overlay test) AND of the SQL `find_semantic_candidates` actually executes (captured at the connection). Editing a predicate in one place alone fails that test. Orchestrator: if you want the literal truly interpolated, the overlay and `test_db.py` tests need a one-line change each; I did not plan it.
- Constant text: `success = 1 AND was_duplicate_blocked = 0 AND denied_permission IS NULL AND (pattern_action IS NULL OR pattern_action <> 'flag') AND limit_exceeded IS NULL`. The five columns exist only on `audit_logs`, so unqualified is unambiguous in the JOIN. `user_id`/`timestamp` exist on both tables: qualify them (`e.`/`a.`).
- **Float field breaks the overlay sweep.** `_sweep_cases()` (`tests/test_db_resilience_overlay.py:216-235`) iterates every `AuditLog` field and calls `pytest.fail` for a base type other than bool/str/int. `semantic_similarity: Optional[float]` would fail that PRD-018 test. Planned default so it passes unmodified: annotate `semantic_similarity: Optional[Union[int, float]] = None` (the sweep takes the first non-None arg = `int`; runtime behaviour identical; comment citing PRD-024 and why). Alternative for the orchestrator: plain `Optional[float]` plus an `elif base is float` branch in the sweep (a PRD-018 test edit).
- **Journal needs no code.** `audit_journal._fields_of` serialises `dataclasses.fields(AuditLog)` (`app/db/audit_journal.py:143-157`) and `_decode` rebuilds `AuditLog(**obj["audit"])` (`:180`); the drainer re-inserts through `_insert_audit_row`. Appended defaulted fields round-trip automatically; an older journal line lacking them decodes with `None`. Add a test (round trip with the three set). `_is_prior_query` untouched. Rollback note: a journal written by this build holds keys an older build rejects as `undecodable`; acceptable, mention in the report.
- **Readers unchanged (OD6).** `admin.py` builds `/audit` field by field, so nothing is exposed; do NOT add the columns to `_row_to_audit_log` (`database.py:1798`) or the `_SUMMARY_SQL` `json_object` (`:2405-2420`; it would KeyError the decoder and bloat the 100-row summary). Tests read the columns by raw SQL.
- **`Candidate`** is `@dataclass(frozen=True)` in `app/db/models.py` (fields `audit_id:int, timestamp:str, embedding:bytes, veto_hash:str`), so `semantic_duplicates.py` can import it without importing `database`. `timestamp` is `a.timestamp`.
- **Lookup SQL**: `SELECT e.audit_id, a.timestamp, e.embedding, e.veto_hash FROM dedup_embeddings e JOIN audit_logs a ON a.id = e.audit_id WHERE e.user_id = ? AND e.context_hash = ? AND e.model_version = ? AND e.timestamp >= ? AND a.user_id = e.user_id AND {_PRIOR_QUERY_PREDICATES} ORDER BY e.timestamp DESC LIMIT ?`. Params `(user_id, context_hash, model_version, since, limit)`. `embedding` arrives as `bytes` through libSQL; coerce with `bytes(...)`. Ties on `e.timestamp`: add `, e.audit_id DESC` as a deterministic tiebreak (PRD silent; newest first stays true).
- Fail-closed: no catch; `_unit_of_work` already raises `StorageError`.

## Skills In Use

None (`.agents/skills/` has only `frontend-design`).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Table + indexes | `app/db/models.py:448-470, 517-535` | CREATE text with comments; `CREATE ... IF NOT EXISTS` index constants as one-line strings |
| Added columns | `app/db/models.py:78-200` | mapping entries mirrored in `CREATE_AUDIT_LOGS_TABLE` (ends `:55`, `cache_write_tokens INTEGER`) |
| init_db block | `app/db/database.py:1489-1510` | statements in one `_session()`; docstring paragraph per PRD; indexes after their table |
| READ lookup | `app/db/database.py:1726-1774` | `_op(conn)` + `_unit_of_work(name, StatementKind.READ, _op)` |
| Insert | `app/db/database.py:1575-1596, 1638-1704` | column list, `?` count, and tuple order must match; add three after `cache_write_tokens` |
| log_query kwargs | `app/services/audit_logger.py:132, 190` | kwarg default `None`, passthrough into `AuditLog(...)` |
| Tests | `tests/test_db.py:5480-5520` | per-PRD columns in both places, shape, old-DB convergence |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/db/models.py` | UPDATE | `CREATE_DEDUP_EMBEDDINGS_TABLE`, two index constants, three entries in `AUDIT_LOGS_ADDED_COLUMNS` and `CREATE_AUDIT_LOGS_TABLE`, `AuditLog` fields (before `id`), `Candidate`, comment-header mention |
| `app/db/database.py` | UPDATE | import new constants/`Candidate`; init_db statements + docstring paragraph; `_PRIOR_QUERY_PREDICATES`; `find_semantic_candidates`; `_INSERT_AUDIT_LOG_SQL` + `_insert_audit_row` |
| `app/services/audit_logger.py` | UPDATE | three kwargs + passthrough |
| `tests/test_semantic_storage.py` | CREATE | all new tests |
| `tests/test_db_resilience_retry.py` | UPDATE | `"find_semantic_candidates": K.READ` in `_EXPECTED_KINDS` (~`:638`). No change to the `_session`/`get_connection` caller sets (the function goes through `_unit_of_work`) |
| `tests/test_audit_characterization.py` | UPDATE | three names into `FIELDS_ADDED_SINCE` (`:116-132`) |
| `tests/test_migrate_to_turso_cli.py` | UPDATE | `_ddl_columns` expected list `:176-189` gains the three names |
| `tests/test_db.py`, `tests/test_db_resilience_write_id.py` | UPDATE | re-anchor positional tails (Task 7) |

## Tasks

### Task 1: models.py
- **Implement**: `semantic_outcome TEXT`, `semantic_match_id INTEGER`, `semantic_similarity REAL` appended (that order) to `AUDIT_LOGS_ADDED_COLUMNS` and `CREATE_AUDIT_LOGS_TABLE` (add the comma after `cache_write_tokens INTEGER`), with a PRD-024 comment (nullable, no default, not indexed, NULL when mode is off, never exposed). `AuditLog`: three defaulted fields before `id` (`:646-647`; float annotation per Design Decisions). `CREATE_DEDUP_EMBEDDINGS_TABLE` with the exact AC1 column list (`audit_id INTEGER PRIMARY KEY` etc.; comments: no text stored, `veto_hash` meaning, D5 retention, PK is the audit id so no AUTOINCREMENT), `CREATE_DEDUP_EMBEDDINGS_SCOPE_INDEX` (`idx_dedup_embeddings_scope ON dedup_embeddings(user_id, context_hash, timestamp)`), `CREATE_DEDUP_EMBEDDINGS_TS_INDEX` (`idx_dedup_embeddings_ts ON dedup_embeddings(timestamp)`), frozen `Candidate`.
- **Validate**: `.venv/Scripts/python -c "import app.db.models"`

### Task 2: database.py schema
- **Implement**: import the new names (`:39-67`); in `init_db()` after the PRD-023 link index add the CREATE TABLE and two index statements (position not load-bearing: nothing reads them; the added-columns pass for `audit_logs` already runs earlier); add a PRD-024 STORY-004 paragraph to the docstring (new table by CREATE alone; three columns ride `_add_missing_columns`; steady-state cost three `IF NOT EXISTS` no-ops).

### Task 3: audit write path
- **Implement**: append `semantic_outcome, semantic_match_id, semantic_similarity` to `_INSERT_AUDIT_LOG_SQL` (`:1575-1596`), three more `?` (count = column count), and `entry.semantic_*` at the tuple end of `_insert_audit_row` (`:1638`). `log_query`: three `Optional[...] = None` kwargs after `cache_write_tokens` (before `journal_decisions`), passed into `AuditLog(...)`. Every existing call site is unchanged.

### Task 4: predicates + lookup
- **Implement**: `_PRIOR_QUERY_PREDICATES` immediately above `find_duplicate_timestamp` with a comment: shared with the semantic tier (PRD-024 D3, Risk 6), mirrored by `audit_journal._is_prior_query` for the exact tier only, and why `find_duplicate_timestamp` keeps its own literal (the two scanning tests). `find_semantic_candidates(user_id, context_hash, model_version, since, limit) -> list[Candidate]`, docstring citing 6.3, D3, D4, D13 and "the JOIN, not a copy, decides, including a late `mark_audit_log_failed`". Build the SQL once as a module/function-level f-string with the constant; rows -> `Candidate(row["audit_id"], row["timestamp"], bytes(row["embedding"]), row["veto_hash"])`. `_unit_of_work("find_semantic_candidates", StatementKind.READ, _op)`.
- **Mirror**: `database.py:1726-1774`.

### Task 5: tests/test_semantic_storage.py (db tests use `temp_db`; seed `dedup_embeddings` with raw SQL via `get_connection()`; insert audit rows with `insert_audit_log(AuditLog(...))`, read back only after the insert)
Cover: (a) fresh DB and pre-PRD DB (`uninitialized_db` + `_create_pre_prd015_database` pattern at `tests/test_db.py:5500-5520`): table columns (name/type/notnull/pk via `PRAGMA table_info`), both indexes with their column lists (`PRAGMA index_info`), three audit columns nullable, `dflt_value None`, not in any index; second boot a no-op; (b) per-column "declared in both places" and tail-order guard; (c) predicate no-drift (Design Decisions) plus constant text pinned; (d) lookup exclusions, one seeded row each: `success=False`, `was_duplicate_blocked`, `denied_permission`, `pattern_action='flag'` (and `'block'` / NULL pass), `limit_exceeded`, other `user_id` (also embedding row whose `audit_id` points at another user's audit row: `a.user_id = e.user_id`), other `context_hash`, other `model_version`, `e.timestamp < since` (boundary `== since` included), missing audit row (JOIN) returns nothing; (e) ordering newest first, `limit` honoured, `Candidate` fields/types (`bytes` embedding equals what was seeded, frozen); (f) `mark_audit_log_failed` flips a qualifying row out of the result; (g) `log_query`/`AuditLog` persist the three fields when passed, NULL when omitted (raw SQL read; also the journal-drained path: append an `AuditLog` with the three set via `audit_journal`, round trip `_encode`/`_decode`, assert equality); (h) a storage failure on the lookup raises `StorageError` (mirror `test_db.py:2650+`); (i) `/audit` body still lacks the three keys (GET `/audit` via `TestClient` as in `tests/test_audit_router.py`; rows seeded with them set).
- **Validate**: `PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_storage.py`

### Task 6: census guards
- `_EXPECTED_KINDS` entry; `FIELDS_ADDED_SINCE`; migrate `_ddl_columns` list (comments citing PRD-024 STORY-004).

### Task 7: re-anchor positional guards (append of 3 shifts every tail index). Each edited assertion gets a PRD-024 STORY-004 comment.
`tests/test_db.py`: expected column set `:1085-1125` (add three), `names[-32:]` `:2309` (add three before `id`), `names[-27:]` `:3275`, `[-26:-18]` `:3056-3057`, `[-18]` `:3350-3351`, `[-16:-11]` `:5344-5345`, `[-11:-7]` and `[-12]` `:5494-5496`, `[-7:]`/`[-8]`/`names[-8:]` `:5662-5666` (shift by 3, or re-anchor `_PRD022` block to `[-10:-3]`). `tests/test_db_resilience_write_id.py:338-346` (`[-18:]` AuditLog tail). Also grep `tests/` for `-18:`/`-32:` on `AuditLog`/`ADDED_COLUMNS` to catch any other, and any `cache_write_tokens` list. These are PRD-013/020/021/022 guards, not PRD-009/017/018 tests.

## End-to-End Tests
- [ ] Covered by Task 5a (real `init_db()` on the dev server) and 5i (`GET /audit` via `TestClient`).

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
# one pytest call, no full suite (CI runs it); -k for the two big files
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_storage.py \
  tests/test_db_resilience_overlay.py tests/test_db_resilience_retry.py tests/test_audit_characterization.py \
  tests/test_migrate_to_turso_cli.py tests/test_audit_logger.py tests/test_audit_journal.py tests/test_untouched_app.py \
  tests/test_db_resilience_write_id.py tests/test_audit_router.py
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_db.py -k "audit or dedup or prd0 or column or schema or mark_audit"
```

## Acceptance Criteria -> Tasks -> Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 table, indexes, columns, fresh + pre-PRD DB | 1, 2, 5a-b | `tests/test_semantic_storage.py` schema tests |
| AC2 shared constant, exact tier unchanged | 4, 5c | no-drift test; overlay parity + `test_db.py:2614` pass unmodified |
| AC3 exclusions, order, limit, `Candidate` | 4, 5d-e | lookup exclusion/order tests |
| AC4 `mark_audit_log_failed` | 4, 5f | late-flip test |
| AC5 persisted / NULL; journal round trip | 3, 5g | log_query + journal tests |

## Risks
- Float annotation vs overlay sweep (above). Positional re-anchors are mechanical but many; run the `-k` subset, a miss shows in CI. libSQL returns BLOB as bytes: seed with `bytes`.
