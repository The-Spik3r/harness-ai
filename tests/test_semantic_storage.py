"""PRD-024 STORY-004: the `dedup_embeddings` table, the three `semantic_*` audit
columns, the shared prior-query predicates and `find_semantic_candidates`.

Storage only: nothing here inserts an embedding through application code (that
is STORY-005), so rows are seeded with raw SQL. Every read-back follows the
insert that creates the row.
"""

import dataclasses
import inspect
import re

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db import audit_journal, database
from app.db.database import (
    find_semantic_candidates,
    get_connection,
    init_db,
    insert_audit_log,
    mark_audit_log_failed,
)
from app.db.errors import StorageError
from app.db.models import (
    AUDIT_LOGS_ADDED_COLUMNS,
    CREATE_AUDIT_LOGS_TABLE,
    CREATE_DEDUP_EMBEDDINGS_SCOPE_INDEX,
    CREATE_DEDUP_EMBEDDINGS_TABLE,
    CREATE_DEDUP_EMBEDDINGS_TS_INDEX,
    AuditLog,
    Candidate,
)
from app.main import app

_SEMANTIC_COLUMNS = {
    "semantic_outcome": "TEXT",
    "semantic_match_id": "INTEGER",
    "semantic_similarity": "REAL",
}
_USER = "ana@empresa.com"
_SINCE = "2026-12-18T10:00:00Z"
_INSIDE = "2026-12-18T12:00:00Z"
# log_query's two required keyword-only flags (PRD-021).
_REQUIRED = {"streamed_realtime": False, "reasoning_shown": False}


# --- helpers ---------------------------------------------------------------------


def _audit(**fields) -> int:
    row = {"timestamp": _INSIDE, "user_id": _USER, "prompt_hash": "h", **fields}
    return insert_audit_log(AuditLog(**row))


def _embed(
    audit_id,
    *,
    user_id=_USER,
    context_hash="ctx",
    model_version="m1",
    embedding=b"\x01\x02\x03\x04",
    veto_hash="veto",
    timestamp=_INSIDE,
) -> None:
    with get_connection() as conn:
        conn.execute(
            "INSERT INTO dedup_embeddings "
            "(audit_id, user_id, context_hash, model_version, embedding, veto_hash, timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (audit_id, user_id, context_hash, model_version, embedding, veto_hash, timestamp),
        )
        conn.commit()


def _lookup(*, user_id=_USER, context_hash="ctx", model_version="m1", since=_SINCE, limit=10):
    return find_semantic_candidates(user_id, context_hash, model_version, since, limit)


def _table_info(table):
    with get_connection() as conn:
        return {row["name"]: row for row in conn.execute(f"PRAGMA table_info({table})")}


def _index_columns(index):
    with get_connection() as conn:
        rows = conn.execute(f"PRAGMA index_info({index})").fetchall()
    return [row["name"] for row in sorted(rows, key=lambda r: r["seqno"])]


def _norm(sql: str) -> str:
    return " ".join(sql.split())


def _declared(ddl: str) -> list[str]:
    body = ddl.split("(", 1)[1].rsplit(")", 1)[0]
    return [line.strip().split()[0] for line in body.splitlines() if line.strip()]


def _raw_semantic(audit_id):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT semantic_outcome, semantic_match_id, semantic_similarity "
            "FROM audit_logs WHERE id = ?",
            (audit_id,),
        ).fetchone()
    return (row["semantic_outcome"], row["semantic_match_id"], row["semantic_similarity"])


# --- AC1: schema -----------------------------------------------------------------


def _assert_embeddings_schema():
    info = _table_info("dedup_embeddings")
    shape = {
        name: (row["type"], bool(row["notnull"]), bool(row["pk"])) for name, row in info.items()
    }
    assert shape == {
        "audit_id": ("INTEGER", False, True),
        "user_id": ("TEXT", True, False),
        "context_hash": ("TEXT", True, False),
        "model_version": ("TEXT", True, False),
        "embedding": ("BLOB", True, False),
        "veto_hash": ("TEXT", True, False),
        "timestamp": ("TEXT", True, False),
    }
    assert _index_columns("idx_dedup_embeddings_scope") == ["user_id", "context_hash", "timestamp"]
    assert _index_columns("idx_dedup_embeddings_ts") == ["timestamp"]


def _assert_semantic_audit_columns():
    info = _table_info("audit_logs")
    for name, ddl in _SEMANTIC_COLUMNS.items():
        assert info[name]["type"] == ddl
        assert info[name]["notnull"] == 0
        assert info[name]["dflt_value"] is None
    with get_connection() as conn:
        indexed = {
            col["name"]
            for idx in conn.execute("PRAGMA index_list(audit_logs)").fetchall()
            for col in conn.execute(f"PRAGMA index_info({idx['name']})").fetchall()
        }
    assert not indexed & set(_SEMANTIC_COLUMNS)


def test_fresh_database_has_the_table_indexes_and_columns(temp_db):
    _assert_embeddings_schema()
    _assert_semantic_audit_columns()


