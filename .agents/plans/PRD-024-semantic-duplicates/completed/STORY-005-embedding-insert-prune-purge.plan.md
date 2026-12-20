---
story: STORY-005
prd: PRD-024
slug: embedding-insert-prune-purge
title: "insert_dedup_embedding with per-user pruning, boot sweep and full purge when off"
type: NEW_CAPABILITY
complexity: medium
epic_branch: epic/PRD-024-semantic-duplicates
created: 2026-12-19
---

# Plan: insert_dedup_embedding with per-user pruning, boot sweep and full purge when off

## Summary

Add the write/retention half of `dedup_embeddings` in `app/db/database.py`: one retention constant, `insert_dedup_embedding()` (plain INSERT plus per-user prune in one unit), and two statements inside `init_db()`'s single bootstrap `_session()` (full purge when `DUPLICATE_SEMANTIC_MODE == "off"`, else a global sweep by age). Register the new public function in the retry census, extend `tests/test_semantic_storage.py`. No pipeline call site (STORY-008), no new table, no new `_session()` caller.

- Story: `.agents/stories/PRD-024-semantic-duplicates/STORY-005-embedding-insert-prune-purge.md`
- PRD sections used: D5, F5 (line 261), T6 (line 307), 6.3 (line 183), Success criteria (lines 75, 315, 397)
- Systems affected: `app/db/database.py`, two test files

## Design Decisions (binding, from the orchestrator)

