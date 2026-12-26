"""PRD-025 STORY-003: the five stream and reasoning audit columns, their index,
and the failed-attempts rule.

Storage only: no application code writes a non-NULL value yet (STORY-004
onwards), so rows are built here. Every read-back follows the insert that
creates the row.
"""

import dataclasses
import json

from app.db import audit_journal, database
from app.db.database import (
    find_duplicate_timestamp,
    get_audit_log,
    get_connection,
    init_db,
    insert_audit_log,
    list_audit_logs,
    summary_snapshot,
)
from app.db.models import CREATE_AUDIT_LOGS_TABLE, AuditLog

_COLUMNS = {
    "stream_state": "TEXT",
    "released_at": "TEXT",
    "stream_owner": "TEXT",
    "reasoning_hash": "TEXT",
    "reasoning_chars": "INTEGER",
}
_VALUES = {
    "stream_state": "closed",
    "released_at": "2026-12-26T12:00:01Z",
    "stream_owner": "owner-a1",
    "reasoning_hash": "f" * 64,
    "reasoning_chars": 4321,
}
_INDEX = "idx_audit_logs_stream_state"
_USER = "ana@empresa.com"
_TS = "2026-12-26T12:00:00Z"


def _entry(**fields) -> AuditLog:
    return AuditLog(**{"timestamp": _TS, "user_id": _USER, "prompt_hash": "h", **fields})


def _schema() -> list[tuple]:
    with get_connection() as conn:
        rows = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    return [(row["type"], row["name"], row["sql"]) for row in rows]


def _assert_stream_schema() -> None:
    with get_connection() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(audit_logs)")}
        indexed = [row["name"] for row in conn.execute(f"PRAGMA index_info({_INDEX})")]
        unique = {row["name"]: row["unique"] for row in conn.execute("PRAGMA index_list(audit_logs)")}
    for name, ddl in _COLUMNS.items():
        assert info[name]["type"] == ddl
        assert info[name]["notnull"] == 0
        assert info[name]["dflt_value"] is None
    assert indexed == ["stream_state", "released_at"]
    assert unique[_INDEX] == 0


# --- AC1: upgrade and fresh schema ------------------------------------------------


def test_a_pre_prd025_database_converges_and_a_second_boot_changes_nothing(
    uninitialized_db, db_connect, monkeypatch
):
    legacy_ddl = "\n".join(
        line
        for line in CREATE_AUDIT_LOGS_TABLE.splitlines()
        if line.strip().split(" ")[0] not in _COLUMNS
    ).replace("semantic_similarity REAL,", "semantic_similarity REAL")
    with db_connect(uninitialized_db) as legacy:
        legacy.execute(legacy_ddl)
        legacy.execute(
            "INSERT INTO audit_logs (timestamp, user_id, prompt_hash) VALUES (?, ?, ?)",
            (_TS, _USER, "h"),
        )
        legacy.commit()
        before = {row["name"] for row in legacy.execute("PRAGMA table_info(audit_logs)")}
    assert not before & set(_COLUMNS)

    statements: list[str] = []
    real_execute = database._Connection.execute

    def record(self, sql, *args, **kwargs):
        statements.append(sql)
        return real_execute(self, sql, *args, **kwargs)

    monkeypatch.setattr(database._Connection, "execute", record)

    init_db()

    assert [sql for sql in statements if "ADD COLUMN" in sql] == [
        f"ALTER TABLE audit_logs ADD COLUMN {name} {ddl}" for name, ddl in _COLUMNS.items()
    ]
    assert not any(sql.lstrip().upper().startswith("UPDATE") for sql in statements)
    _assert_stream_schema()
    with get_connection() as conn:
        row = conn.execute("SELECT * FROM audit_logs").fetchone()
        assert [row[name] for name in _COLUMNS] == [None] * len(_COLUMNS)

    schema = _schema()
    statements.clear()
    init_db()

    assert not any("ALTER TABLE" in sql for sql in statements)
    assert _schema() == schema