def test_a_pre_prd024_database_converges_and_a_second_boot_is_a_no_op(
    uninitialized_db, db_connect
):
    legacy = db_connect(uninitialized_db)
    legacy.execute(
        "CREATE TABLE audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, "
        "timestamp TEXT NOT NULL, user_id TEXT NOT NULL, prompt_hash TEXT NOT NULL)"
    )
    legacy.execute(
        "INSERT INTO audit_logs (timestamp, user_id, prompt_hash) VALUES (?, ?, ?)",
        (_INSIDE, _USER, "h"),
    )
    legacy.commit()

    init_db()

    _assert_embeddings_schema()
    _assert_semantic_audit_columns()
    assert _raw_semantic(1) == (None, None, None)  # no backfill
    init_db()  # idempotent
    _assert_embeddings_schema()


def test_semantic_columns_are_declared_in_both_places_and_last_before_id():
    for name, ddl in _SEMANTIC_COLUMNS.items():
        assert AUDIT_LOGS_ADDED_COLUMNS[name] == ddl
        assert f"{name} {ddl}" in CREATE_AUDIT_LOGS_TABLE
    assert list(AUDIT_LOGS_ADDED_COLUMNS)[-3:] == list(_SEMANTIC_COLUMNS)
    assert _declared(CREATE_AUDIT_LOGS_TABLE)[-3:] == list(_SEMANTIC_COLUMNS)
    names = [f.name for f in dataclasses.fields(AuditLog)]
    assert names[-4:] == [*_SEMANTIC_COLUMNS, "id"]


def test_the_table_and_index_ddl_are_idempotent_and_hold_no_text_column():
    for ddl in (
        CREATE_DEDUP_EMBEDDINGS_TABLE,
        CREATE_DEDUP_EMBEDDINGS_SCOPE_INDEX,
        CREATE_DEDUP_EMBEDDINGS_TS_INDEX,
    ):
        assert "IF NOT EXISTS" in ddl
    assert "AUTOINCREMENT" not in CREATE_DEDUP_EMBEDDINGS_TABLE.upper()


# --- AC2: the shared predicates --------------------------------------------------

_PREDICATES = (
    "success = 1 AND was_duplicate_blocked = 0 AND denied_permission IS NULL "
    "AND (pattern_action IS NULL OR pattern_action <> 'flag') AND limit_exceeded IS NULL"
)


def test_prior_query_predicates_text_is_pinned():
    assert database._PRIOR_QUERY_PREDICATES == _PREDICATES


def test_the_exact_tier_literal_contains_the_shared_predicates():
    (sql,) = re.findall(r'"""(.*?)"""', inspect.getsource(database.find_duplicate_timestamp), re.S)
    assert database._PRIOR_QUERY_PREDICATES in _norm(sql)


def test_the_semantic_lookup_executes_the_shared_predicates(temp_db, monkeypatch):
    statements: list[str] = []
    real = database.get_connection

    class _Recording:
        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, *exc_info):
            return self._conn.__exit__(*exc_info)

        def execute(self, sql, *parameters):
            statements.append(sql)
            return self._conn.execute(sql, *parameters)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(database, "get_connection", lambda: _Recording(real()))

    assert _lookup() == []

    executed = [_norm(s) for s in statements if "dedup_embeddings" in s]
    assert len(executed) == 1, statements
    assert database._PRIOR_QUERY_PREDICATES in executed[0]


# --- AC3: exclusions, order, limit, Candidate ------------------------------------


def test_a_qualifying_row_is_returned_as_a_candidate(temp_db):
    audit_id = _audit()
    _embed(audit_id, embedding=bytes(range(16)), veto_hash="abc")

    (candidate,) = _lookup()

    assert candidate == Candidate(audit_id, _INSIDE, bytes(range(16)), "abc")
    assert type(candidate.embedding) is bytes
    with pytest.raises(dataclasses.FrozenInstanceError):
        candidate.audit_id = 2  # type: ignore[misc]


@pytest.mark.parametrize(
    "fields",
    [
        {"success": False},
        {"was_duplicate_blocked": True},
        {"denied_permission": "query:submit"},
        {"pattern_action": "flag"},
        {"limit_exceeded": "daily_tokens"},
    ],
    ids=["failure", "duplicate-block", "denial", "pattern-flag", "limit"],
)
def test_a_row_the_exact_tier_excludes_is_not_a_candidate(temp_db, fields):
    _embed(_audit(**fields))

    assert _lookup() == []


@pytest.mark.parametrize("pattern_action", ["block", None])
def test_block_and_null_pattern_actions_still_qualify(temp_db, pattern_action):
    audit_id = _audit(pattern_action=pattern_action)
    _embed(audit_id)

    assert [c.audit_id for c in _lookup()] == [audit_id]


