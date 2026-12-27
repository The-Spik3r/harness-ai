"""`scripts/migrate_to_postgres.py`: every table from a libSQL database, read-only, verified.

The sources are real SQLite files with the schema of the last libSQL version
(tests/fixtures/libsql_schema.sql), read as a file and through a stub of a libSQL
server's HTTP API over the same file, so CI needs no libSQL server. The destination is
the suite's PostgreSQL.
"""

import base64
import hashlib
import json
import os
import sqlite3
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest

from app.config import settings
from app.db.database import (
    append_chat_message,
    find_semantic_candidates,
    find_user_by_token_hash,
    get_audit_log,
    get_connection,
    init_db,
    insert_audit_log,
    list_action_decisions,
    list_chat_messages,
    list_chat_sessions,
    usage_snapshot,
)
from app.db.models import AuditLog, StoredMessage
from scripts import migrate_to_postgres as migrate
from tests.db_catalog import table_names

_SCHEMA_SQL = (Path(__file__).parent / "fixtures" / "libsql_schema.sql").read_text(encoding="utf-8")
_TOKEN = "s3cret-turso-token"
_BLOB = bytes(range(256)) * 6


# Columns `audit_logs` gained after the move to PostgreSQL; the fixture stays as it was.
_ADDED_AFTER_LIBSQL = (
    "stream_state", "released_at", "stream_owner", "reasoning_hash", "reasoning_chars",
)


def _insert(db: sqlite3.Connection, table: str, **row) -> None:
    db.execute(
        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
        tuple(row.values()),
    )


def _audit(db, id, **over) -> None:
    _insert(
        db,
        "audit_logs",
        **{"id": id, "timestamp": "2026-09-16T09:00:00Z", "user_id": "ana", "prompt_hash": f"h{id}", **over},
    )


@pytest.fixture
def source(tmp_path):
    """A database with rows in every table, gaps in the ids, and awkward values."""
    path = tmp_path / "old.db"
    db = sqlite3.connect(path)
    db.executescript(_SCHEMA_SQL)
    for n in (3, 7, 8, 20):
        _audit(db, n, prompt_preview="José 'quoted' %s ? \\ 🙂\n", tokens_used=n, write_id=f"w{n}")
    _audit(db, 21, semantic_similarity=0.9371, semantic_match_id=7, pii_entities="PERSON",
           pii_detected_input=1, role="user", tokens_used=2**40)
    _audit(db, 40)
    db.execute("DELETE FROM audit_logs WHERE id = 40")  # its id must not come back
    for user, active in (("ana", 1), ("Bob", 0), ("éric", 1), ("bob", 1)):
        _insert(db, "users", user_id=user, role="user", token_hash=f"t-{user}", active=active,
                created_at="2026-09-01T00:00:00Z", token_budget_daily=5 if user == "ana" else None)
    _insert(db, "chat_sessions", session_id="s1", user_id="ana", title="t", created_at="c", updated_at="u")
    for n in (5, 9):
        _insert(db, "chat_messages", id=n, session_id="s1", kind="user", content=f"m{n}", created_at="c",
                history_trimmed=0 if n == 9 else None)
    for user in ("ana", "bob"):
        for day in ("2026-09-15", "2026-09-16"):
            _insert(db, "usage_daily", user_id=user, day=day, requests=2, input_tokens=3, window_start=1)
    _insert(db, "action_decisions", id=11, timestamp="t", user_id="ana", role="user", tool_call_id="c",
            tool_name="shell", arguments_hash="h", decision="deny", rule="r", reason="x",
            classifications="[]", policy_digest="d", linked_decision_id=4)
    _insert(db, "dedup_embeddings", audit_id=21, user_id="ana", context_hash="c", model_version="m",
            embedding=_BLOB, veto_hash="v", timestamp="2026-09-16T09:00:00Z")
    db.commit()
    db.close()
    return path


def _change(path, *statements: str) -> None:
    with sqlite3.connect(path) as db:
        for statement in statements:
            db.execute(statement)
    db.close()