- **Constant**: `_DEDUP_EMBEDDING_RETENTION = timedelta(hours=25)` in `database.py`, comment cites PRD-024 D5 ("24 h window + 1 h slack"); used by both the per-user prune and the boot sweep. Place it next to `_PRIOR_QUERY_PREDICATES` (`database.py:1755`) so the lookup and retention sit together. `timedelta` is already imported (`database.py:14`).
- **Timestamp format**: verified. `_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"` (`database.py:76`), the same string `audit_logger.py:15,148` stamps on `audit_logs.timestamp`, and what `find_semantic_candidates`' `since` compares against (`database.py:1768`, `e.timestamp >= ?`). Fixed-width UTC text, so `<` is lexicographically correct. The cutoff strings are built with `strftime(_TIMESTAMP_FORMAT)`.
- **`insert_dedup_embedding(audit_id, user_id, context_hash, timestamp, model_version, veto_hash, embedding: bytes) -> None`**: the cutoff is computed BEFORE the unit (retry-stable, per `_unit_of_work` docstring `database.py:1212-1215`) as `(datetime.strptime(timestamp, _TIMESTAMP_FORMAT) - retention).strftime(...)`. No clock read; a malformed `timestamp` raises `ValueError` (a caller bug, not a storage fault). Inside `_op`: `INSERT INTO dedup_embeddings (...) VALUES (...)` (no OR REPLACE/IGNORE, so a duplicate `audit_id` raises), then `DELETE FROM dedup_embeddings WHERE user_id = ? AND timestamp < ?` (the `user_id` equality is the only guard against touching others' rows; served by `idx_dedup_embeddings_scope`). Both in ONE `_unit_of_work("insert_dedup_embedding", StatementKind.NON_IDEMPOTENT, _op)`, so one transaction: a failed DELETE rolls the INSERT back.
  - Kind: `NON_IDEMPOTENT`, like `append_chat_message` (`database.py:3410`): a replay after an unknown outcome would hit the primary key and look like a bug, so it is retried only when the failure proves the first attempt did not run (`StatementKind` docstring `database.py:935-947`). A duplicate `audit_id` is a `STATEMENT` failure: raised on the first attempt, translated to `StorageError` by `_translated()` (`_CONSTRAINT`, `database.py:575`).
  - No logging, no swallowing: faults surface as the module's `StorageError` (`StorageUnavailableError` for infrastructure failures). Fail-open is STORY-008's. Docstring says: cutoff derives from the row's own `timestamp`, never touches other users, never logs `embedding`/`veto_hash` (brief: T7).
- **`init_db()`** (`database.py:1401-1524`): after `CREATE_DEDUP_EMBEDDINGS_TS_INDEX` (line 1524), still inside the same `with _session() as conn:` block, add:
  - `settings.DUPLICATE_SEMANTIC_MODE == "off"` -> `conn.execute("DELETE FROM dedup_embeddings")`
  - else -> `conn.execute("DELETE FROM dedup_embeddings WHERE timestamp < ?", (cutoff,))` with `cutoff = (datetime.now(timezone.utc) - _DEDUP_EMBEDDING_RETENTION).strftime(_TIMESTAMP_FORMAT)`, served by `idx_dedup_embeddings_ts`.
  - Both idempotent; two instances booting at once both delete a subset of the same rows, harmless. The block is already skipped when `DB_BOOTSTRAP_ENABLED` is false (`database.py:1496-1497` returns first), so no extra gate. `init_db` has no `now` parameter and the module already reads `datetime.now(timezone.utc)` directly (`database.py:2779, 3078, 3205, 3368, 3792`). Clock guards found: only `tests/test_usage_limits.py:403-406`, which scans `app/services/usage_limits.py`, not `database.py`. Nothing blocks the clock read; compute `cutoff` inside the `else` branch only (off path reads no clock).
  - Extend the `init_db` docstring with a "PRD-024 STORY-005" paragraph (mirror the STORY-004 one at lines 1488-1494).
- Mode compare is `== "off"` (the validator makes `DUPLICATE_SEMANTIC_MODE` a closed str, `config.py:547,774`).

## Skills In Use

None (`.agents/skills/` holds only `frontend-design`, not applicable).

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Writer with a unit | `database.py:3396-3410` (`append_chat_message`) | `def _op(conn)` closure + `return _unit_of_work("<own name>", StatementKind.NON_IDEMPOTENT, _op)` |
| Sibling reader | `database.py:1827-1859` (`find_semantic_candidates`) | Docstring style citing PRD-024 sections; no catch |
| Cutoff string | `database.py:3790-3793` (`_link_since`) | `(current - timedelta(...)).strftime(_TIMESTAMP_FORMAT)` |
| Boot block | `database.py:1521-1524` | Comment `# PRD-024 STORY-00N:` then `conn.execute(...)` |
| Census | `tests/test_db_resilience_retry.py:629-639, 735-737` | `_EXPECTED_KINDS` row + count bump with a dated comment |
| Fault tests | `tests/test_db_resilience_faults.py:40` imports from `tests.db_faults`; fixture `faulty_db` (`tests/conftest.py:872`) | `faulty_db.add(Fault(text, sql="INSERT INTO DEDUP_EMBEDDINGS"))` (sql is a normalised-uppercase prefix, `db_faults.py:100-105`); text constants `UNRECOGNISED`, `CONNECT_REFUSED` (`db_faults.py:54-77`) |
| Seeding | `tests/test_semantic_storage.py:48-77` (`_audit`, `_embed`, raw `get_connection`) | Seed old rows with `_embed(..., timestamp=...)` and read back with raw SELECT |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `app/db/database.py` | UPDATE | Retention constant, `insert_dedup_embedding`, two `init_db` statements + docstring paragraph |
| `tests/test_db_resilience_retry.py` | UPDATE | Census (see Task 2) |
| `tests/test_semantic_storage.py` | UPDATE | New tests per AC (Task 3) |

## Tasks

### Task 1: database.py
- Add `_DEDUP_EMBEDDING_RETENTION` (+ comment citing D5/F5/T6) beside `_PRIOR_QUERY_PREDICATES`; add `insert_dedup_embedding` right after `find_semantic_candidates` (`database.py:1859`); edit `init_db` (docstring + two statements after line 1524).
- Validate: `.venv/Scripts/python -c "from app.main import app; print('OK')"`

### Task 2: census guards (only these need edits; verified by reading)
- `tests/test_db_resilience_retry.py`: add `"insert_dedup_embedding": K.NON_IDEMPOTENT,  # PRD-024 STORY-005 (D5, F5)` to `_EXPECTED_KINDS` (after line 639); bump `assert len(_EXPECTED_KINDS) == 46` to 47 (line 736) and add the comment line `# PRD-024 STORY-005: 46 -> 47 with insert_dedup_embedding.` (after line 735). `_EXEMPT` is unchanged (`init_db` is already there, line 701). `test_nothing_opens_a_session_outside_the_unit_and_the_boot_path` (line 777) is unchanged: the new function uses `_unit_of_work`, `init_db` already opens the one session. `_PER_CALL_KIND` is unchanged (literal kind).
- Checked and needing NO edit: `tests/test_db.py:1986` signature snapshot covers only the audit readers/counters, not writers; `test_db.py:3773/3873/3998` assert `len(connections) == 2` and statement ORDER by `.index()`, not totals (the DELETE adds a statement to the same session, so the count of connections is unchanged); no `len(statements)` assertion targets `init_db` (the hits at `test_db.py:1923,1929` are `summary_snapshot`, `5265` is `check_database_reachable`). `tests/test_action_audit.py:265-267` and `tests/test_two_instance_smoke.py:867` list objects/tables, and this story adds none. The implementer should still run those three files with `-k` to confirm (see Validation).

### Task 3: tests in `tests/test_semantic_storage.py` (new section `# --- STORY-005: insert, prune, purge`)
Helpers: a small `_embedding_ids()` returning `{audit_id}` from a raw `SELECT audit_id FROM dedup_embeddings`; timestamps built from the real clock (`datetime.now(timezone.utc) - timedelta(hours=...)` via `database._TIMESTAMP_FORMAT`), so no clock patching; audit rows from `_audit()`. Mode: `monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_MODE", "shadow"|"off")` then call `init_db()` again on `temp_db`.
- insert stores the row with all seven values (read back raw; `embedding` bytes equal).
- insert prunes the caller's rows older than 25 h in the same call; a row at 24 h and a row at 26 h: the first stays, the second goes. Boundary: row exactly at `timestamp - 25 h` stays (`<` strict).
- other user's old (30 h) row untouched by that insert.
- prune cutoff derives from the argument: insert with `timestamp` = 3 days ago deletes the same user's rows older than (that - 25 h) only and keeps newer ones (proves "no clock read").
- duplicate `audit_id` raises `StorageError` and the first row is unchanged (`pytest.raises(StorageError)`).
- storage fault: `faulty_db.add(Fault(UNRECOGNISED, sql="INSERT INTO DEDUP_EMBEDDINGS"))` -> `StorageError`; plus a DELETE fault (`sql="DELETE FROM DEDUP_EMBEDDINGS"`, `times=3` to outlast the retry budget if it is classified retryable) leaves NO new row (transaction rolled back, proves one unit). Check `tests/test_db_resilience_faults.py` for how a STATEMENT-class vs unknown fault is classified before choosing `times`.
- `init_db()` with mode `shadow` deletes old rows of several users and keeps newer ones; with `enforce` too (parametrize).
- `init_db()` with mode `off` empties the table (old and new rows, several users).
- `init_db()` with `DB_BOOTSTRAP_ENABLED=False` touches nothing (rows stay even with mode off), mirroring `test_db.py:4013`.
- Source/shape pin: `database._DEDUP_EMBEDDING_RETENTION == timedelta(hours=25)` (a one-line test).
- Mirror: existing section style and `temp_db` use at `tests/test_semantic_storage.py:246-330`.

## End-to-End Tests
- [ ] No route changes; the E2E for this story is the boot test: `init_db()` on a populated `temp_db` for each mode (Task 3). No `chat_ui/` change.

## Validation

```bash
.venv/Scripts/python -c "from app.main import app; print('OK')"
# one pytest call, DB server harness-libsql-dev on :8080
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_semantic_storage.py tests/test_db_resilience_retry.py tests/test_untouched_app.py
# then, separately and with -k (test_db.py alone is ~12 min):
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_db.py -k "init_db or bootstrap or guard"
PYTHONUTF8=1 .venv/Scripts/python -m pytest -q -p no:cacheprovider tests/test_action_audit.py tests/test_two_instance_smoke.py -k "init_db or both_instances or pre_prd"
```

## Acceptance Criteria -> Tasks -> Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 insert stores + prunes same user's >25 h, others untouched | 1, 3 | `test_semantic_storage.py::test_insert_*` (stores, prunes, other-user untouched, arg-derived cutoff, boundary) |
| AC2 boot sweep, mode != off | 1, 3 | `test_semantic_storage.py::test_init_db_sweeps_old_rows_when_the_mode_is_on` (shadow/enforce) |
| AC3 purge when off | 1, 3 | `test_semantic_storage.py::test_init_db_purges_everything_when_off` |
| AC4 storage fault -> StorageError | 1, 3 | `test_semantic_storage.py::test_a_storage_fault_on_the_insert_raises_storage_error` (+ rollback and duplicate-id tests) |
| Census | 2 | `test_db_resilience_retry.py::test_the_table_covers_the_modules_public_functions` and `..._runs_one_unit_of_its_own_name_and_kind` |

Plus: all tasks completed, validation passes, follows existing patterns.

## Risks

- `_unit_of_work` retry of `NON_IDEMPOTENT` after OUTCOME_UNKNOWN is refused, so an unknown-outcome insert surfaces as `StorageError` (fine: fail-open is STORY-008).
- The sweep runs on every Reflex hot-reload import (like the other boot statements): one cheap indexed DELETE, idempotent.
- Wall-clock skew between instances only shifts the cutoff by seconds against a 1 h slack.