def test_fresh_database_has_the_columns_and_index(temp_db):
    _assert_stream_schema()


# --- AC2: round trip --------------------------------------------------------------


def test_the_five_fields_round_trip_on_every_read_shape(temp_db):
    audit_id = insert_audit_log(_entry(write_id="a" * 32, **_VALUES))

    snapshot = summary_snapshot()
    assert snapshot.errors == {}
    for read in (get_audit_log(audit_id), list_audit_logs()[0], snapshot.rows[0]):
        assert {name: getattr(read, name) for name in _COLUMNS} == _VALUES


def test_a_row_that_sets_none_stores_null(temp_db):
    audit_id = insert_audit_log(_entry())

    with get_connection() as conn:
        row = conn.execute("SELECT * FROM audit_logs WHERE id = ?", (audit_id,)).fetchone()
    assert [row[name] for name in _COLUMNS] == [None] * len(_COLUMNS)
    read = get_audit_log(audit_id)
    assert [getattr(read, name) for name in _COLUMNS] == [None] * len(_COLUMNS)


def test_the_insert_is_built_from_one_column_tuple(temp_db):
    columns = database._AUDIT_LOG_INSERT_COLUMNS
    with get_connection() as conn:
        declared = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]

    assert len(columns) == len(set(columns))
    assert set(columns) == set(declared) - {"id"}
    assert list(columns[-5:]) == list(_COLUMNS)
    assert database._INSERT_AUDIT_LOG_SQL.count("?") == len(columns)
    assert database._INSERT_AUDIT_LOG_SQL.startswith("INSERT INTO audit_logs (timestamp, ")


# --- AC3: the journal -------------------------------------------------------------


def _journal_line(entry: AuditLog) -> bytes:
    return audit_journal._encode(audit_journal.JournalEntry("b" * 32, _TS, entry, None, ()))


def _resigned(line: bytes, edit) -> bytes:
    body = json.loads(line.decode("ascii"))
    del body["sha256"]
    edit(body["audit"])
    body["sha256"] = audit_journal._checksum(body)
    return (audit_journal._canonical(body) + "\n").encode("ascii")


def test_the_five_fields_survive_the_journal():
    decoded, _, reason = audit_journal._decode(_journal_line(_entry(**_VALUES)))

    assert reason is None
    assert {name: getattr(decoded.audit, name) for name in _COLUMNS} == _VALUES


def test_a_0_6_0_journal_line_decodes_with_none():
    def drop(audit):
        for name in _COLUMNS:
            del audit[name]

    line = _resigned(_journal_line(_entry(**_VALUES)), drop)

    decoded, _, reason = audit_journal._decode(line)

    assert reason is None
    assert [getattr(decoded.audit, name) for name in _COLUMNS] == [None] * len(_COLUMNS)


def test_an_unknown_journal_field_is_undecodable():
    """What an older harness does with these five keys after a rollback."""
    line = _resigned(_journal_line(_entry()), lambda audit: audit.update(later_field=None))

    assert audit_journal._decode(line) == (None, "b" * 32, "undecodable")


# --- AC4 and AC5 ------------------------------------------------------------------


def test_an_open_row_is_not_a_failed_attempt(temp_db):
    for state in ("open", "incomplete", "closed", None):
        insert_audit_log(_entry(success=False, attempt=1, stream_state=state))

    assert summary_snapshot().failed_attempts == 3
    assert database._count_failed_attempts() == 3


def test_an_open_row_is_never_a_prior_query(temp_db):
    entry = _entry(success=False, attempt=1, stream_state="open", dedup_key="k")
    insert_audit_log(entry)

    assert find_duplicate_timestamp(_USER, "k", "2026-12-25T00:00:00Z") is None
    assert not audit_journal._is_prior_query(entry, _USER, "k", "2026-12-25T00:00:00Z")
    # The same row, succeeded, is one: the assertions above test `success`.
    done = dataclasses.replace(entry, success=True, stream_state="closed")
    assert audit_journal._is_prior_query(done, _USER, "k", "2026-12-25T00:00:00Z")