def _digest(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _counts() -> dict:
    with get_connection() as conn:
        return {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in migrate._TABLES
        }


_COUNTS = {
    "audit_logs": 5, "users": 4, "chat_sessions": 1, "chat_messages": 2,
    "usage_daily": 4, "action_decisions": 1, "dedup_embeddings": 1,
    "mcp_discovery": 0,  # PRD-025 D11: the libSQL source never had the table
}


class _Server:
    """`POST /v2/pipeline` over a file, answering in libSQL's wire format."""

    def __init__(self, path):
        self.statements: list[str] = []
        self.status, self.token = 200, ""
        outer = self

        def encode(value):
            if value is None:
                return {"type": "null"}
            if isinstance(value, int):
                return {"type": "integer", "value": str(value)}
            if isinstance(value, float):
                return {"type": "float", "value": value}
            if isinstance(value, bytes):  # unpadded, as the server sends it
                return {"type": "blob", "base64": base64.b64encode(value).decode().rstrip("=")}
            return {"type": "text", "value": value}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                statement = body["requests"][0]["stmt"]
                outer.statements.append(statement["sql"])
                status = outer.status
                if outer.token and self.headers.get("Authorization") != f"Bearer {outer.token}":
                    status = 401
                args = [
                    int(a["value"]) if a["type"] == "integer" else a["value"]
                    for a in statement["args"]
                ]
                db = sqlite3.connect(path)
                try:
                    cursor = db.execute(statement["sql"], args)
                    result = {
                        "cols": [{"name": c[0]} for c in cursor.description],
                        "rows": [[encode(v) for v in row] for row in cursor],
                    }
                    first = {"type": "ok", "response": {"type": "execute", "result": result}}
                except sqlite3.Error as exc:
                    first = {"type": "error", "error": {"message": str(exc)}}
                finally:
                    db.close()
                payload = json.dumps({"baton": None, "results": [first]}).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_):
                pass

        self._http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._http.server_port}"
        threading.Thread(target=self._http.serve_forever, daemon=True).start()

    def close(self):
        self._http.shutdown()
        self._http.server_close()


@pytest.fixture
def server(source):
    running = _Server(source)
    yield running
    running.close()


def test_the_script_covers_every_table_the_schema_has(temp_db):
    with get_connection() as conn:
        assert set(migrate._TABLES) == table_names(conn)
        with_identity = {
            row[0]
            for row in conn.execute(
                "SELECT table_name FROM information_schema.columns"
                " WHERE table_schema = 'public' AND is_identity = 'YES'"
            )
        }
    assert set(migrate._IDENTITY_TABLES) == with_identity