def test_scope_never_widens(temp_db):
    mine = _audit()
    theirs = _audit(user_id="bob@empresa.com")
    _embed(mine, context_hash="other-ctx")
    _embed(_audit(), model_version="m2")
    _embed(_audit(), timestamp="2026-12-18T09:59:59Z")  # one second before the window
    _embed(theirs, user_id="bob@empresa.com")
    # An embedding row claiming the caller, whose audit row is another user's.
    _embed(_audit(user_id="carla@empresa.com"))
    # An embedding whose audit row does not exist matches nothing.
    _embed(999_999)

    assert _lookup() == []


def test_the_window_boundary_is_included(temp_db):
    audit_id = _audit()
    _embed(audit_id, timestamp=_SINCE)

    assert [c.audit_id for c in _lookup()] == [audit_id]


def test_newest_first_with_audit_id_as_the_tiebreak_and_limit_honoured(temp_db):
    older = _audit()
    newer = _audit()
    tied_low = _audit()
    tied_high = _audit()
    _embed(older, timestamp="2026-12-18T11:00:00Z")
    _embed(newer, timestamp="2026-12-18T13:00:00Z")
    _embed(tied_low, timestamp="2026-12-18T12:30:00Z")
    _embed(tied_high, timestamp="2026-12-18T12:30:00Z")

    assert [c.audit_id for c in _lookup()] == [newer, tied_high, tied_low, older]
    assert [c.audit_id for c in _lookup(limit=2)] == [newer, tied_high]


# --- AC4: a late mark_audit_log_failed -------------------------------------------


def test_a_late_failure_flip_removes_the_row_from_the_result(temp_db):
    keep = _audit()
    flip = _audit()
    _embed(keep)
    _embed(flip)
    assert {c.audit_id for c in _lookup()} == {keep, flip}

    mark_audit_log_failed(flip, "action audit failed")

    assert [c.audit_id for c in _lookup()] == [keep]


# --- AC5: persisted, NULL by default, journal round trip -------------------------


def test_audit_log_persists_the_semantic_fields_when_set(temp_db):
    audit_id = _audit(semantic_outcome="match", semantic_match_id=7, semantic_similarity=0.9375)

    assert _raw_semantic(audit_id) == ("match", 7, 0.9375)


def test_audit_log_leaves_the_semantic_fields_null_when_omitted(temp_db):
    assert _raw_semantic(_audit()) == (None, None, None)


def test_log_query_forwards_the_semantic_fields(temp_db):
    from app.services.audit_logger import log_query

    ref = log_query(
        user_id=_USER,
        prompt="p",
        response="r",
        model_used="m",
        tokens_used=1,
        semantic_outcome="no_match",
        semantic_match_id=None,
        semantic_similarity=0.5,
        **_REQUIRED,
    )
    plain = log_query(
        user_id=_USER, prompt="p2", response="r", model_used="m", tokens_used=1, **_REQUIRED
    )

    assert _raw_semantic(ref.audit_id) == ("no_match", None, 0.5)
    assert _raw_semantic(plain.audit_id) == (None, None, None)


def test_the_semantic_fields_survive_a_journal_round_trip():
    audit = AuditLog(
        timestamp=_INSIDE,
        user_id=_USER,
        prompt_hash="h",
        write_id="w1",
        semantic_outcome="match",
        semantic_match_id=3,
        semantic_similarity=0.9375,
    )
    entry = audit_journal.JournalEntry("w1", _INSIDE, audit, None, ())

    decoded, write_id, failure = audit_journal._decode(audit_journal._encode(entry))

    assert (write_id, failure) == ("w1", None)
    assert decoded.audit == audit


def test_a_journal_line_written_before_prd024_decodes_with_null_semantic_fields():
    audit = AuditLog(timestamp=_INSIDE, user_id=_USER, prompt_hash="h", write_id="w2")
    entry = audit_journal.JournalEntry("w2", _INSIDE, audit, None, ())
    # An older build's line: the three keys are absent. Rebuild it with its checksum.
    import json

    body = json.loads(audit_journal._encode(entry).decode("ascii"))
    body.pop("sha256")
    for name in _SEMANTIC_COLUMNS:
        body["audit"].pop(name)
    body["sha256"] = audit_journal._checksum(body)
    line = (audit_journal._canonical(body) + "\n").encode("ascii")

    decoded, _, failure = audit_journal._decode(line)

    assert failure is None
    assert decoded.audit == audit


# --- D13: fail closed ------------------------------------------------------------


def test_a_storage_failure_on_the_lookup_raises_storage_error(temp_db, monkeypatch):
    def broken():
        raise ValueError("Hrana: `api error`: boom")

    monkeypatch.setattr(database, "get_connection", broken)

    with pytest.raises(StorageError):
        _lookup()


# --- OD6: nothing is exposed -----------------------------------------------------


def test_audit_endpoint_never_exposes_the_semantic_fields(temp_db):
    _audit(semantic_outcome="match", semantic_match_id=1, semantic_similarity=0.99)

    response = TestClient(app).get(
        "/audit", headers={"Authorization": f"Bearer {settings.ADMIN_TOKEN}"}
    )

    assert response.status_code == 200
    (entry,) = response.json()["queries"]
    assert not any(key.startswith("semantic") for key in entry)
    assert "0.99" not in response.text