@pytest.mark.parametrize("over_http", [False, True])
@pytest.mark.parametrize("batch", ["1", "2", "500"])
def test_every_row_of_every_table_is_copied_as_it_was(
    uninitialized_db, source, server, capsys, over_http, batch
):
    before = _digest(source)

    assert migrate.main(
        ["--source", server.url if over_http else str(source), "--batch-size", batch]
    ) == 0, capsys.readouterr().err

    assert _counts() == _COUNTS
    assert "audit_logs: 5 row(s) copied and verified, next id 41" in capsys.readouterr().out
    assert _digest(source) == before
    # Independently of the script's own verification: cell by cell from the file.
    db = sqlite3.connect(source)
    db.row_factory = sqlite3.Row
    with get_connection() as conn:
        for table, key in migrate._KEYS.items():
            order = ", ".join(key)
            # PRD-025 D11: mcp_discovery is newer than libSQL, so the old file has none.
            old = (
                []
                if table == "mcp_discovery"
                else [dict(row) for row in db.execute(f"SELECT * FROM {table} ORDER BY {order}")]
            )
            new = [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY {order}")]
            if table == "audit_logs":
                # PRD-025 STORY-003: five nullable columns the old database never had.
                old = [{**row, **dict.fromkeys(_ADDED_AFTER_LIBSQL)} for row in old]
            assert new == old, table
    db.close()


def test_the_application_reads_the_copied_rows(uninitialized_db, source):
    assert migrate.main(["--source", str(source)]) == 0

    row = get_audit_log(21)
    assert (row.pii_detected_input, row.pii_entities, row.tokens_used) == (True, "PERSON", 2**40)
    assert find_user_by_token_hash("t-ana").token_budget_daily == 5
    assert find_user_by_token_hash("t-Bob") is None  # still deactivated
    (session,) = list_chat_sessions("ana")
    assert [m.id for m in list_chat_messages(session.session_id, "ana")] == [5, 9]
    assert [d.id for d in list_action_decisions()] == [11]
    assert usage_snapshot() is not None
    (candidate,) = find_semantic_candidates("ana", "c", "m", "2026-09-16T00:00:00Z", 10)
    assert candidate.embedding == _BLOB


def test_new_ids_continue_after_the_highest_the_source_ever_gave(uninitialized_db, source):
    """Row 40 was deleted; what pointed at it must never find another row."""
    assert migrate.main(["--source", str(source)]) == 0

    assert insert_audit_log(AuditLog(timestamp="t", user_id="ana", prompt_hash="h")) == 41
    assert append_chat_message(StoredMessage(session_id="s1", kind="user", content="x"), "s1", "ana") == 10


def test_only_selects_reach_the_source(uninitialized_db, server):
    assert migrate.main(["--source", server.url]) == 0
    assert server.statements
    assert all(sql.startswith("SELECT ") for sql in server.statements)


def test_a_file_source_cannot_be_written(source):
    opened = migrate.FileSource(source)
    with pytest.raises(migrate.MigrationError, match="readonly"):
        opened.select("DELETE FROM users")
    opened.close()


@pytest.mark.parametrize("table", sorted(migrate._KEYS))
def test_a_destination_with_rows_is_refused_and_untouched(
    temp_db, source, capsys, monkeypatch, table
):
    """One row in any table is enough: ids are preserved, so two histories collide."""
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_MODE", "shadow")  # off empties one at boot
    monkeypatch.setattr("app.db.database._DEDUP_EMBEDDING_RETENTION", timedelta(days=36500))
    assert migrate.main(["--source", str(source)]) == 0
    with get_connection() as conn:
        for other in set(migrate._TABLES) - {table}:
            conn.execute(f"DELETE FROM {other}")
        # PRD-025 D11: the old file has no discovery rows, so the copy leaves this
        # table empty; the destination gets its one row here.
        if table == "mcp_discovery":
            conn.execute(
                "INSERT INTO mcp_discovery (timestamp, user_id, method, mcp_config_digest)"
                " VALUES ('t', 'ana', 'tools/list', 'd')"
            )
    before = _counts()

    assert migrate.main(["--source", str(source)]) == 1

    assert f"already has rows in: {table}" in capsys.readouterr().err
    assert _counts() == before


def test_a_dry_run_counts_and_creates_nothing(uninitialized_db, server, capsys):
    assert migrate.main(["--source", server.url, "--dry-run"]) == 0

    out = capsys.readouterr().out
    assert "audit_logs: 5 row(s)" in out and "nothing was written" in out
    with get_connection() as conn:
        assert table_names(conn) == set()


def test_a_dry_run_says_when_the_copy_would_be_refused(temp_db, source, capsys):
    insert_audit_log(AuditLog(timestamp="t", user_id="ana", prompt_hash="h"))
    assert migrate.main(["--source", str(source), "--dry-run"]) == 1
    assert "would be refused" in capsys.readouterr().err


def test_an_older_source_gets_the_destinations_defaults(uninitialized_db, source):
    """No `users` table, and columns that later versions added."""
    _change(
        source, "DROP TABLE users", "DROP TABLE action_decisions",
        "ALTER TABLE audit_logs DROP COLUMN provider",
        "ALTER TABLE audit_logs DROP COLUMN streamed_realtime",
        "ALTER TABLE chat_messages DROP COLUMN history_trimmed",
    )
    assert migrate.main(["--source", str(source)]) == 0

    assert _counts() == {**_COUNTS, "users": 0, "action_decisions": 0}
    row = get_audit_log(21)
    assert (row.provider, row.streamed_realtime) == (None, False)


def test_a_column_this_version_does_not_know_is_refused(uninitialized_db, source, capsys):
    _change(source, "ALTER TABLE users ADD COLUMN surprise TEXT")

    assert migrate.main(["--source", str(source)]) == 1

    assert "users has column(s) this version does not know: surprise" in capsys.readouterr().err
    assert set(_counts().values()) == {0}


def test_a_table_that_is_not_ours_is_named_and_left(uninitialized_db, source, capsys):
    _change(source, "CREATE TABLE notes (x)")
    assert migrate.main(["--source", str(source)]) == 0
    assert "not copied: table notes" in capsys.readouterr().err


def test_a_nul_character_is_replaced_and_counted(uninitialized_db, source, capsys):
    _change(source, "UPDATE audit_logs SET prompt_preview = 'a' || char(0) || 'b' WHERE id = 3")

    assert migrate.main(["--source", str(source)]) == 0

    assert get_audit_log(3).prompt_preview == "a\ufffdb"
    assert "1 value(s) held a NUL character" in capsys.readouterr().out


def test_a_value_the_destination_refuses_rolls_everything_back(uninitialized_db, source, capsys):
    """SQLite stores any type in any column; the message names the table, not the value."""
    _change(source, "UPDATE chat_messages SET tokens_used = 'sentinel-value' WHERE id = 9")

    assert migrate.main(["--source", str(source)]) == 1

    err = capsys.readouterr().err
    assert "chat_messages" in err and "sentinel-value" not in err
    assert set(_counts().values()) == {0}


@pytest.mark.parametrize(
    "damage, message",
    [
        ("UPDATE audit_logs SET tokens_used = tokens_used + 1 WHERE id = 7", "id=7 differs in tokens_used"),
        ("UPDATE users SET token_hash = 'sentinel' WHERE user_id = 'bob'", "user_id=bob differs in token_hash"),
        ("DELETE FROM usage_daily WHERE day = '2026-09-15'", "usage_daily: 4 source rows, 2 destination"),
        ("UPDATE dedup_embeddings SET embedding = '\\x00'", "audit_id=21 differs in embedding"),
    ],
)
def test_a_copy_that_differs_is_found_reported_and_rolled_back(
    uninitialized_db, source, capsys, monkeypatch, damage, message
):
    real = migrate._restore_sequences

    def after_the_copy(conn, opened):
        conn.execute(damage)
        return real(conn, opened)

    monkeypatch.setattr(migrate, "_restore_sequences", after_the_copy)

    assert migrate.main(["--source", str(source)]) == 1

    err = capsys.readouterr().err
    assert message in err and "rolled back" in err and "sentinel" not in err
    assert set(_counts().values()) == {0}


def test_a_source_written_during_the_copy_is_reported(uninitialized_db, source, capsys, monkeypatch):
    real = migrate._restore_sequences

    def after_the_copy(conn, opened):
        _change(source, "UPDATE audit_logs SET role = 'admin' WHERE id = 3")
        return real(conn, opened)

    monkeypatch.setattr(migrate, "_restore_sequences", after_the_copy)

    assert migrate.main(["--source", str(source)]) == 1
    assert "id=3 differs in role" in capsys.readouterr().err
    assert _counts()["audit_logs"] == 0


def test_the_token_is_sent_and_never_shown(uninitialized_db, server, capsys, monkeypatch):
    server.token = _TOKEN
    assert migrate.main(["--source", server.url]) == 1
    assert "set TURSO_AUTH_TOKEN" in capsys.readouterr().err

    monkeypatch.setattr(settings, "TURSO_AUTH_TOKEN", _TOKEN)
    assert migrate.main(["--source", server.url]) == 0
    shown = capsys.readouterr()
    assert _TOKEN not in shown.out + shown.err


def test_the_token_never_travels_in_clear_to_another_host(temp_db, capsys, monkeypatch):
    monkeypatch.setattr(settings, "TURSO_AUTH_TOKEN", _TOKEN)
    assert migrate.main(["--source", "http://db.example.com"]) == 1
    err = capsys.readouterr().err
    assert "plain http://" in err and _TOKEN not in err


def test_a_libsql_url_is_read_over_https():
    opened = migrate.HttpSource("libsql://db-org.turso.io?authToken=x", _TOKEN)
    assert opened.name == "https://db-org.turso.io"
    opened.close()


def test_the_output_names_neither_password(uninitialized_db, source, capsys):
    assert migrate.main(["--source", str(source)]) == 0
    first = capsys.readouterr().out.splitlines()[0]
    assert "postgresql://" in first and "@" not in first


@pytest.mark.parametrize("status, message", [(500, "HTTP 500"), (302, "HTTP 302")])
def test_a_source_that_fails_leaves_the_destination_empty(uninitialized_db, server, capsys, status, message):
    server.status = status
    assert migrate.main(["--source", server.url]) == 1
    assert message in capsys.readouterr().err
    assert set(_counts().values()) == {0}


def test_a_source_that_is_missing_unclean_or_not_ours_is_refused(temp_db, tmp_path, source, capsys):
    assert migrate.main(["--source", str(tmp_path / "nope.db")]) == 1
    assert "no such source database" in capsys.readouterr().err

    source.with_name("old.db-journal").write_bytes(b"x")
    assert migrate.main(["--source", str(source)]) == 1
    assert "not closed cleanly" in capsys.readouterr().err

    sqlite3.connect(tmp_path / "other.db").execute("CREATE TABLE x (y)").connection.close()
    assert migrate.main(["--source", str(tmp_path / "other.db")]) == 1
    assert "none of this application's tables" in capsys.readouterr().err


def test_an_empty_source_succeeds_and_leaves_a_schema_that_works(uninitialized_db, tmp_path):
    empty = tmp_path / "empty.db"
    db = sqlite3.connect(empty)
    db.executescript(_SCHEMA_SQL)
    db.close()

    assert migrate.main(["--source", str(empty)]) == 0
    init_db()
    assert insert_audit_log(AuditLog(timestamp="t", user_id="a", prompt_hash="h")) == 1
