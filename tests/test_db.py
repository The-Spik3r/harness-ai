import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import dataclasses
import inspect
import json
import re
import sqlite3
import threading
import time
from datetime import datetime

import pytest

from app.config import settings
from app.db import database
from app.db.database import (
    SUMMARY_FIGURES,
    append_chat_message,
    check_database_reachable,
    count_active_users,
    count_audit_logs,
    count_blocked_duplicates,
    count_blocked_suspicious,
    count_blocked_usage_limits,
    count_pii_detected_queries,
    count_successful_queries,
    count_unique_users,
    deactivate_user,
    find_user_by_token_hash,
    get_audit_log,
    get_connection,
    get_user,
    init_db,
    insert_audit_log,
    insert_user,
    list_audit_logs,
    list_chat_messages,
    list_users,
    set_user_limits,
    set_user_token_hash,
    sum_input_tokens,
    sum_output_tokens,
    summary_snapshot,
    top_models,
    top_pii_entities,
    top_users,
)
from app.db.errors import (
    DatabaseAuthError,
    DatabaseUnreachableError,
    IntegrityError,
    MissingRelationError,
    StorageError,
)
from app.db.models import (
    AUDIT_LOGS_ADDED_COLUMNS,
    CHAT_MESSAGES_ADDED_COLUMNS,
    CREATE_AUDIT_LOGS_DEDUP_INDEX,
    CREATE_AUDIT_LOGS_TABLE,
    CREATE_CHAT_MESSAGES_SESSION_INDEX,
    CREATE_CHAT_MESSAGES_TABLE,
    CREATE_CHAT_SESSIONS_TABLE,
    CREATE_CHAT_SESSIONS_USER_INDEX,
    CREATE_USERS_TABLE,
    USERS_ADDED_COLUMNS,
    AuditLog,
    ChatSession,
    StoredMessage,
    User,
)


def test_init_db_creates_table(temp_db):
    init_db()  # calling twice must not raise or duplicate the schema

    with get_connection() as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='audit_logs'"
        ).fetchone()
    assert row is not None


def test_added_columns_declaring_not_null_also_declare_a_default():
    """SQLite rejects ALTER TABLE ... ADD COLUMN NOT NULL without a DEFAULT.

    A violation only surfaces against a database that predates the column, so it
    passes every fresh-database test and breaks on exactly the deployments the
    migration exists to serve.
    """
    for name, ddl in AUDIT_LOGS_ADDED_COLUMNS.items():
        declaration = ddl.upper()
        if "NOT NULL" in declaration:
            assert "DEFAULT" in declaration, (
                f"{name}: NOT NULL requires a DEFAULT -- "
                f"SQLite rejects ADD COLUMN NOT NULL without one"
            )
            assert "DEFAULT NULL" not in declaration, (
                f"{name}: DEFAULT NULL does not satisfy NOT NULL"
            )


def test_add_missing_columns_applies_any_declared_column(uninitialized_db, monkeypatch):
    """The mechanism is proven independently of whichever columns the mapping
    happens to hold today, so this stays meaningful after STORY-009 adds more."""
    init_db()
    insert_audit_log(
        AuditLog(
            timestamp="2026-08-28T10:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="abc123",
        )
    )

    # setitem, not setattr: app/db/database.py binds this dict by name at import,
    # so both modules share one object and only in-place mutation is visible.
    monkeypatch.setitem(
        AUDIT_LOGS_ADDED_COLUMNS, "synthetic_flag", "INTEGER NOT NULL DEFAULT 7"
    )

    init_db()

    with get_connection() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")}
        row = conn.execute(
            "SELECT synthetic_flag FROM audit_logs WHERE id = 1"
        ).fetchone()

    assert "synthetic_flag" in columns
    assert row["synthetic_flag"] == 7  # the pre-existing row took the declared default
    assert count_audit_logs() == 1  # and nothing was lost


def test_init_db_issues_no_alter_when_schema_is_current(temp_db, monkeypatch):
    """A no-op run must not re-issue ALTER: init_db() runs on every Reflex hot
    reload, and a redundant ADD COLUMN is fatal, not merely wasteful.

    Since PRD-008 STORY-003 it carries a second claim, because the same
    recording gives it for free: the whole schema is built on **one**
    connection. `init_db()` opens exactly one `_session()`, so one transaction
    either lands every table or none of them -- and a boot that could commit
    `users` and fail before `chat_messages` is precisely the half-built schema
    the single block exists to rule out. Counting connections is what makes a
    second `with _session()` fail here rather than pass review.
    """
    statements: list[str] = []
    connections: list[object] = []
    real_get_connection = database.get_connection

    class _RecordingConnection:
        """Records the SQL passed through, and delegates everything else.

        PRD-007 STORY-006 replaced `sqlite3`'s `set_trace_callback` with this:
        the libSQL connection has no tracing hook (its whole surface is
        close/commit/cursor/execute/executemany/executescript/in_transaction/
        isolation_level/rollback/sync). The claim below is unchanged; only the
        instrument moved, onto the same proxy idiom
        `test_find_user_by_token_hash_raises_when_the_failure_is_not_a_missing_table`
        already uses.
        """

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

    def _record_connection():
        proxy = _RecordingConnection(real_get_connection())
        connections.append(proxy)
        return proxy

    monkeypatch.setattr(database, "get_connection", _record_connection)

    init_db()  # temp_db already migrated this database to the current schema

    assert statements, "the proxy captured nothing -- the patch did not take"
    assert not any("ALTER" in sql.upper() for sql in statements), statements

    # One `_session()` for the whole schema (PRD-008 STORY-003). `SELECT 1` is
    # check_database_reachable()'s own connection, so two is the correct total
    # and three would mean the bootstrap block was split.
    assert len(connections) == 2, [type(c).__name__ for c in connections]
    assert statements.count("SELECT 1") == 1, statements

    # Imported, not spelled out: the DDL is app/db/models.py's to define, and a
    # statement that stops being issued must fail here rather than leave this
    # test quietly passing on a schema init_db() no longer builds.
    for ddl in (
        CREATE_AUDIT_LOGS_DEDUP_INDEX,  # PRD-009 STORY-002
        CREATE_CHAT_SESSIONS_TABLE,
        CREATE_CHAT_SESSIONS_USER_INDEX,
        CREATE_CHAT_MESSAGES_TABLE,
        CREATE_CHAT_MESSAGES_SESSION_INDEX,
    ):
        assert ddl in statements, ddl


#: The session the pre-PRD-010 fixture seeds, named once so the fixture and the
#: tests that read its transcript back cannot drift apart.
_PRE_010_SESSION_ID = "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"


def _create_pre_pii_database(connect, url) -> None:
    """Builds the 14-column audit_logs table exactly as it shipped before PRD-003.

    Takes conftest's `db_connect` rather than calling get_connection() so the
    fixture is the genuine pre-migration shape, unaffected by whatever init_db()
    does today -- and rather than a path, so the database it builds is named the
    same way every other test names one.
    """
    legacy = connect(url)
    legacy.execute(
        """
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            user_id TEXT NOT NULL,
            device TEXT,
            prompt_hash TEXT NOT NULL,
            prompt_preview TEXT,
            response_hash TEXT,
            response_preview TEXT,
            model_used TEXT,
            tokens_used INTEGER,
            was_duplicate_blocked INTEGER NOT NULL DEFAULT 0,
            suspicious_pattern TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            error_message TEXT
        )
        """
    )
    legacy.execute(
        "INSERT INTO audit_logs (timestamp, user_id, prompt_hash) VALUES (?, ?, ?)",
        ("2026-07-04T10:30:00Z", "juan@empresa.com", "abc123"),
    )
    legacy.commit()
    legacy.close()


def test_init_db_migrates_pre_pii_database(uninitialized_db, db_connect):
    """A database created before PRD-003 gains the PII columns and keeps its rows.

    CREATE TABLE IF NOT EXISTS is a no-op on an existing table, so without the
    additive migration an upgraded deployment fails every insert with
    "table audit_logs has no column named pii_detected_input".
    """
    _create_pre_pii_database(db_connect, uninitialized_db)

    init_db()

    with get_connection() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")}
    assert {"pii_detected_input", "pii_detected_output", "pii_entities"} <= columns

    # The pre-existing row survives and takes the column defaults.
    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.user_id == "juan@empresa.com"
    assert preserved.pii_detected_input is False
    assert preserved.pii_entities is None

    # And inserts now work against the upgraded table.
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-04T11:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="def456",
            pii_detected_input=True,
            pii_entities="PERSON",
        )
    )
    assert count_audit_logs() == 2


def _create_pre_rbac_database(connect, url) -> None:
    """Builds the 17-column audit_logs table exactly as it ships on `main`
    today -- i.e. after PRD-003's PII columns, before this story's role /
    denied_permission columns. This is the correct "pre-RBAC" baseline;
    _create_pre_pii_database fixtures an older, pre-PII shape instead.
    """
    legacy = connect(url)
    legacy.execute(
        """
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            user_id TEXT NOT NULL,
            device TEXT,
            prompt_hash TEXT NOT NULL,
            prompt_preview TEXT,
            response_hash TEXT,
            response_preview TEXT,
            model_used TEXT,
            tokens_used INTEGER,
            was_duplicate_blocked INTEGER NOT NULL DEFAULT 0,
            suspicious_pattern TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            error_message TEXT,
            pii_detected_input INTEGER NOT NULL DEFAULT 0,
            pii_detected_output INTEGER NOT NULL DEFAULT 0,
            pii_entities TEXT
        )
        """
    )
    legacy.execute(
        "INSERT INTO audit_logs (timestamp, user_id, prompt_hash) VALUES (?, ?, ?)",
        ("2026-08-20T09:00:00Z", "ana@empresa.com", "xyz789"),
    )
    legacy.commit()
    legacy.close()


def _create_pre_chat_sessions_database(connect, url) -> None:
    """Builds the 19-column audit_logs table exactly as it ships on `main`
    today -- i.e. after PRD-005's role / denied_permission columns, before
    PRD-008's session_id.

    The third of these fixtures, and the narrowest on purpose.
    `_create_pre_pii_database` is missing five of the added columns and
    `_create_pre_rbac_database` is missing three; both would migrate `session_id`
    incidentally, alongside others, so neither can show that *this* column
    converges. Here `session_id` is the only column in flight, so a change that
    dropped it from the migration path fails rather than hides in a set
    comparison.

    PRD-009 note: since STORY-002 this shape is missing `dedup_key` too, so two
    columns are in flight here. The tests on it still assert `session_id` by
    name; isolating `dedup_key` is `_create_pre_dedup_key_database`'s job.
    """
    legacy = connect(url)
    legacy.execute(
        """
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            user_id TEXT NOT NULL,
            device TEXT,
            prompt_hash TEXT NOT NULL,
            prompt_preview TEXT,
            response_hash TEXT,
            response_preview TEXT,
            model_used TEXT,
            tokens_used INTEGER,
            was_duplicate_blocked INTEGER NOT NULL DEFAULT 0,
            suspicious_pattern TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            error_message TEXT,
            pii_detected_input INTEGER NOT NULL DEFAULT 0,
            pii_detected_output INTEGER NOT NULL DEFAULT 0,
            pii_entities TEXT,
            role TEXT,
            denied_permission TEXT
        )
        """
    )
    legacy.execute(
        "INSERT INTO audit_logs (timestamp, user_id, prompt_hash, role) "
        "VALUES (?, ?, ?, ?)",
        ("2026-09-01T09:00:00Z", "carla@empresa.com", "pre008", "user"),
    )
    legacy.commit()
    legacy.close()


def _create_pre_dedup_key_database(connect, url) -> None:
    """Builds the 20-column audit_logs table exactly as it shipped before
    PRD-009 -- after PRD-008's session_id, before dedup_key -- with no index.

    The fourth of these fixtures, and the only one where `dedup_key` is the sole
    column in flight, for the reason `_create_pre_chat_sessions_database` gives
    about `session_id`. The row carries a session_id so a test can show the
    migration preserved it rather than rewrote it.
    """
    legacy = connect(url)
    legacy.execute(
        """
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            user_id TEXT NOT NULL,
            device TEXT,
            prompt_hash TEXT NOT NULL,
            prompt_preview TEXT,
            response_hash TEXT,
            response_preview TEXT,
            model_used TEXT,
            tokens_used INTEGER,
            was_duplicate_blocked INTEGER NOT NULL DEFAULT 0,
            suspicious_pattern TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            error_message TEXT,
            pii_detected_input INTEGER NOT NULL DEFAULT 0,
            pii_detected_output INTEGER NOT NULL DEFAULT 0,
            pii_entities TEXT,
            role TEXT,
            denied_permission TEXT,
            session_id TEXT
        )
        """
    )
    legacy.execute(
        "INSERT INTO audit_logs (timestamp, user_id, prompt_hash, role, session_id) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            "2026-09-15T09:00:00Z",
            "carla@empresa.com",
            "pre009",
            "user",
            "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
        ),
    )
    legacy.commit()
    legacy.close()


def _create_pre_history_trimmed_database(connect, url) -> None:
    """Builds the transcript schema exactly as it shipped before PRD-010: the
    15-column chat_messages of PRD-008 STORY-002, with no history_trimmed.

    The fifth of these fixtures and the first to predate a *chat* column rather
    than an audit one, so audit_logs and chat_sessions are created from their
    current constants rather than by hand -- `history_trimmed` has to be the
    only column in flight, for the reason `_create_pre_dedup_key_database`'s
    docstring gives about `dedup_key`. A fixture missing an audit column too
    would migrate this one incidentally and could not show that *this* column
    converges.

    One session and one message are seeded so a test can show the migration
    preserved the transcript rather than rewrote it.
    """
    legacy = connect(url)
    legacy.execute(CREATE_AUDIT_LOGS_TABLE)
    legacy.execute(CREATE_CHAT_SESSIONS_TABLE)
    legacy.execute(
        """
        CREATE TABLE chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            kind TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL,
            prompt TEXT,
            model_used TEXT,
            tokens_used INTEGER,
            audit_id INTEGER,
            pii_redacted INTEGER NOT NULL DEFAULT 0,
            pii_entities TEXT,
            pattern TEXT,
            required_permission TEXT,
            first_query_at TEXT,
            detail TEXT
        )
        """
    )
    legacy.execute(
        "INSERT INTO chat_sessions "
        "(session_id, user_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (
            _PRE_010_SESSION_ID,
            "carla@empresa.com",
            "a chat from before",
            "2026-09-17T09:00:00Z",
            "2026-09-17T09:00:00Z",
        ),
    )
    legacy.execute(
        "INSERT INTO chat_messages "
        "(session_id, kind, content, created_at, model_used, tokens_used) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            _PRE_010_SESSION_ID,
            "assistant",
            "an answer",
            "2026-09-17T09:00:01Z",
            "openai/gpt-4o-mini",
            7,
        ),
    )
    legacy.commit()
    legacy.close()


def _create_pre_user_limits_database(connect, url) -> None:
    """Builds the `users` table exactly as it shipped before PRD-013 STORY-008:
    the five columns of PRD-005, with its unique token-hash index, and no
    token_budget_daily or requests_per_minute.

    The first of these fixtures over `users`. Every other table is created from
    its current constant, so the two limit columns are the only ones in flight,
    for the reason `_create_pre_dedup_key_database`'s docstring gives.

    Two users are seeded -- one active, one revoked -- so a test can show the
    migration left both NULL and preserved everything else.
    """
    legacy = connect(url)
    legacy.execute(CREATE_AUDIT_LOGS_TABLE)
    legacy.execute(CREATE_CHAT_SESSIONS_TABLE)
    legacy.execute(CREATE_CHAT_MESSAGES_TABLE)
    legacy.execute(
        """
        CREATE TABLE users (
            user_id TEXT PRIMARY KEY NOT NULL,
            role TEXT NOT NULL,
            token_hash TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        )
        """
    )
    legacy.execute(
        "CREATE UNIQUE INDEX idx_users_token_hash ON users(token_hash)"
    )
    legacy.execute(
        "INSERT INTO users (user_id, role, token_hash, active, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("dana", "user", "hash-dana", 1, "2026-10-01T09:00:00Z"),
    )
    legacy.execute(
        "INSERT INTO users (user_id, role, token_hash, active, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        ("eli", "admin", "hash-eli", 0, "2026-10-02T09:00:00Z"),
    )
    legacy.commit()
    legacy.close()


def _create_pre_pattern_role_database(connect, url) -> None:
    """Builds the 21-column audit_logs table exactly as it shipped before
    PRD-011 -- after PRD-009's dedup_key, before pattern_role and
    pattern_action -- with the dedup index already in place.

    The sixth of these fixtures, and the only one where the two PRD-011 columns
    are the sole columns in flight, for the reason
    `_create_pre_chat_sessions_database` gives about `session_id`. The row is a
    pattern block as written before PRD-011 -- suspicious_pattern set, no role
    or action -- so a test can show the migration leaves it NULL rather than
    backfilling "block" (PRD-011 D6).
    """
    legacy = connect(url)
    legacy.execute(
        """
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            user_id TEXT NOT NULL,
            device TEXT,
            prompt_hash TEXT NOT NULL,
            prompt_preview TEXT,
            response_hash TEXT,
            response_preview TEXT,
            model_used TEXT,
            tokens_used INTEGER,
            was_duplicate_blocked INTEGER NOT NULL DEFAULT 0,
            suspicious_pattern TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            error_message TEXT,
            pii_detected_input INTEGER NOT NULL DEFAULT 0,
            pii_detected_output INTEGER NOT NULL DEFAULT 0,
            pii_entities TEXT,
            role TEXT,
            denied_permission TEXT,
            session_id TEXT,
            dedup_key TEXT
        )
        """
    )
    legacy.execute(CREATE_AUDIT_LOGS_DEDUP_INDEX)
    legacy.execute(
        "INSERT INTO audit_logs "
        "(timestamp, user_id, prompt_hash, suspicious_pattern, session_id, dedup_key) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            "2026-09-20T09:00:00Z",
            "carla@empresa.com",
            "pre011",
            "ignore previous instructions",
            "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
            "k-pre011",
        ),
    )
    legacy.commit()
    legacy.close()


def _create_pre_profile_database(connect, url) -> None:
    """Builds the 23-column audit_logs table exactly as it shipped before
    PRD-012 STORY-011 -- after PRD-011's pattern_role and pattern_action,
    before profile -- with the dedup index already in place.

    The row is a pattern block as PRD-011 wrote it, role and action set, so a
    test can show the migration leaves its profile NULL rather than
    backfilling `chat` (PRD-012 D9): nothing recorded which profile ran.
    """
    legacy = connect(url)
    legacy.execute(
        """
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            user_id TEXT NOT NULL,
            device TEXT,
            prompt_hash TEXT NOT NULL,
            prompt_preview TEXT,
            response_hash TEXT,
            response_preview TEXT,
            model_used TEXT,
            tokens_used INTEGER,
            was_duplicate_blocked INTEGER NOT NULL DEFAULT 0,
            suspicious_pattern TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            error_message TEXT,
            pii_detected_input INTEGER NOT NULL DEFAULT 0,
            pii_detected_output INTEGER NOT NULL DEFAULT 0,
            pii_entities TEXT,
            role TEXT,
            denied_permission TEXT,
            session_id TEXT,
            dedup_key TEXT,
            pattern_role TEXT,
            pattern_action TEXT
        )
        """
    )
    legacy.execute(CREATE_AUDIT_LOGS_DEDUP_INDEX)
    legacy.execute(
        "INSERT INTO audit_logs "
        "(timestamp, user_id, prompt_hash, suspicious_pattern, session_id, dedup_key, "
        "pattern_role, pattern_action) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "2026-09-24T09:00:00Z",
            "carla@empresa.com",
            "pre012",
            "ignore previous instructions",
            "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
            "k-pre012",
            "user",
            "block",
        ),
    )
    legacy.commit()
    legacy.close()


def _create_pre_prd013_database(connect, url) -> None:
    """Builds the 24-column audit_logs table exactly as it shipped before
    PRD-013 STORY-002 -- after PRD-012's profile, before the eight columns of
    PRD-013 Section 6.2 -- with the dedup index already in place.

    The seventh of these fixtures, and the only one where the eight PRD-013
    columns are the sole columns in flight, for the reason
    `_create_pre_chat_sessions_database` gives about `session_id`. Two rows are
    seeded, a `chat` success and a duplicate block, so a test can show the
    migration leaves both as they were and backfills nothing.
    """
    legacy = connect(url)
    legacy.execute(
        """
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            user_id TEXT NOT NULL,
            device TEXT,
            prompt_hash TEXT NOT NULL,
            prompt_preview TEXT,
            response_hash TEXT,
            response_preview TEXT,
            model_used TEXT,
            tokens_used INTEGER,
            was_duplicate_blocked INTEGER NOT NULL DEFAULT 0,
            suspicious_pattern TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            error_message TEXT,
            pii_detected_input INTEGER NOT NULL DEFAULT 0,
            pii_detected_output INTEGER NOT NULL DEFAULT 0,
            pii_entities TEXT,
            role TEXT,
            denied_permission TEXT,
            session_id TEXT,
            dedup_key TEXT,
            pattern_role TEXT,
            pattern_action TEXT,
            profile TEXT
        )
        """
    )
    legacy.execute(CREATE_AUDIT_LOGS_DEDUP_INDEX)
    legacy.execute(
        "INSERT INTO audit_logs "
        "(timestamp, user_id, prompt_hash, model_used, tokens_used, session_id, "
        "dedup_key, profile) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            "2026-10-01T09:00:00Z",
            "carla@empresa.com",
            "pre013",
            "gpt-4",
            42,
            "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
            "k-pre013",
            "chat",
        ),
    )
    legacy.execute(
        "INSERT INTO audit_logs "
        "(timestamp, user_id, prompt_hash, was_duplicate_blocked, dedup_key, profile) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        ("2026-10-01T09:05:00Z", "carla@empresa.com", "pre013", 1, "k-pre013", "chat"),
    )
    legacy.commit()
    legacy.close()


def test_init_db_migrates_pre_rbac_database(uninitialized_db, db_connect):
    """A database created before PRD-005 gains role/denied_permission and
    keeps its rows, with NULL in both new fields (AC2).
    """
    _create_pre_rbac_database(db_connect, uninitialized_db)

    init_db()

    with get_connection() as conn:
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")}
    assert {"role", "denied_permission"} <= columns

    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.user_id == "ana@empresa.com"
    assert preserved.role is None
    assert preserved.denied_permission is None

    insert_audit_log(
        AuditLog(
            timestamp="2026-08-20T09:30:00Z",
            user_id="bob@empresa.com",
            prompt_hash="def000",
            role="user",
            denied_permission="query:byok",
        )
    )
    assert count_audit_logs() == 2


def test_init_db_migration_is_idempotent_across_repeated_calls(uninitialized_db, db_connect):
    """Reflex calls init_db() on every hot reload; a second ADD COLUMN for an
    existing column raises sqlite3.OperationalError: duplicate column name."""
    _create_pre_pii_database(db_connect, uninitialized_db)

    init_db()
    init_db()
    init_db()

    with get_connection() as conn:
        columns = [
            row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")
        ]

    assert {"pii_detected_input", "pii_detected_output", "pii_entities"} <= set(columns)
    assert len(columns) == len(set(columns)), "a column was added twice"
    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.user_id == "juan@empresa.com"


def test_insert_and_read_round_trip(temp_db):
    entry = AuditLog(
        timestamp="2026-07-04T10:30:00Z",
        user_id="juan@empresa.com",
        prompt_hash="abc123",
        device="Chrome/Windows",
        prompt_preview="hola mundo",
        response_hash="def456",
        response_preview="respuesta",
        model_used="gpt-4",
        tokens_used=45,
        was_duplicate_blocked=True,
        suspicious_pattern="override",
        success=False,
        error_message="upstream timeout",
        pii_detected_input=True,
        pii_detected_output=True,
        pii_entities="EMAIL_ADDRESS,PERSON",
    )

    new_id = insert_audit_log(entry)
    fetched = get_audit_log(new_id)

    assert fetched is not None
    assert fetched.id == new_id
    assert fetched.timestamp == entry.timestamp
    assert fetched.user_id == entry.user_id
    assert fetched.device == entry.device
    assert fetched.prompt_hash == entry.prompt_hash
    assert fetched.prompt_preview == entry.prompt_preview
    assert fetched.response_hash == entry.response_hash
    assert fetched.response_preview == entry.response_preview
    assert fetched.model_used == entry.model_used
    assert fetched.tokens_used == entry.tokens_used
    assert fetched.was_duplicate_blocked is True
    assert fetched.suspicious_pattern == entry.suspicious_pattern
    assert fetched.success is False
    assert fetched.error_message == entry.error_message
    assert fetched.pii_detected_input is True
    assert fetched.pii_detected_output is True
    assert fetched.pii_entities == "EMAIL_ADDRESS,PERSON"


def test_pii_fields_default_when_not_supplied(temp_db):
    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-07-31T10:00:00Z",
            user_id="a",
            prompt_hash="h1",
        )
    )

    fetched = get_audit_log(new_id)

    assert fetched is not None
    assert fetched.pii_detected_input is False
    assert fetched.pii_detected_output is False
    assert fetched.pii_entities is None


def test_pii_fields_round_trip_via_list_audit_logs(temp_db):
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-31T11:00:00Z",
            user_id="a",
            prompt_hash="h2",
            pii_detected_input=True,
            pii_detected_output=False,
            pii_entities="PHONE_NUMBER",
        )
    )

    entries = list_audit_logs()

    assert len(entries) == 1
    assert entries[0].pii_detected_input is True
    assert entries[0].pii_detected_output is False
    assert entries[0].pii_entities == "PHONE_NUMBER"


def test_role_and_denied_permission_default_to_none(temp_db):
    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-08-28T12:00:00Z",
            user_id="a",
            prompt_hash="h3",
        )
    )

    fetched = get_audit_log(new_id)

    assert fetched is not None
    assert fetched.role is None
    assert fetched.denied_permission is None


def test_role_and_denied_permission_round_trip(temp_db):
    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-08-28T12:05:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h4",
            success=True,
            role="user",
            denied_permission="query:byok",
        )
    )

    fetched = get_audit_log(new_id)

    assert fetched is not None
    assert fetched.role == "user"
    assert fetched.denied_permission == "query:byok"

    # And via list_audit_logs, the other read path (AuditQueryEntry's future source).
    entries = list_audit_logs()
    assert entries[0].role == "user"
    assert entries[0].denied_permission == "query:byok"


def test_session_id_defaults_to_none_when_not_supplied(temp_db):
    """PRD-008 STORY-008 AC 4 at the store level: a row written without a
    session is indistinguishable from one written before the column existed."""
    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-09-04T09:00:00Z",
            user_id="a",
            prompt_hash="h5",
        )
    )

    fetched = get_audit_log(new_id)

    assert fetched is not None
    assert fetched.session_id is None


def test_session_id_round_trips(temp_db):
    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-09-04T09:05:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h6",
            role="user",
            denied_permission=None,
            session_id="0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
        )
    )

    fetched = get_audit_log(new_id)

    assert fetched is not None
    assert fetched.session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"
    # The neighbours too: a miscount in insert_audit_log's column list shifts
    # every later value, which shows up here as a wrong neighbour rather than
    # only as a missing session.
    assert fetched.prompt_hash == "h6"
    assert fetched.role == "user"
    assert fetched.denied_permission is None

    # And via list_audit_logs, the other read path (AuditQueryEntry's future source).
    entries = list_audit_logs()
    assert entries[0].session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"


def test_session_id_survives_the_batched_read(temp_db):
    """`_row_to_audit_log` serves two row shapes: the `SELECT *` row and the
    plain dict decoded out of `_SUMMARY_SQL`'s hand-written `json_object(...)`.
    A column added to the mapper but not to that column list makes the batched
    `rows` figure fail on every call, so the agreement is asserted rather than
    assumed -- with one row carrying a session and one not."""
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-04T09:10:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h7",
            session_id="0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-04T09:15:00Z",
            user_id="juan@empresa.com",
            prompt_hash="h8",
        )
    )

    snapshot = summary_snapshot()

    assert snapshot.errors == {}
    assert snapshot.rows == list_audit_logs()
    assert [row.session_id for row in snapshot.rows] == [
        None,
        "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
    ]


def test_dedup_key_defaults_to_none_when_not_supplied(temp_db):
    """PRD-009 STORY-002 AC 4: a row written without a key is indistinguishable
    from one written before the column existed."""
    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-09-16T09:00:00Z",
            user_id="a",
            prompt_hash="h9",
        )
    )

    fetched = get_audit_log(new_id)

    assert fetched is not None
    assert fetched.dedup_key is None


def test_dedup_key_round_trips(temp_db):
    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-09-16T09:05:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h10",
            denied_permission=None,
            session_id="0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
            dedup_key="k",
        )
    )

    fetched = get_audit_log(new_id)

    assert fetched is not None
    assert fetched.dedup_key == "k"
    # The neighbours too, for the reason test_session_id_round_trips gives: a
    # miscount in insert_audit_log's column list shifts every later value.
    assert fetched.session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"
    assert fetched.prompt_hash == "h10"
    assert fetched.denied_permission is None

    entries = list_audit_logs()
    assert entries[0].dedup_key == "k"


def test_dedup_key_survives_the_batched_read(temp_db):
    """The other read shape: `_SUMMARY_SQL`'s hand-written `json_object(...)`.
    A key read by the mapper but missing from that list fails the batched
    `rows` figure on every call, so it is asserted, with one row carrying a key
    and one not."""
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-16T09:10:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h11",
            dedup_key="k",
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-16T09:15:00Z",
            user_id="juan@empresa.com",
            prompt_hash="h12",
        )
    )

    snapshot = summary_snapshot()

    assert snapshot.errors == {}
    assert snapshot.rows == list_audit_logs()
    assert [row.dedup_key for row in snapshot.rows] == [None, "k"]


def test_get_audit_log_missing_id_returns_none(temp_db):
    assert get_audit_log(999) is None


def test_schema_has_no_ip_or_location_column(temp_db):
    with get_connection() as conn:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]

    expected = {
        "id",
        "timestamp",
        "user_id",
        "device",
        "prompt_hash",
        "prompt_preview",
        "response_hash",
        "response_preview",
        "model_used",
        "tokens_used",
        "was_duplicate_blocked",
        "suspicious_pattern",
        "success",
        "error_message",
        "pii_detected_input",
        "pii_detected_output",
        "pii_entities",
        "role",
        "denied_permission",
        "session_id",  # PRD-008 STORY-002
        "dedup_key",  # PRD-009 STORY-002
        # PRD-011 STORY-009 (D6): which role a pattern hit was in, and whether
        # it was a block or a flag.
        "pattern_role",
        "pattern_action",
        # PRD-012 STORY-011 (D9): the profile that ran.
        "profile",
        # PRD-013 STORY-002 (Section 6.2): ingress, size, token split, delivery
        # flags, conversation key and the usage-limit verdict.
        "ingress",
        "message_count",
        "input_tokens",
        "output_tokens",
        "streamed",
        "has_tool_calls",
        "conversation_key",
        "limit_exceeded",
        # PRD-015 STORY-007 (Section 7.3): the names of ignored /v1 parameters.
        "ignored_params",
        # PRD-018 STORY-004 (D4): the idempotency key.
        "write_id",
        # PRD-020 STORY-006 (D13): the five provider columns.
        "provider",
        "upstream_model",
        "provider_trust",
        "pii_input_relaxed",
        "usage_estimated",
        # PRD-021 STORY-009 (F7, D14, D17): four delivery columns.
        "streamed_realtime",
        "reasoning_shown",
        "stream_redaction_divergence",
        "completion_id",
        # PRD-022 STORY-003 (F8, D10): seven request-trail and cache columns.
        "request_id",
        "attempt",
        "route_model",
        "fallback_reason",
        "skipped_providers",
        "cache_read_tokens",
        "cache_write_tokens",
        # PRD-024 STORY-004 (D4): the semantic tier's verdict columns.
        "semantic_outcome",
        "semantic_match_id",
        "semantic_similarity",
        # PRD-025 STORY-003 (D1, D9): stream state and reasoning evidence.
        "stream_state",
        "released_at",
        "stream_owner",
        "reasoning_hash",
        "reasoning_chars",
    }
    assert set(columns) == expected
    # PRD-022 D10 (STORY-003): "ip" matched as a word, not a substring -- the
    # new `skipped_providers` column contains the letters by accident.
    assert not any(
        "ip" in c.lower().split("_") or "location" in c.lower() for c in columns
    )


def test_count_audit_logs_empty_returns_zero(temp_db):
    assert count_audit_logs() == 0


def test_count_audit_logs_reflects_inserted_rows(temp_db):
    for i in range(3):
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-07-0{i + 1}T10:00:00Z",
                user_id="juan@empresa.com",
                prompt_hash=f"hash{i}",
            )
        )

    assert count_audit_logs() == 3


def test_list_audit_logs_orders_newest_first(temp_db):
    insert_audit_log(
        AuditLog(timestamp="2026-07-02T10:00:00Z", user_id="a", prompt_hash="h2")
    )
    insert_audit_log(
        AuditLog(timestamp="2026-07-04T10:00:00Z", user_id="a", prompt_hash="h4")
    )
    insert_audit_log(
        AuditLog(timestamp="2026-07-01T10:00:00Z", user_id="a", prompt_hash="h1")
    )

    entries = list_audit_logs()

    assert [entry.timestamp for entry in entries] == [
        "2026-07-04T10:00:00Z",
        "2026-07-02T10:00:00Z",
        "2026-07-01T10:00:00Z",
    ]


def test_list_audit_logs_respects_limit(temp_db):
    insert_audit_log(
        AuditLog(timestamp="2026-07-01T10:00:00Z", user_id="a", prompt_hash="h1")
    )
    insert_audit_log(
        AuditLog(timestamp="2026-07-02T10:00:00Z", user_id="a", prompt_hash="h2")
    )
    insert_audit_log(
        AuditLog(timestamp="2026-07-03T10:00:00Z", user_id="a", prompt_hash="h3")
    )

    entries = list_audit_logs(limit=2)

    assert len(entries) == 2
    assert [entry.timestamp for entry in entries] == [
        "2026-07-03T10:00:00Z",
        "2026-07-02T10:00:00Z",
    ]


def test_list_audit_logs_fewer_than_limit_returns_all(temp_db):
    insert_audit_log(
        AuditLog(timestamp="2026-07-01T10:00:00Z", user_id="a", prompt_hash="h1")
    )
    insert_audit_log(
        AuditLog(timestamp="2026-07-02T10:00:00Z", user_id="a", prompt_hash="h2")
    )

    entries = list_audit_logs(limit=100)

    assert len(entries) == 2


def test_count_blocked_duplicates_counts_only_flagged_rows(temp_db):
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-01T10:00:00Z",
            user_id="a",
            prompt_hash="h1",
            was_duplicate_blocked=True,
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-02T10:00:00Z",
            user_id="a",
            prompt_hash="h2",
            was_duplicate_blocked=True,
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-03T10:00:00Z",
            user_id="a",
            prompt_hash="h3",
            was_duplicate_blocked=False,
        )
    )

    assert count_blocked_duplicates() == 2


def test_count_blocked_suspicious_counts_only_flagged_rows(temp_db):
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-01T10:00:00Z",
            user_id="a",
            prompt_hash="h1",
            suspicious_pattern="override",
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-02T10:00:00Z",
            user_id="a",
            prompt_hash="h2",
            suspicious_pattern="admin mode",
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-03T10:00:00Z",
            user_id="a",
            prompt_hash="h3",
            suspicious_pattern=None,
        )
    )

    assert count_blocked_suspicious() == 2


# --- PRD-011 STORY-010: blocked_suspicious counts blocks only (D6) -----------


def _seed_block_flag_and_legacy() -> None:
    """One row of each pattern-carrying kind, newest first by timestamp:
    a block (user turn), a flag (tool turn), and a pre-PRD-011 row whose
    action and role were never written."""
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-23T11:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="hb",
            suspicious_pattern="ignore previous instructions",
            pattern_role="user",
            pattern_action="block",
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-23T10:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="hf",
            suspicious_pattern="ignore previous instructions",
            success=True,
            pattern_role="tool",
            pattern_action="flag",
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-01T10:00:00Z",
            user_id="juan@empresa.com",
            prompt_hash="hl",
            suspicious_pattern="override",
        )
    )


def test_count_blocked_suspicious_excludes_flags_and_keeps_legacy_rows(temp_db):
    """PRD-011 D6 / T8 / Risk 4. A flag row carries a pattern but was not
    blocked, so it must not move the counter. The legacy row (pattern_action
    IS NULL) still counts: every pre-PRD-011 row carrying a pattern was a
    block, and that is the whole reason the predicate is not simply
    `pattern_action = 'block'` -- that would silently drop every historical
    block from a figure an admin has been watching."""
    _seed_block_flag_and_legacy()

    assert count_blocked_suspicious() == 2


def test_summary_snapshot_blocked_suspicious_excludes_flags_and_keeps_legacy_rows(temp_db):
    """The snapshot's twin of the counter above (PRD-011 D6): the admin console
    and /stats read this one, and it must agree with the standalone read."""
    _seed_block_flag_and_legacy()

    snapshot = summary_snapshot()

    assert snapshot.errors == {}
    assert snapshot.blocked_suspicious == 2
    assert snapshot.blocked_suspicious == count_blocked_suspicious()


def test_summary_snapshot_rows_carry_pattern_role_and_action(temp_db):
    """STORY-010 AC 5: both fields are in the per-row JSON object itself, not
    merely defaulted to None by the mapper -- the raw `rows` value is decoded
    here, before `_row_to_audit_log` sees it."""
    _seed_block_flag_and_legacy()

    with get_connection() as conn:
        raw = conn.execute(database._SUMMARY_SQL, (100, 5, 5, 5, 5)).fetchone()  # PRD-022 STORY-015: fifth `?`
    entries = json.loads(raw["rows"])
    assert all({"pattern_role", "pattern_action"} <= set(entry) for entry in entries)
    assert [(e["pattern_role"], e["pattern_action"]) for e in entries] == [
        ("user", "block"),
        ("tool", "flag"),
        (None, None),
    ]

    snapshot = summary_snapshot()
    assert [(r.pattern_role, r.pattern_action) for r in snapshot.rows] == [
        ("user", "block"),
        ("tool", "flag"),
        (None, None),
    ]


def test_blocked_suspicious_predicate_is_shared():
    """STORY-010 AC 1: both counters use the PRD's predicate, as one text."""
    assert database._BLOCKED_SUSPICIOUS_WHERE == (
        "suspicious_pattern IS NOT NULL"
        " AND (pattern_action IS NULL OR pattern_action = 'block')"
    )
    assert f"WHERE {database._BLOCKED_SUSPICIOUS_WHERE})" in database._SUMMARY_SQL
    source = inspect.getsource(count_blocked_suspicious)
    assert "_BLOCKED_SUSPICIOUS_WHERE" in source
    assert "suspicious_pattern IS NOT NULL" not in source


def test_count_unique_users_deduplicates(temp_db):
    insert_audit_log(
        AuditLog(timestamp="2026-07-01T10:00:00Z", user_id="a", prompt_hash="h1")
    )
    insert_audit_log(
        AuditLog(timestamp="2026-07-02T10:00:00Z", user_id="a", prompt_hash="h2")
    )
    insert_audit_log(
        AuditLog(timestamp="2026-07-03T10:00:00Z", user_id="b", prompt_hash="h3")
    )

    assert count_unique_users() == 2


def test_count_successful_queries_counts_only_success_true(temp_db):
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-01T10:00:00Z",
            user_id="a",
            prompt_hash="h1",
            success=True,
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-02T10:00:00Z",
            user_id="a",
            prompt_hash="h2",
            success=True,
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-03T10:00:00Z",
            user_id="a",
            prompt_hash="h3",
            success=False,
        )
    )

    assert count_successful_queries() == 2


def test_top_models_ranked_by_count_desc(temp_db):
    for i in range(3):
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-07-0{i + 1}T10:00:00Z",
                user_id="a",
                prompt_hash=f"gpt{i}",
                model_used="gpt-4",
            )
        )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-04T10:00:00Z",
            user_id="a",
            prompt_hash="claude1",
            model_used="claude-3-sonnet",
        )
    )

    assert top_models() == ["gpt-4", "claude-3-sonnet"]


def test_top_models_respects_limit(temp_db):
    for i in range(3):
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-07-0{i + 1}T10:00:00Z",
                user_id="a",
                prompt_hash=f"m1-{i}",
                model_used="model-1",
            )
        )
    for i in range(2):
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-07-0{i + 4}T10:00:00Z",
                user_id="a",
                prompt_hash=f"m2-{i}",
                model_used="model-2",
            )
        )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-06T10:00:00Z",
            user_id="a",
            prompt_hash="m3-0",
            model_used="model-3",
        )
    )

    result = top_models(limit=2)

    assert result == ["model-1", "model-2"]


def test_top_users_ranked_by_count_desc(temp_db):
    for i in range(3):
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-07-0{i + 1}T10:00:00Z",
                user_id="a",
                prompt_hash=f"ha{i}",
            )
        )
    insert_audit_log(
        AuditLog(timestamp="2026-07-04T10:00:00Z", user_id="b", prompt_hash="hb1")
    )

    assert top_users() == ["a", "b"]


def test_aggregates_on_empty_db_return_zero_or_empty(temp_db):
    assert count_blocked_duplicates() == 0
    assert count_blocked_suspicious() == 0
    assert count_unique_users() == 0
    assert count_successful_queries() == 0
    assert count_pii_detected_queries() == 0
    assert top_models() == []
    assert top_users() == []
    assert top_pii_entities() == []


def test_count_pii_detected_queries_counts_input_or_output(temp_db):
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-01T10:00:00Z",
            user_id="a",
            prompt_hash="h1",
            pii_detected_input=True,
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-02T10:00:00Z",
            user_id="a",
            prompt_hash="h2",
            pii_detected_output=True,
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-03T10:00:00Z",
            user_id="a",
            prompt_hash="h3",
        )
    )

    assert count_pii_detected_queries() == 2


def test_top_pii_entities_ranked_by_frequency_desc(temp_db):
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-01T10:00:00Z",
            user_id="a",
            prompt_hash="h1",
            pii_entities="EMAIL_ADDRESS,PERSON",
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-02T10:00:00Z",
            user_id="a",
            prompt_hash="h2",
            pii_entities="EMAIL_ADDRESS",
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-03T10:00:00Z",
            user_id="a",
            prompt_hash="h3",
            pii_entities="PHONE_NUMBER",
        )
    )

    # EMAIL_ADDRESS: 2, PERSON: 1, PHONE_NUMBER: 1 -- no tie at the top
    assert top_pii_entities()[0] == "EMAIL_ADDRESS"
    assert set(top_pii_entities()) == {"EMAIL_ADDRESS", "PERSON", "PHONE_NUMBER"}


def test_top_pii_entities_respects_limit(temp_db):
    for i in range(3):
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-07-0{i + 1}T10:00:00Z",
                user_id="a",
                prompt_hash=f"e{i}",
                pii_entities="EMAIL_ADDRESS",
            )
        )
    for i in range(2):
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-07-0{i + 4}T10:00:00Z",
                user_id="a",
                prompt_hash=f"p{i}",
                pii_entities="PERSON",
            )
        )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-06T10:00:00Z",
            user_id="a",
            prompt_hash="l1",
            pii_entities="LOCATION",
        )
    )

    assert top_pii_entities(limit=2) == ["EMAIL_ADDRESS", "PERSON"]


def test_top_pii_entities_counts_each_entity_in_a_multi_entity_value(temp_db):
    """One row holding three entities contributes one to each of the three.

    STORY-009 moved this count from a Python loop into a recursive CTE. The
    split is now the database's job, so the case that proves the split happens
    at all is a value with commas in it.
    """
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-01T10:00:00Z",
            user_id="a",
            prompt_hash="m1",
            pii_entities="EMAIL_ADDRESS,PERSON,LOCATION",
        )
    )
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-02T10:00:00Z",
            user_id="a",
            prompt_hash="m2",
            pii_entities="PERSON",
        )
    )

    # PERSON: 2, EMAIL_ADDRESS: 1, LOCATION: 1 -- the two 1s tie and sort by name
    assert top_pii_entities() == ["PERSON", "EMAIL_ADDRESS", "LOCATION"]


def test_top_pii_entities_breaks_ties_by_entity_name(temp_db):
    """Equal counts order by entity name -- a chosen rule, not an inherited one.

    The implementation this replaced sorted a dict by count alone, which Python
    resolves stably over insertion order, so ties fell out as "whichever row the
    database returned first". That was incidental and not reproducible across
    instances. STORY-009 pins `ORDER BY COUNT(*) DESC, entity ASC` instead.

    The rows are inserted in a deliberately non-alphabetical order: under the old
    behavior this would have returned them as inserted, so the test fails if row
    order ever decides the outcome again.
    """
    for index, entity in enumerate(("PERSON", "LOCATION", "EMAIL_ADDRESS")):
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-07-0{index + 1}T10:00:00Z",
                user_id="a",
                prompt_hash=f"t{index}",
                pii_entities=entity,
            )
        )

    # All three tie at 1, so entity name alone decides.
    assert top_pii_entities() == ["EMAIL_ADDRESS", "LOCATION", "PERSON"]


def test_top_pii_entities_counts_repeats_within_one_value(temp_db):
    """A value repeating an entity counts it twice, from that one row.

    The count is over entities, not over rows -- the case a `DISTINCT` or a
    row-counting rewrite would quietly get wrong.
    """
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-01T10:00:00Z",
            user_id="a",
            prompt_hash="r1",
            pii_entities="PERSON,PERSON,EMAIL_ADDRESS",
        )
    )

    # PERSON: 2 and EMAIL_ADDRESS: 1, both out of a single row.
    assert top_pii_entities() == ["PERSON", "EMAIL_ADDRESS"]


def test_top_pii_entities_ignores_rows_without_pii(temp_db):
    """Rows leaving `pii_entities` at NULL contribute nothing -- not None, not "".

    A table with rows but no PII-bearing ones is the other half of the empty
    case; the empty *table* is covered by
    `test_aggregates_on_empty_db_return_zero_or_empty` above.
    """
    insert_audit_log(
        AuditLog(
            timestamp="2026-07-01T10:00:00Z",
            user_id="a",
            prompt_hash="n1",
            pii_entities="PERSON",
        )
    )
    for index in range(2):
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-07-0{index + 2}T10:00:00Z",
                user_id="a",
                prompt_hash=f"n{index + 2}",
            )
        )

    assert top_pii_entities() == ["PERSON"]


# --------------------------------------------------------------------------
# PRD-007 STORY-010: the batched summary read
# --------------------------------------------------------------------------


def _seed_summary_fixture() -> None:
    """A table with something to say about every one of the ten figures.

    Deliberately includes two rows sharing a timestamp: `list_audit_logs`
    orders by `timestamp DESC` alone, so a tie is where the batched read's
    `json_group_array` over an ordered subquery would diverge first if it did
    not preserve order.
    """
    rows = [
        # (timestamp, user, model, duplicate, suspicious, success, pii)
        ("2026-07-09T10:00:00Z", "alice", "gpt-4", 0, None, 1, "PERSON,EMAIL_ADDRESS"),
        ("2026-07-09T10:00:00Z", "bob", "gpt-4", 1, None, 1, None),
        ("2026-07-08T10:00:00Z", "alice", "claude-3", 0, "injection", 0, "PERSON"),
        ("2026-07-07T10:00:00Z", "carol", "gpt-4", 0, None, 1, "EMAIL_ADDRESS"),
        ("2026-07-06T10:00:00Z", "alice", "claude-3", 1, "leak", 1, None),
        ("2026-07-05T10:00:00Z", "bob", None, 0, None, 0, "PHONE_NUMBER"),
    ]
    for index, (ts, user, model, dup, suspicious, success, pii) in enumerate(rows):
        insert_audit_log(
            AuditLog(
                timestamp=ts,
                user_id=user,
                prompt_hash=f"h{index}",
                model_used=model,
                was_duplicate_blocked=bool(dup),
                suspicious_pattern=suspicious,
                success=bool(success),
                pii_detected_input=bool(pii),
                pii_entities=pii,
            )
        )


def _individually(row_limit: int = 100, ranked_limit: int = 5) -> dict:
    """The same ten figures, read the old way — the batched read's oracle."""
    return {
        "rows": list_audit_logs(limit=row_limit),
        "total_recorded": count_audit_logs(),
        "blocked_duplicates": count_blocked_duplicates(),
        "blocked_suspicious": count_blocked_suspicious(),
        "unique_users": count_unique_users(),
        "successful_queries": count_successful_queries(),
        "pii_detected_queries": count_pii_detected_queries(),
        "top_models": top_models(limit=ranked_limit),
        "top_users": top_users(limit=ranked_limit),
        "top_pii_entities": top_pii_entities(limit=ranked_limit),
        # PRD-013 6.10: three additive figures (STORY-006).
        "input_tokens": sum_input_tokens(),
        "output_tokens": sum_output_tokens(),
        "blocked_usage_limits": count_blocked_usage_limits(),
        # PRD-022 STORY-015: the three `/stats`-only figures.
        "fallback_answers": database._count_fallback_answers(),
        "failed_attempts": database._count_failed_attempts(),
        "answers_by_provider": database._top_answering_providers(limit=ranked_limit),
    }


class _RecordingConnection:
    """Counts the statements that reach the database, and delegates the rest.

    The same proxy idiom `test_init_db_issues_no_alter_when_schema_is_current`
    uses: the libSQL connection has no tracing hook, so the instrument is a
    wrapper rather than `set_trace_callback`.
    """

    def __init__(self, conn, statements):
        self._conn = conn
        self._statements = statements

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self._conn.__exit__(*exc_info)

    def execute(self, sql, *parameters):
        self._statements.append(sql)
        return self._conn.execute(sql, *parameters)

    def cursor(self):
        return self._conn.cursor()


def _count_statements(monkeypatch) -> list:
    statements: list = []
    real_get_connection = database.get_connection
    monkeypatch.setattr(
        database,
        "get_connection",
        lambda: _RecordingConnection(real_get_connection(), statements),
    )
    return statements


def test_summary_snapshot_agrees_with_the_individual_reads(temp_db):
    """AC 5. Every figure identical to the function it replaces a call to.

    `rows` is compared as a whole ordered list of AuditLog objects, not a
    field subset: the batched path carries them through `json_object`, where
    the INTEGER columns arrive as 0/1 and would quietly stop being bools.
    """
    _seed_summary_fixture()

    snapshot = summary_snapshot()
    expected = _individually()

    assert snapshot.errors == {}
    assert set(snapshot.figures) == set(SUMMARY_FIGURES)
    for name in SUMMARY_FIGURES:
        assert snapshot.figures[name] == expected[name], name


def test_summary_snapshot_types_match_the_standalone_functions(temp_db):
    """AC 2. Each figure individually addressable, with today's type."""
    _seed_summary_fixture()

    snapshot = summary_snapshot()

    assert isinstance(snapshot.rows, list)
    assert all(isinstance(entry, AuditLog) for entry in snapshot.rows)
    assert isinstance(snapshot.rows[0].was_duplicate_blocked, bool)
    assert isinstance(snapshot.rows[0].success, bool)
    for name in (
        "total_recorded",
        "blocked_duplicates",
        "blocked_suspicious",
        "unique_users",
        "successful_queries",
        "pii_detected_queries",
        # PRD-013 6.10: three additive figures (STORY-006).
        "input_tokens",
        "output_tokens",
        "blocked_usage_limits",
    ):
        assert isinstance(snapshot.figures[name], int), name
    for name in ("top_models", "top_users", "top_pii_entities"):
        assert isinstance(snapshot.figures[name], list), name
        assert all(isinstance(item, str) for item in snapshot.figures[name]), name


def test_summary_snapshot_on_an_empty_database(temp_db):
    """Six zeros and four empty lists — no figure missing, no error."""
    snapshot = summary_snapshot()

    assert snapshot.errors == {}
    assert snapshot.figures == {
        "rows": [],
        "total_recorded": 0,
        "blocked_duplicates": 0,
        "blocked_suspicious": 0,
        "unique_users": 0,
        "successful_queries": 0,
        "pii_detected_queries": 0,
        "top_models": [],
        "top_users": [],
        "top_pii_entities": [],
        # PRD-013 6.10: three additive figures, 0 on an empty table (STORY-006).
        "input_tokens": 0,
        "output_tokens": 0,
        "blocked_usage_limits": 0,
        # PRD-022 STORY-015: the three `/stats`-only figures.
        "fallback_answers": 0,
        "failed_attempts": 0,
        "answers_by_provider": [],
    }
    assert snapshot.figures == _individually()


def test_summary_snapshot_isolation_of_one_bad_decode(temp_db, monkeypatch):
    """AC 3, decode layer: one figure fails, the other nine still arrive."""
    _seed_summary_fixture()

    def boom(value):
        raise ValueError("decode exploded")

    monkeypatch.setitem(database._SUMMARY_DECODERS, "top_users", boom)

    snapshot = summary_snapshot()

    assert set(snapshot.errors) == {"top_users"}
    assert str(snapshot.errors["top_users"]) == "decode exploded"
    expected = _individually()
    for name in SUMMARY_FIGURES:
        if name == "top_users":
            continue
        assert snapshot.figures[name] == expected[name], name
    # The partition holds: no figure silently in neither.
    assert set(snapshot.figures) | set(snapshot.errors) == set(SUMMARY_FIGURES)


def test_summary_snapshot_isolation_names_the_one_broken_figure(temp_db, monkeypatch):
    """AC 3, the case Risk 6 is about.

    The statement is broken, so there are no columns to attribute anything to,
    and exactly one of the standalone reads is broken behind it. The caller
    must still learn *which* figure failed and still receive the other nine —
    which is what a naive all-or-nothing collapse would have destroyed.
    """
    _seed_summary_fixture()
    monkeypatch.setattr(
        database, "_SUMMARY_SQL", "SELECT * FROM no_such_table_at_all"
    )

    def boom():
        raise StorageError("this one figure is broken")

    monkeypatch.setattr(database, "count_unique_users", boom)

    snapshot = summary_snapshot()

    assert set(snapshot.errors) == {"unique_users"}
    assert "this one figure is broken" in str(snapshot.errors["unique_users"])
    expected = _individually()
    for name in SUMMARY_FIGURES:
        if name == "unique_users":
            continue
        assert snapshot.figures[name] == expected[name], name


def test_summary_snapshot_reports_every_figure_when_the_table_is_gone(
    temp_db, monkeypatch
):
    """An outage reads as an outage: ten named errors, not one blank result."""
    _seed_summary_fixture()
    with get_connection() as conn:
        conn.execute("DROP TABLE audit_logs")

    snapshot = summary_snapshot()

    assert set(snapshot.errors) == set(SUMMARY_FIGURES)
    assert snapshot.figures == {}
    assert all(isinstance(exc, StorageError) for exc in snapshot.errors.values())
    # Accessing a failed figure raises its own error rather than returning None.
    with pytest.raises(StorageError):
        snapshot.total_recorded


def test_summary_snapshot_issues_one_round_trip(temp_db, monkeypatch):
    """AC 1, proved rather than asserted in prose.

    The evidence PRD-007 Section 12 Phase 3 asks for — a measured round-trip
    count — and the contrast that makes it mean something: the same ten figures
    read the old way issue ten statements.
    """
    _seed_summary_fixture()

    statements = _count_statements(monkeypatch)
    summary_snapshot()

    assert statements, "the proxy captured nothing -- the patch did not take"
    assert len(statements) == 1, statements

    statements.clear()
    _individually()
    # PRD-013 STORY-006: ten figures became thirteen.
    # PRD-022 STORY-015: thirteen became sixteen.
    assert len(statements) == 16, statements


def test_summary_snapshot_limits_are_parameters(temp_db):
    """AC 6. Both limits are arguments, and they are not the same argument.

    row_limit and ranked_limit differ deliberately: if the four positional
    parameters were ever bound in the wrong order, equal values would hide it.
    """
    _seed_summary_fixture()

    snapshot = summary_snapshot(row_limit=2, ranked_limit=1)

    assert len(snapshot.rows) == 2
    assert snapshot.rows == list_audit_logs(limit=2)
    assert len(snapshot.top_models) == 1
    assert len(snapshot.top_users) == 1
    assert len(snapshot.top_pii_entities) == 1
    assert snapshot.top_models == top_models(limit=1)
    assert snapshot.top_users == top_users(limit=1)
    assert snapshot.top_pii_entities == top_pii_entities(limit=1)
    # The counts are whole-table figures and no limit touches them.
    assert snapshot.total_recorded == count_audit_logs()


def test_summary_snapshot_leaves_the_ten_standalone_signatures_unchanged(temp_db):
    """AC 4. The ten are public surface STORY-006 promised not to change — and
    the fallback in `summary_snapshot()` is built out of them."""
    # Return annotations included: AC 2 requires the batched read to hand back
    # `int`, `list[str]` and `list[AuditLog]`, and these are where those types
    # are declared.
    expected = {
        # PRD-021 F7 (STORY-013): the two audit readers gain a trailing,
        # defaulted `completion_id` (exact-match filter for GET /audit); the
        # STORY-006 positional/keyword calls and return types are unchanged.
        # PRD-022 STORY-003 (F8, D10): a second trailing, defaulted
        # `request_id` filter, the same kind; earlier calls are unchanged.
        "list_audit_logs": (
            "(limit: int = 100, user_id: Optional[str] = None,"
            " completion_id: Optional[str] = None,"
            " request_id: Optional[str] = None)"
            " -> list[app.db.models.AuditLog]"
        ),
        "count_audit_logs": (
            "(user_id: Optional[str] = None, completion_id: Optional[str] = None,"
            " request_id: Optional[str] = None) -> int"
        ),
        "count_blocked_duplicates": "() -> int",
        "count_blocked_suspicious": "() -> int",
        "count_unique_users": "() -> int",
        "count_successful_queries": "() -> int",
        "count_pii_detected_queries": "() -> int",
        "top_models": "(limit: int = 5) -> list[str]",
        "top_users": "(limit: int = 5) -> list[str]",
        "top_pii_entities": "(limit: int = 5) -> list[str]",
    }
    for name, signature in expected.items():
        assert str(inspect.signature(getattr(database, name))) == signature, name


def test_count_audit_logs_still_scopes_by_user(temp_db):
    """AC 4, the one the story calls out: `GET /audit` scopes with this, so it
    is not the summary's to fold away."""
    _seed_summary_fixture()

    assert count_audit_logs() == 6
    assert count_audit_logs(user_id="alice") == 3
    assert count_audit_logs(user_id="bob") == 2
    assert count_audit_logs(user_id="nobody") == 0


# --------------------------------------------------------------------------
# PRD-005 STORY-002: users table + CRUD helpers
# --------------------------------------------------------------------------


def test_init_db_creates_users_table(temp_db):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
    assert row is not None


def test_users_schema_matches_expected_columns(temp_db):
    """Pins the identity schema, including the explicit NOT NULL on user_id.

    Outside INTEGER PRIMARY KEY, SQLite lets a PRIMARY KEY column hold NULL --
    and more than one row of them -- so dropping that NOT NULL would silently
    allow nameless users in the table that answers "who is this".
    """
    with get_connection() as conn:
        info = list(conn.execute("PRAGMA table_info(users)"))

    columns = {row["name"]: row for row in info}
    assert set(columns) == {
        "user_id",
        "role",
        "token_hash",
        "active",
        "created_at",
        # PRD-013 STORY-008: the per-user limit overrides.
        "token_budget_daily",
        "requests_per_minute",
    }
    for name in ("user_id", "role", "token_hash", "active", "created_at"):
        assert columns[name]["notnull"] == 1, f"{name} must be NOT NULL"
    # NULL is "use the role's limit" (PRD-013 Section 6.6), so these two must
    # stay nullable with no default.
    for name in ("token_budget_daily", "requests_per_minute"):
        assert columns[name]["notnull"] == 0, f"{name} must be nullable"
        assert columns[name]["dflt_value"] is None, f"{name} must have no default"
    assert columns["active"]["dflt_value"] == "1"
    assert columns["user_id"]["pk"] == 1
    assert all(
        columns[name]["pk"] == 0
        for name in ("role", "token_hash", "active", "created_at")
    )


def test_init_db_creates_users_token_hash_index(temp_db):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='index' AND name='idx_users_token_hash'"
        ).fetchone()
    assert row is not None


def test_init_db_is_idempotent_for_users_table(temp_db):
    """init_db() runs on every Reflex hot reload (chat_ui/chat_ui/chat_ui.py:24),
    so a re-issued CREATE must stay a no-op rather than raising."""
    init_db()
    init_db()
    init_db()

    insert_user(User(user_id="ana", role="user", token_hash="hash-ana"))

    assert count_active_users() == 1
    with get_connection() as conn:
        index = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='index' AND name='idx_users_token_hash'"
        ).fetchone()
    assert index is not None


def test_init_db_adds_users_table_to_pre_rbac_database(uninitialized_db, db_connect):
    """A new *table* needs no ALTER-based migration: CREATE TABLE IF NOT EXISTS
    reaches an existing database file, unlike a new column. This is why
    `users` needed no entry in any added-columns mapping.

    PRD-010 STORY-010 gave `_add_missing_columns` a second *table* to converge
    (`chat_messages`), not a second mechanism -- the argument here is unchanged:
    tables arrive through CREATE, columns through ALTER."""
    _create_pre_pii_database(db_connect, uninitialized_db)  # audit_logs only -- no users table

    init_db()

    with get_connection() as conn:
        tables = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    assert {"audit_logs", "users"} <= tables
    assert count_active_users() == 0

    # The legacy audit row is untouched by the new table.
    assert count_audit_logs() == 1
    assert get_audit_log(1).user_id == "juan@empresa.com"


# ---------------------------------------------------------------------------
# Transcript schema (PRD-008 STORY-002)
#
# These assert the DDL **constants**, not PRAGMA table_info, and that is not an
# oversight: STORY-002 declares the schema and STORY-003 is what teaches
# init_db() to execute it, so there is no chat_sessions table to interrogate
# yet. STORY-003 owns the PRAGMA assertions; these own the declarations, and
# they keep holding afterwards.
#
# STORY-003 has since landed: its PRAGMA half is the section headed
# "Transcript schema, as built (PRD-008 STORY-003)" below.
# ---------------------------------------------------------------------------

#: The ChatMessage metadata a restored bubble needs, per PRD Section 6. Named
#: here so a dropped column names itself in the failure rather than showing up
#: as a bare `assert False`.
_RESTORABLE_MESSAGE_FIELDS = (
    "prompt",
    "model_used",
    "tokens_used",
    "audit_id",
    "pii_redacted",
    "pii_entities",
    "pattern",
    "required_permission",
    "first_query_at",
    "detail",
)


def _declared_columns(ddl: str) -> list[str]:
    """The column names of a CREATE TABLE, in declaration order."""
    body = ddl.split("(", 1)[1].rsplit(")", 1)[0]
    return [line.strip().split()[0] for line in body.splitlines() if line.strip()]


@pytest.mark.parametrize(
    "ddl",
    [CREATE_CHAT_SESSIONS_TABLE, CREATE_CHAT_MESSAGES_TABLE],
    ids=["chat_sessions", "chat_messages"],
)
def test_chat_table_ddl_declares_if_not_exists(ddl):
    """init_db() runs at import time on every Reflex hot reload and on every
    instance boot (PRD-008 Risk 7), so both CREATEs have to be no-ops the second
    time. IF NOT EXISTS is what makes them idempotent by construction."""
    assert "CREATE TABLE IF NOT EXISTS" in ddl


def test_chat_sessions_key_columns_declare_not_null_explicitly():
    """Outside INTEGER PRIMARY KEY, SQLite lets a PRIMARY KEY column hold NULL
    -- and more than one row of them -- so dropping the explicit NOT NULL would
    silently allow unowned, unaddressable conversations. Same reasoning as
    test_users_schema_matches_expected_columns, one table over.
    """
    assert "session_id TEXT PRIMARY KEY NOT NULL" in CREATE_CHAT_SESSIONS_TABLE
    assert "user_id TEXT NOT NULL" in CREATE_CHAT_SESSIONS_TABLE
    assert _declared_columns(CREATE_CHAT_SESSIONS_TABLE) == [
        "session_id",
        "user_id",
        "title",
        "created_at",
        "updated_at",
    ]


def test_chat_messages_ddl_orders_by_an_autoincrement_key():
    """PRD Section 6, Ordering: messages are read ORDER BY id ASC and never by
    timestamp, because a TEXT timestamp ties arbitrarily when two rows share a
    second. The key is the order, so it has to be an autoincrement one."""
    assert "id INTEGER PRIMARY KEY AUTOINCREMENT" in CREATE_CHAT_MESSAGES_TABLE


@pytest.mark.parametrize("field", _RESTORABLE_MESSAGE_FIELDS)
def test_chat_messages_ddl_carries_every_restorable_chat_message_field(field):
    """A restored bubble renders through the same rx.match as a live one, so
    every field that verdict rendering reads needs somewhere to live. A missing
    column here is a bubble that comes back different after a reload."""
    assert field in _declared_columns(CREATE_CHAT_MESSAGES_TABLE)


def test_chat_messages_ddl_requires_the_columns_every_bubble_has():
    for column in ("session_id", "kind", "content", "created_at"):
        assert f"{column} TEXT NOT NULL" in CREATE_CHAT_MESSAGES_TABLE


def test_chat_messages_pii_redacted_follows_the_boolean_convention():
    """audit_logs stores booleans as INTEGER NOT NULL DEFAULT 0 throughout;
    one table storing them differently is how a truthiness bug gets in."""
    assert "pii_redacted INTEGER NOT NULL DEFAULT 0" in CREATE_CHAT_MESSAGES_TABLE


@pytest.mark.parametrize(
    "field", ["duplicate_relative_info", "duplicate_release_info"]
)
def test_chat_messages_ddl_stores_no_humanized_duplicate_copy(field):
    """PRD Section 6: "the humanized copy is recomputed on load, not stored, so
    it stays relative to *now*."

    This test looks like it is asserting an omission, and it is -- deliberately.
    A stored "2m ago" is wrong the moment it is read back, so these two fields
    of ChatMessage are the only ones without a column, and someone adding one
    to "finish the mapping" should fail here rather than ship a transcript that
    lies about when things happened.
    """
    assert field not in CREATE_CHAT_MESSAGES_TABLE


def test_chat_messages_declares_no_foreign_key():
    """SQLite enforces foreign keys only under PRAGMA foreign_keys=ON per
    connection, and the shared libSQL client gives no place to guarantee that on
    every path. A declared-but-unenforced constraint reads as a guarantee it is
    not; delete_chat_session()'s single transaction is the enforcement."""
    assert "REFERENCES" not in CREATE_CHAT_MESSAGES_TABLE.upper()
    assert "FOREIGN KEY" not in CREATE_CHAT_MESSAGES_TABLE.upper()


def test_chat_indexes_cover_the_two_read_paths():
    """The rail lists a user's sessions newest-activity-first, and a transcript
    reads one session in key order. Those are the only two access paths the PRD
    has, and these are their indexes."""
    assert "CREATE INDEX IF NOT EXISTS" in CREATE_CHAT_SESSIONS_USER_INDEX
    assert (
        "idx_chat_sessions_user_updated ON chat_sessions(user_id, updated_at DESC)"
        in CREATE_CHAT_SESSIONS_USER_INDEX
    )

    assert "CREATE INDEX IF NOT EXISTS" in CREATE_CHAT_MESSAGES_SESSION_INDEX
    assert (
        "idx_chat_messages_session_id ON chat_messages(session_id, id)"
        in CREATE_CHAT_MESSAGES_SESSION_INDEX
    )


def test_chat_session_indexes_are_not_unique():
    """Unlike idx_users_token_hash, these order and filter rather than claim
    uniqueness -- one user has many sessions, one session has many messages."""
    assert "UNIQUE" not in CREATE_CHAT_SESSIONS_USER_INDEX.upper()
    assert "UNIQUE" not in CREATE_CHAT_MESSAGES_SESSION_INDEX.upper()


def test_audit_logs_added_columns_carries_a_nullable_session_id():
    """Nullable with no default is what lets a request that omits session_id
    write NULL (PRD Section 10), and it is what keeps
    test_added_columns_declaring_not_null_also_declare_a_default satisfied.

    Declared in both places, like every other migrated column: the mapping
    upgrades an old database, the CREATE is what a fresh one is built to.
    """
    assert AUDIT_LOGS_ADDED_COLUMNS["session_id"] == "TEXT"
    assert "session_id TEXT" in CREATE_AUDIT_LOGS_TABLE


def test_audit_logs_added_columns_carries_a_nullable_dedup_key():
    """PRD-009 STORY-002. No default, on purpose (D6): rows written before the
    column existed stay NULL and are never backfilled, and a NULL key can never
    match a duplicate lookup.

    Declared in both places, like session_id above.
    """
    assert AUDIT_LOGS_ADDED_COLUMNS["dedup_key"] == "TEXT"
    assert "dedup_key TEXT" in CREATE_AUDIT_LOGS_TABLE


def test_audit_logs_dedup_index_is_the_lookup_access_path():
    """The column order is the lookup's (PRD-009 Section 6.3): equality on
    user_id, equality on dedup_key, range on timestamp.

    Not UNIQUE: the same key legitimately repeats -- a duplicate-blocked row, a
    failure or a denial carries the key of the request it answered.
    """
    assert "CREATE INDEX IF NOT EXISTS" in CREATE_AUDIT_LOGS_DEDUP_INDEX
    assert (
        "idx_audit_logs_dedup ON audit_logs(user_id, dedup_key, timestamp)"
        in CREATE_AUDIT_LOGS_DEDUP_INDEX
    )
    assert "UNIQUE" not in CREATE_AUDIT_LOGS_DEDUP_INDEX.upper()


def test_every_added_column_is_also_declared_in_the_create():
    """The pair is the invariant, not a coincidence of this one column: a column
    in only the mapping means every fresh deployment ALTERs its own brand-new
    table on first boot."""
    declared = _declared_columns(CREATE_AUDIT_LOGS_TABLE)
    for name in AUDIT_LOGS_ADDED_COLUMNS:
        assert name in declared, f"{name} is migrated in but never created"


def test_audit_log_carries_session_id_without_breaking_construction():
    """session_id sits before id so the surrogate key stays the trailing field,
    matching AuditLog's and User's existing shape."""
    assert AuditLog(
        timestamp="2026-09-03T10:00:00Z", user_id="ana@empresa.com", prompt_hash="abc"
    ).session_id is None

    carried = AuditLog(
        timestamp="2026-09-03T10:00:00Z",
        user_id="ana@empresa.com",
        prompt_hash="abc",
        session_id="0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
    )
    assert carried.session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"

    names = [field.name for field in dataclasses.fields(AuditLog)]
    # PRD-009 STORY-002 appended dedup_key after session_id, and PRD-011
    # STORY-009 (D6) appended pattern_role and pattern_action after that, and
    # PRD-012 STORY-011 (D9) appended profile, and PRD-013 STORY-002 (Section
    # 6.2) appended eight more after profile, and PRD-015 STORY-007 appended
    # ignored_params, and PRD-018 STORY-004 (D4) appended write_id, and PRD-020
    # STORY-006 (D13) appended five provider columns after that, and PRD-021
    # STORY-009 (F7) four delivery columns, and PRD-022 STORY-003 (D10) seven
    # request-trail and cache columns. The claim is unchanged: the surrogate
    # key stays the trailing field.
    # PRD-024 STORY-004 (D4): three semantic_* fields follow cache_write_tokens,
    # before id, so [-32:] -> [-35:].
    assert names[-40:] == [
        "session_id", "dedup_key", "pattern_role", "pattern_action", "profile",
        "ingress", "message_count", "input_tokens", "output_tokens",
        "streamed", "has_tool_calls", "conversation_key", "limit_exceeded",
        "ignored_params", "write_id",
        "provider", "upstream_model", "provider_trust", "pii_input_relaxed",
        "usage_estimated",
        "streamed_realtime", "reasoning_shown", "stream_redaction_divergence",
        "completion_id",
        "request_id", "attempt", "route_model", "fallback_reason",
        "skipped_providers", "cache_read_tokens", "cache_write_tokens",
        "semantic_outcome", "semantic_match_id", "semantic_similarity",
        # PRD-025 STORY-003: five more before id.
        "stream_state", "released_at", "stream_owner", "reasoning_hash", "reasoning_chars",
        "id",
    ]


def test_audit_log_carries_dedup_key_without_breaking_construction():
    """PRD-009 STORY-002: optional and defaulted, so every existing keyword
    construction of AuditLog -- log_query, the migration script -- is untouched."""
    assert AuditLog(
        timestamp="2026-09-16T10:00:00Z", user_id="ana@empresa.com", prompt_hash="abc"
    ).dedup_key is None

    carried = AuditLog(
        timestamp="2026-09-16T10:00:00Z",
        user_id="ana@empresa.com",
        prompt_hash="abc",
        dedup_key="k",
    )
    assert carried.dedup_key == "k"


def test_chat_messages_added_columns_carries_a_nullable_history_trimmed():
    """PRD-010 STORY-010. Nullable with no default, and the distinction is the
    feature: NULL is "written before this PRD" and 0 is "this send dropped
    nothing", so a restored transcript can tell a pre-feature row from a send
    that trimmed nothing. INTEGER NOT NULL DEFAULT 0 would report both as the
    second, which is a footer that lies about what was sent.

    Declared in both places, like every migrated column on audit_logs above.
    """
    assert CHAT_MESSAGES_ADDED_COLUMNS == {"history_trimmed": "INTEGER"}
    assert "history_trimmed INTEGER" in CREATE_CHAT_MESSAGES_TABLE
    assert "NOT NULL" not in CHAT_MESSAGES_ADDED_COLUMNS["history_trimmed"].upper()
    assert "DEFAULT" not in CHAT_MESSAGES_ADDED_COLUMNS["history_trimmed"].upper()


def test_every_chat_messages_added_column_is_also_declared_in_the_create():
    """The twin of test_every_added_column_is_also_declared_in_the_create, one
    table over. Same invariant and the same reason: a column in only the mapping
    means every fresh deployment ALTERs its own brand-new table on first boot."""
    declared = _declared_columns(CREATE_CHAT_MESSAGES_TABLE)
    for name in CHAT_MESSAGES_ADDED_COLUMNS:
        assert name in declared, f"{name} is migrated in but never created"


def test_chat_messages_added_columns_declaring_not_null_also_declare_a_default():
    """The twin of test_added_columns_declaring_not_null_also_declare_a_default.

    Vacuous today -- the mapping holds one nullable column -- and written for
    the entry after it: SQLite rejects ADD COLUMN NOT NULL without a DEFAULT,
    and the violation surfaces only against a database that predates the column,
    so it passes every fresh-database test and breaks on exactly the deployments
    the migration exists to serve.
    """
    for name, ddl in CHAT_MESSAGES_ADDED_COLUMNS.items():
        declaration = ddl.upper()
        if "NOT NULL" in declaration:
            assert "DEFAULT" in declaration, (
                f"{name}: NOT NULL requires a DEFAULT -- "
                f"SQLite rejects ADD COLUMN NOT NULL without one"
            )
            assert "DEFAULT NULL" not in declaration, (
                f"{name}: DEFAULT NULL does not satisfy NOT NULL"
            )


def test_users_added_columns_carries_two_nullable_limits():
    """PRD-013 STORY-008. Nullable with no default, and the NULL is the
    feature: it means "use the role's limit" (Section 6.6), which is the true
    value for every user that predates the columns. A default of any number
    would silently give every existing user an override.

    Declared in both places, like every migrated column on the other two tables.
    """
    assert USERS_ADDED_COLUMNS == {
        "token_budget_daily": "INTEGER",
        "requests_per_minute": "INTEGER",
    }
    for name, ddl in USERS_ADDED_COLUMNS.items():
        assert f"{name} INTEGER" in CREATE_USERS_TABLE
        assert "NOT NULL" not in ddl.upper()
        assert "DEFAULT" not in ddl.upper()


def test_every_users_added_column_is_also_declared_in_the_create():
    """The third twin of test_every_added_column_is_also_declared_in_the_create,
    for the same reason: a column only in the mapping means every fresh
    deployment ALTERs its own brand-new table on first boot."""
    declared = _declared_columns(CREATE_USERS_TABLE)
    for name in USERS_ADDED_COLUMNS:
        assert name in declared, f"{name} is migrated in but never created"


def test_users_added_columns_declaring_not_null_also_declare_a_default():
    """The third twin of
    test_added_columns_declaring_not_null_also_declare_a_default. Vacuous today,
    since both entries are nullable, and written for the next entry."""
    for name, ddl in USERS_ADDED_COLUMNS.items():
        declaration = ddl.upper()
        if "NOT NULL" in declaration:
            assert "DEFAULT" in declaration, (
                f"{name}: NOT NULL requires a DEFAULT -- "
                f"SQLite rejects ADD COLUMN NOT NULL without one"
            )
            assert "DEFAULT NULL" not in declaration, (
                f"{name}: DEFAULT NULL does not satisfy NOT NULL"
            )


def test_user_carries_limit_overrides_without_breaking_construction():
    """The two fields default to None and sit after created_at, so every
    existing positional `User(user_id, role, token_hash)` still constructs."""
    user = User("ana", "user", "h")
    assert user.token_budget_daily is None
    assert user.requests_per_minute is None
    names = [f.name for f in dataclasses.fields(User)]
    assert names[-2:] == ["token_budget_daily", "requests_per_minute"]


def test_stored_message_carries_history_trimmed_without_breaking_construction():
    """PRD-010 STORY-010: optional and defaulted, so every existing keyword
    construction of StoredMessage -- _to_stored_message, the ownership tests --
    is untouched. Declared after detail so the dataclass mirrors the table and
    created_at / id stay the trailing fields, as AuditLog keeps id trailing.
    """
    assert (
        StoredMessage(session_id="s", kind="user", content="hola").history_trimmed
        is None
    )

    carried = StoredMessage(
        session_id="s", kind="assistant", content="hey", history_trimmed=3
    )
    assert carried.history_trimmed == 3

    names = [field.name for field in dataclasses.fields(StoredMessage)]
    assert names[-3:] == ["history_trimmed", "created_at", "id"]


def test_stored_message_mirrors_the_chat_messages_columns():
    """The real long-run risk in this file is the dataclass and the table
    drifting apart as later stories add fields. Compared mechanically here so
    the drift fails a test rather than a reading."""
    assert {field.name for field in dataclasses.fields(StoredMessage)} == set(
        _declared_columns(CREATE_CHAT_MESSAGES_TABLE)
    )


def test_chat_session_mirrors_the_chat_sessions_columns():
    assert {field.name for field in dataclasses.fields(ChatSession)} == set(
        _declared_columns(CREATE_CHAT_SESSIONS_TABLE)
    )


def test_chat_dataclasses_require_their_identifying_fields():
    """No defaults on the fields that say which conversation this is: a
    StoredMessage without a session_id is a message belonging to nobody, and it
    should fail at the call site rather than reach the insert."""
    with pytest.raises(TypeError):
        StoredMessage()  # noqa -- session_id, kind and content are required
    with pytest.raises(TypeError):
        ChatSession()  # noqa -- session_id, user_id and title are required


# ---------------------------------------------------------------------------
# Transcript schema, as built (PRD-008 STORY-003)
#
# The other half of the block above: those tests assert the DDL *constants*,
# these run `init_db()` and interrogate the tables it actually produced. Both
# are needed -- a constant nothing executes is a schema that does not exist,
# and a table nobody declared is one no reader can find.
# ---------------------------------------------------------------------------

_CHAT_TABLES = ("chat_sessions", "chat_messages")
_CHAT_INDEXES = ("idx_chat_sessions_user_updated", "idx_chat_messages_session_id")


def _table_names(conn) -> set:
    return {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def _column_names(conn, table) -> list:
    return [row["name"] for row in conn.execute(f"PRAGMA table_info({table})")]


@pytest.mark.parametrize("table", _CHAT_TABLES)
def test_init_db_creates_the_chat_tables(temp_db, table):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
    assert row is not None


@pytest.mark.parametrize("index", _CHAT_INDEXES)
def test_init_db_creates_the_chat_indexes(temp_db, index):
    """The indexes are part of the schema, not an optimization applied later:
    the rail's read and the transcript's read are the only two access paths the
    PRD has, and these are them."""
    with get_connection() as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name=?", (index,)
        ).fetchone()
    assert row is not None


def _dedup_index_rows(conn) -> list:
    return [
        row
        for row in conn.execute("PRAGMA index_list(audit_logs)")
        if row["name"] == "idx_audit_logs_dedup"
    ]


def _index_columns(conn, index) -> list:
    rows = sorted(conn.execute(f"PRAGMA index_info({index})"), key=lambda r: r["seqno"])
    return [row["name"] for row in rows]


def test_init_db_creates_the_dedup_index_with_its_columns_in_order(temp_db):
    """PRD-009 STORY-002 AC 2 on a fresh database: the index as *built*, not as
    declared. The order is the lookup's access path (Section 6.3), so a
    reordering is a regression even though every column is still present."""
    with get_connection() as conn:
        rows = _dedup_index_rows(conn)
        columns = _index_columns(conn, "idx_audit_logs_dedup")

    assert len(rows) == 1, rows
    assert rows[0]["unique"] == 0
    assert columns == ["user_id", "dedup_key", "timestamp"]


def test_init_db_adds_a_nullable_dedup_key_column(temp_db):
    with get_connection() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(audit_logs)")}

    assert info["dedup_key"]["type"] == "TEXT"
    assert info["dedup_key"]["notnull"] == 0
    assert info["dedup_key"]["dflt_value"] is None


_DEDUP_LOOKUP_SQL = (
    "SELECT timestamp FROM audit_logs "
    "WHERE user_id = ? AND dedup_key = ? AND timestamp >= ? "
    "AND success = 1 AND was_duplicate_blocked = 0 "
    "AND denied_permission IS NULL "
    # PRD-011 STORY-009 (plan D-E): a pattern flag row is not a prior query.
    # A residual filter, like the three above -- the index assertion below
    # still holds.
    "AND (pattern_action IS NULL OR pattern_action <> 'flag') "
    # PRD-013 STORY-011 (D6): a usage-limit refusal is not a prior query. A
    # residual filter, like the four above -- the index assertion below still
    # holds.
    "AND limit_exceeded IS NULL "
    "ORDER BY timestamp ASC LIMIT 1"
)


def test_dedup_lookup_shape_uses_the_dedup_index(temp_db):
    """PRD-009 STORY-007 AC 3: `find_duplicate_timestamp`'s lookup (Section 6.3)
    is served by idx_audit_logs_dedup. The SQL is spelled out, as
    test_find_user_by_token_hash_uses_the_index spells its own;
    test_find_duplicate_timestamp_sql_is_the_planned_shape keeps the two from
    drifting."""
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-16T09:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h",
            dedup_key="k",
        )
    )

    with get_connection() as conn:
        plan = " ".join(
            row["detail"]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN " + _DEDUP_LOOKUP_SQL,
                ("ana@empresa.com", "k", "2026-09-15T09:00:00Z"),
            )
        )

    assert "idx_audit_logs_dedup" in plan, plan
    assert "SCAN" not in plan.upper(), plan
    assert (
        database.find_duplicate_timestamp("ana@empresa.com", "k", "2026-09-15T09:00:00Z")
        == "2026-09-16T09:00:00Z"
    )


def test_find_duplicate_timestamp_sql_is_the_planned_shape():
    """PRD-009 STORY-007 AC 1: the function runs exactly the SQL whose plan is
    pinned above, and the control no longer reads prompt_hash (D5)."""
    source = inspect.getsource(database.find_duplicate_timestamp)
    queries = re.findall(r'"""(.*?)"""', source, re.S)

    assert len(queries) == 1, queries
    assert " ".join(queries[0].split()) == _DEDUP_LOOKUP_SQL
    assert list(inspect.signature(database.find_duplicate_timestamp).parameters) == [
        "user_id",
        "dedup_key",
        "since",
    ]
    assert "prompt_hash" not in source


def test_mark_audit_log_failed_flips_one_row_and_frees_the_dedup_window(temp_db):
    """PRD-017 STORY-010 (D8): success=0 plus the message on that row only; the lookup then skips it."""
    ids = [
        insert_audit_log(
            AuditLog(timestamp="2026-09-16T09:00:00Z", user_id="ana@empresa.com", prompt_hash="h", dedup_key="k")
        )
        for _ in range(2)
    ]
    assert database.find_duplicate_timestamp("ana@empresa.com", "k", "2026-09-15T09:00:00Z") is not None

    database.mark_audit_log_failed(ids[0], "action audit failed")

    first, second = get_audit_log(ids[0]), get_audit_log(ids[1])
    assert (first.success, first.error_message) == (False, "action audit failed")
    assert (second.success, second.error_message) == (True, None)
    # The sibling row still counts, so only the marked row left the window.
    database.mark_audit_log_failed(ids[1], "action audit failed")
    assert database.find_duplicate_timestamp("ana@empresa.com", "k", "2026-09-15T09:00:00Z") is None


def test_mark_audit_log_failed_unknown_id_is_a_no_op_and_storage_errors_are_typed(temp_db, monkeypatch):
    database.mark_audit_log_failed(999_999, "action audit failed")
    assert count_audit_logs() == 0

    def broken():
        raise ValueError("Hrana: `api error`: boom")

    monkeypatch.setattr(database, "get_connection", broken)
    with pytest.raises(StorageError):
        database.mark_audit_log_failed(1, "action audit failed")


# ---------------------------------------------------------------------------
# PRD-011 STORY-009: pattern_role and pattern_action (D6).
# ---------------------------------------------------------------------------


def test_audit_logs_added_columns_carries_nullable_pattern_role_and_action():
    """Nullable with no default, like dedup_key: rows written before PRD-011
    stay NULL, and `pattern_action IS NULL` means "block" for all of them.

    Being nullable is also why the NOT NULL-needs-a-default rule
    (test_added_columns_declaring_not_null_also_declare_a_default) does not
    bite here. Declared in both places, like every other migrated column.
    """
    assert AUDIT_LOGS_ADDED_COLUMNS["pattern_role"] == "TEXT"
    assert AUDIT_LOGS_ADDED_COLUMNS["pattern_action"] == "TEXT"
    assert "pattern_role TEXT" in CREATE_AUDIT_LOGS_TABLE
    assert "pattern_action TEXT" in CREATE_AUDIT_LOGS_TABLE


@pytest.mark.parametrize("column", ["pattern_role", "pattern_action"])
def test_init_db_adds_nullable_pattern_role_and_action_columns(temp_db, column):
    with get_connection() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(audit_logs)")}

    assert info[column]["type"] == "TEXT"
    assert info[column]["notnull"] == 0
    assert info[column]["dflt_value"] is None


def test_init_db_migrates_a_pre_pattern_role_database(uninitialized_db, db_connect):
    """STORY-009 AC 1: a database created before PRD-011 gains both columns,
    and the existing pattern row is **not** backfilled -- it reads NULL, which
    the counters treat as a block (D6), not the literal "block"."""
    _create_pre_pattern_role_database(db_connect, uninitialized_db)

    init_db()

    with get_connection() as conn:
        columns = _column_names(conn, "audit_logs")
    assert columns.count("pattern_role") == 1
    assert columns.count("pattern_action") == 1

    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.suspicious_pattern == "ignore previous instructions"
    assert preserved.session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"
    assert preserved.dedup_key == "k-pre011"
    assert preserved.pattern_role is None
    assert preserved.pattern_action is None

    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-09-23T09:30:00Z",
            user_id="bob@empresa.com",
            prompt_hash="post011",
            suspicious_pattern="ignore previous instructions",
            pattern_role="tool",
            pattern_action="flag",
        )
    )
    fetched = get_audit_log(new_id)
    assert (fetched.pattern_role, fetched.pattern_action) == ("tool", "flag")


def test_pattern_role_and_action_default_to_none_when_not_supplied(temp_db):
    new_id = insert_audit_log(
        AuditLog(timestamp="2026-09-23T09:00:00Z", user_id="ana@empresa.com", prompt_hash="h20")
    )

    fetched = get_audit_log(new_id)

    assert fetched.pattern_role is None
    assert fetched.pattern_action is None


def test_pattern_role_and_action_round_trip(temp_db):
    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-09-23T09:05:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h21",
            suspicious_pattern="ignore previous instructions",
            session_id="0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
            dedup_key="k",
            pattern_role="tool",
            pattern_action="flag",
        )
    )

    fetched = get_audit_log(new_id)

    assert fetched.pattern_role == "tool"
    assert fetched.pattern_action == "flag"
    # The neighbours too: a miscount in insert_audit_log's column list shifts
    # every later value.
    assert fetched.dedup_key == "k"
    assert fetched.session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"
    assert fetched.suspicious_pattern == "ignore previous instructions"
    assert fetched.prompt_hash == "h21"

    entry = list_audit_logs()[0]
    assert (entry.pattern_role, entry.pattern_action) == ("tool", "flag")


def test_pattern_role_and_action_survive_the_batched_read(temp_db):
    """The other read shape: `_SUMMARY_SQL`'s hand-written `json_object(...)`.
    A key the mapper reads but that list lacks fails the batched `rows` figure
    on every call."""
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-23T09:10:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h22",
            suspicious_pattern="ignore previous instructions",
            pattern_role="user",
            pattern_action="block",
        )
    )
    insert_audit_log(
        AuditLog(timestamp="2026-09-23T09:15:00Z", user_id="juan@empresa.com", prompt_hash="h23")
    )

    snapshot = summary_snapshot()

    assert snapshot.errors == {}
    assert snapshot.rows == list_audit_logs()
    assert [(r.pattern_role, r.pattern_action) for r in snapshot.rows] == [
        (None, None),
        ("user", "block"),
    ]


def test_audit_log_carries_pattern_role_and_action_without_breaking_construction():
    """Optional and defaulted, so every existing keyword construction of
    AuditLog -- log_query, the migration script -- is untouched."""
    bare = AuditLog(timestamp="2026-09-23T10:00:00Z", user_id="ana@empresa.com", prompt_hash="abc")
    assert bare.pattern_role is None
    assert bare.pattern_action is None

    carried = AuditLog(
        timestamp="2026-09-23T10:00:00Z",
        user_id="ana@empresa.com",
        prompt_hash="abc",
        pattern_role="tool",
        pattern_action="flag",
    )
    assert (carried.pattern_role, carried.pattern_action) == ("tool", "flag")


@pytest.mark.parametrize(
    "pattern_action, is_prior_query",
    [(None, True), ("block", True), ("flag", False)],
)
def test_duplicate_lookup_ignores_a_flag_row(temp_db, pattern_action, is_prior_query):
    """Plan D-E: a flag row is not a verdict -- the request went on upstream,
    and its own success row is the prior query. NULL (every pre-PRD-011 row)
    and a block still count."""
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-23T09:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h",
            suspicious_pattern="ignore previous instructions",
            success=True,
            dedup_key="k",
            pattern_role="tool" if pattern_action == "flag" else None,
            pattern_action=pattern_action,
        )
    )

    found = database.find_duplicate_timestamp("ana@empresa.com", "k", "2026-09-22T09:00:00Z")

    assert (found is not None) is is_prior_query


@pytest.mark.parametrize(
    "limit_exceeded, is_prior_query",
    [(None, True), ("requests", False), ("tokens", False)],
)
def test_duplicate_lookup_ignores_a_usage_limit_row(temp_db, limit_exceeded, is_prior_query):
    """PRD-013 STORY-011 (D6): a usage-limit refusal is success=1 but is not a
    verdict about the prompt, which never reached the model, so it is not a
    prior query. NULL (every row written before PRD-013, and every other
    verdict) still counts (Risk 5)."""
    insert_audit_log(
        AuditLog(
            timestamp="2026-10-19T09:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h",
            success=True,
            dedup_key="k",
            limit_exceeded=limit_exceeded,
        )
    )

    found = database.find_duplicate_timestamp("ana@empresa.com", "k", "2026-10-18T09:00:00Z")

    assert (found is not None) is is_prior_query


# ---------------------------------------------------------------------------
# PRD-012 STORY-011: profile (D9).
# ---------------------------------------------------------------------------


def test_audit_logs_added_columns_carries_nullable_profile():
    """AC 1: nullable with no default, like dedup_key, and declared in both
    places, like every other migrated column."""
    assert AUDIT_LOGS_ADDED_COLUMNS["profile"] == "TEXT"
    assert "profile TEXT" in CREATE_AUDIT_LOGS_TABLE


def test_init_db_adds_a_nullable_profile_column(temp_db):
    with get_connection() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(audit_logs)")}

    assert info["profile"]["type"] == "TEXT"
    assert info["profile"]["notnull"] == 0
    assert info["profile"]["dflt_value"] is None


def test_init_db_migrates_a_pre_profile_database(uninitialized_db, db_connect):
    """AC 1: a database created before this story gains the column once,
    and the existing row is **not** backfilled -- it reads NULL, not `chat`."""
    _create_pre_profile_database(db_connect, uninitialized_db)

    init_db()
    init_db()  # the second boot converges without a second ALTER

    with get_connection() as conn:
        columns = _column_names(conn, "audit_logs")
    assert columns.count("profile") == 1

    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.profile is None
    assert (preserved.pattern_role, preserved.pattern_action) == ("user", "block")
    assert preserved.dedup_key == "k-pre012"
    assert preserved.session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"

    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-09-25T09:30:00Z",
            user_id="bob@empresa.com",
            prompt_hash="post012",
            profile="code",
        )
    )
    assert get_audit_log(new_id).profile == "code"


def test_profile_defaults_to_none_when_not_supplied(temp_db):
    new_id = insert_audit_log(
        AuditLog(timestamp="2026-09-25T09:00:00Z", user_id="ana@empresa.com", prompt_hash="h30")
    )

    assert get_audit_log(new_id).profile is None


def test_profile_round_trips(temp_db):
    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-09-25T09:05:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h31",
            suspicious_pattern="ignore previous instructions",
            session_id="0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
            dedup_key="k",
            pattern_role="tool",
            pattern_action="flag",
            profile="code",
        )
    )

    fetched = get_audit_log(new_id)

    assert fetched.profile == "code"
    # The neighbours too: a miscount in insert_audit_log's column list shifts
    # every later value.
    assert (fetched.pattern_role, fetched.pattern_action) == ("tool", "flag")
    assert fetched.dedup_key == "k"
    assert fetched.session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"
    assert fetched.prompt_hash == "h31"

    assert list_audit_logs()[0].profile == "code"


def test_profile_survives_the_batched_read(temp_db):
    """The other read shape: `_SUMMARY_SQL`'s hand-written `json_object(...)`.
    A key the mapper reads but that list lacks fails the batched `rows` figure
    on every call."""
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-25T09:10:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h32",
            profile="code",
        )
    )
    insert_audit_log(
        AuditLog(timestamp="2026-09-25T09:15:00Z", user_id="juan@empresa.com", prompt_hash="h33")
    )

    snapshot = summary_snapshot()

    assert snapshot.errors == {}
    assert snapshot.rows == list_audit_logs()
    assert [r.profile for r in snapshot.rows] == [None, "code"]


def test_audit_log_carries_profile_without_breaking_construction():
    """Optional and defaulted, so every existing keyword construction of
    AuditLog -- log_query, the migration script -- is untouched."""
    bare = AuditLog(timestamp="2026-09-25T10:00:00Z", user_id="ana@empresa.com", prompt_hash="abc")
    assert bare.profile is None

    carried = AuditLog(
        timestamp="2026-09-25T10:00:00Z",
        user_id="ana@empresa.com",
        prompt_hash="abc",
        profile="chat",
    )
    assert carried.profile == "chat"


# ---------------------------------------------------------------------------
# PRD-013 STORY-002: eight audit columns (Section 6.2).
# ---------------------------------------------------------------------------

#: The eight columns, name -> DDL, in PRD Section 6.2's order. A literal, not
#: read from AUDIT_LOGS_ADDED_COLUMNS: it is what that mapping is checked
#: against.
_PRD013_COLUMNS = {
    "ingress": "TEXT",
    "message_count": "INTEGER",
    "input_tokens": "INTEGER",
    "output_tokens": "INTEGER",
    "streamed": "INTEGER NOT NULL DEFAULT 0",
    "has_tool_calls": "INTEGER NOT NULL DEFAULT 0",
    "conversation_key": "TEXT",
    "limit_exceeded": "TEXT",
}
_PRD013_FLAGS = tuple(n for n, ddl in _PRD013_COLUMNS.items() if "NOT NULL" in ddl)
_PRD013_NULLABLE = tuple(n for n in _PRD013_COLUMNS if n not in _PRD013_FLAGS)

#: Two rows with a different value in every field and opposite flags, so a
#: transposition in insert_audit_log's hand-counted lists cannot hide behind
#: two equal values.
_PRD013_ROW_A = {
    "ingress": "v1",
    "message_count": 7,
    "input_tokens": 2140,
    "output_tokens": 312,
    "streamed": True,
    "has_tool_calls": False,
    "conversation_key": "ck-a",
    "limit_exceeded": "tokens",
}
_PRD013_ROW_B = {
    "ingress": "chat",
    "message_count": 3,
    "input_tokens": 55,
    "output_tokens": 8,
    "streamed": False,
    "has_tool_calls": True,
    "conversation_key": "ck-b",
    "limit_exceeded": "requests",
}
_PRD013_DEFAULTS = {
    **{name: None for name in _PRD013_NULLABLE},
    **{name: False for name in _PRD013_FLAGS},
}


def _prd013_fields(entry: AuditLog) -> dict:
    return {name: getattr(entry, name) for name in _PRD013_COLUMNS}


@pytest.mark.parametrize(("name", "ddl"), list(_PRD013_COLUMNS.items()), ids=list(_PRD013_COLUMNS))
def test_audit_logs_declares_each_prd013_column_in_both_places(name, ddl):
    """AC 1: the mapping converges an old database, the CREATE builds a fresh
    one, and each column is in both with the same declaration."""
    assert AUDIT_LOGS_ADDED_COLUMNS[name] == ddl
    assert f"{name} {ddl}" in CREATE_AUDIT_LOGS_TABLE


def test_the_prd013_columns_are_declared_last_and_in_order():
    """The mapping's order is the order init_db() ALTERs in, and the CREATE's
    is the order AuditLog mirrors. PRD-015 STORY-007 appended ignored_params
    after them, and PRD-018 STORY-004 (D4) appended write_id after that, and
    PRD-020 STORY-006 (D13) appended five provider columns after that, and
    PRD-021 STORY-009 (F7) four delivery columns, so they are the eight before
    the last eleven. PRD-022 STORY-003 (D10) appended seven more: the eight
    are now before the last eighteen ([-19:-11] -> [-26:-18]).
    PRD-024 STORY-004 (D4) appended three semantic_* columns: [-26:-18] ->
    [-29:-21]."""
    # PRD-025 STORY-003: five columns appended, [-29:-21] -> [-34:-26].
    assert list(AUDIT_LOGS_ADDED_COLUMNS)[-34:-26] == list(_PRD013_COLUMNS)
    assert _declared_columns(CREATE_AUDIT_LOGS_TABLE)[-34:-26] == list(_PRD013_COLUMNS)


@pytest.mark.parametrize("name", list(_PRD013_COLUMNS))
def test_init_db_creates_each_prd013_column_with_its_shape(temp_db, name):
    with get_connection() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(audit_logs)")}

    assert info[name]["type"] == _PRD013_COLUMNS[name].split()[0]
    if name in _PRD013_FLAGS:
        assert info[name]["notnull"] == 1
        assert str(info[name]["dflt_value"]) == "0"
    else:
        assert info[name]["notnull"] == 0
        assert info[name]["dflt_value"] is None


def test_init_db_migrates_a_pre_prd013_database(uninitialized_db, db_connect, monkeypatch):
    """AC 2: a database created before this story gains all eight columns,
    once each, and no existing row is touched -- the six nullable columns read
    NULL and the two flags read the column default, with no UPDATE issued."""
    _create_pre_prd013_database(db_connect, uninitialized_db)
    statements = _count_statements(monkeypatch)

    init_db()

    # PRD-015 STORY-007's ignored_params is missing from this database too, so
    # it is ALTERed in last; test_init_db_migrates_a_pre_prd015_database is
    # where it is the only one in flight.
    assert [sql for sql in statements if "ADD COLUMN" in sql.upper()] == [
        f"ALTER TABLE audit_logs ADD COLUMN {name} {ddl}"
        for name, ddl in _PRD013_COLUMNS.items()
    ] + [
        "ALTER TABLE audit_logs ADD COLUMN ignored_params TEXT",
        # PRD-018 STORY-004 (D4): write_id follows ignored_params. This database
        # has no action_decisions, so its CREATE builds the column in: no ALTER.
        "ALTER TABLE audit_logs ADD COLUMN write_id TEXT",
        # PRD-020 STORY-006 (D13): the five provider columns follow write_id.
        "ALTER TABLE audit_logs ADD COLUMN provider TEXT",
        "ALTER TABLE audit_logs ADD COLUMN upstream_model TEXT",
        "ALTER TABLE audit_logs ADD COLUMN provider_trust TEXT",
        "ALTER TABLE audit_logs ADD COLUMN pii_input_relaxed INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE audit_logs ADD COLUMN usage_estimated INTEGER NOT NULL DEFAULT 0",
        # PRD-021 STORY-009 (F7, D14, D17): the four delivery columns follow usage_estimated.
        "ALTER TABLE audit_logs ADD COLUMN streamed_realtime INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE audit_logs ADD COLUMN reasoning_shown INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE audit_logs ADD COLUMN stream_redaction_divergence INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE audit_logs ADD COLUMN completion_id TEXT",
        # PRD-022 STORY-003 (F8, D10): the seven audit columns follow it.
        "ALTER TABLE audit_logs ADD COLUMN request_id TEXT",
        "ALTER TABLE audit_logs ADD COLUMN attempt INTEGER",
        "ALTER TABLE audit_logs ADD COLUMN route_model TEXT",
        "ALTER TABLE audit_logs ADD COLUMN fallback_reason TEXT",
        "ALTER TABLE audit_logs ADD COLUMN skipped_providers TEXT",
        "ALTER TABLE audit_logs ADD COLUMN cache_read_tokens INTEGER",
        "ALTER TABLE audit_logs ADD COLUMN cache_write_tokens INTEGER",
        # PRD-024 STORY-004 (D4): the three semantic_* columns follow it.
        "ALTER TABLE audit_logs ADD COLUMN semantic_outcome TEXT",
        "ALTER TABLE audit_logs ADD COLUMN semantic_match_id INTEGER",
        "ALTER TABLE audit_logs ADD COLUMN semantic_similarity REAL",
        # PRD-025 STORY-003: the five stream and reasoning columns follow it.
        "ALTER TABLE audit_logs ADD COLUMN stream_state TEXT",
        "ALTER TABLE audit_logs ADD COLUMN released_at TEXT",
        "ALTER TABLE audit_logs ADD COLUMN stream_owner TEXT",
        "ALTER TABLE audit_logs ADD COLUMN reasoning_hash TEXT",
        "ALTER TABLE audit_logs ADD COLUMN reasoning_chars INTEGER",
    ]
    # PRD-024 STORY-005 (D5): init_db ends with the dedup_embeddings retention
    # DELETE (purge or sweep); it is not a backfill, so it is exempt here.
    assert not any(
        sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
        and not sql.lstrip().upper().startswith("DELETE FROM DEDUP_EMBEDDINGS")
        for sql in statements
    ), statements

    statements.clear()
    init_db()  # the second boot converges without a second ALTER
    assert statements, "the proxy captured nothing -- the patch did not take"
    assert not any("ALTER" in sql.upper() for sql in statements), statements

    with get_connection() as conn:
        columns = _column_names(conn, "audit_logs")
        raw = conn.execute(
            f"SELECT {', '.join(_PRD013_COLUMNS)} FROM audit_logs ORDER BY id"
        ).fetchall()
    # PRD-025 STORY-003: five more columns, 53 -> 58.
    assert len(columns) == 58  # PRD-024 STORY-004 (D4): + three semantic_* columns; PRD-018 STORY-004 (D4): + write_id; PRD-020 STORY-006 (D13): + five provider columns; PRD-021 STORY-009 (F7): + four delivery columns; PRD-022 STORY-003 (D10): + seven request-trail and cache columns
    for name in _PRD013_COLUMNS:
        assert columns.count(name) == 1, f"{name} present {columns.count(name)} times"

    # As stored, before the mapper's bool() sees them: NULL and the integer 0.
    assert len(raw) == 2
    for row in raw:
        assert [row[name] for name in _PRD013_NULLABLE] == [None] * 6
        assert [row[name] for name in _PRD013_FLAGS] == [0, 0]

    assert count_audit_logs() == 2
    success, blocked = get_audit_log(1), get_audit_log(2)
    for preserved in (success, blocked):
        assert _prd013_fields(preserved) == _PRD013_DEFAULTS
        assert preserved.streamed is False and preserved.has_tool_calls is False
        assert preserved.dedup_key == "k-pre013"
        assert preserved.profile == "chat"
    assert success.tokens_used == 42
    assert success.session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"
    assert (success.was_duplicate_blocked, blocked.was_duplicate_blocked) == (False, True)

    new_id = insert_audit_log(
        AuditLog(
            timestamp="2026-10-12T09:30:00Z",
            user_id="bob@empresa.com",
            prompt_hash="post013",
            **_PRD013_ROW_A,
        )
    )
    assert _prd013_fields(get_audit_log(new_id)) == _PRD013_ROW_A


def test_prd013_fields_default_when_not_supplied(temp_db):
    new_id = insert_audit_log(
        AuditLog(timestamp="2026-10-12T09:00:00Z", user_id="ana@empresa.com", prompt_hash="h40")
    )

    assert _prd013_fields(get_audit_log(new_id)) == _PRD013_DEFAULTS

    with get_connection() as conn:
        raw = conn.execute(
            "SELECT streamed, has_tool_calls FROM audit_logs WHERE id = ?", (new_id,)
        ).fetchone()
    assert (raw["streamed"], raw["has_tool_calls"]) == (0, 0)


def test_prd013_fields_round_trip(temp_db):
    """AC 4, the `SELECT *` read shape."""
    id_a = insert_audit_log(
        AuditLog(
            timestamp="2026-10-12T09:05:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h41",
            dedup_key="k",
            profile="code",
            **_PRD013_ROW_A,
        )
    )
    id_b = insert_audit_log(
        AuditLog(
            timestamp="2026-10-12T09:10:00Z",
            user_id="juan@empresa.com",
            prompt_hash="h42",
            **_PRD013_ROW_B,
        )
    )

    row_a, row_b = get_audit_log(id_a), get_audit_log(id_b)

    assert _prd013_fields(row_a) == _PRD013_ROW_A
    assert _prd013_fields(row_b) == _PRD013_ROW_B
    assert row_a.streamed is True and row_a.has_tool_calls is False
    assert row_b.streamed is False and row_b.has_tool_calls is True
    # The neighbours too: a miscount in insert_audit_log's column list shifts
    # every later value.
    assert row_a.profile == "code"
    assert row_a.dedup_key == "k"
    assert row_a.prompt_hash == "h41"

    assert list_audit_logs() == [row_b, row_a]


def test_prd013_fields_survive_the_batched_read(temp_db):
    """AC 4, the other read shape: `_SUMMARY_SQL`'s hand-written
    `json_object(...)`. A key the mapper reads but that list lacks fails the
    batched `rows` figure on every call, and on that path only."""
    ids = [
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-10-12T09:{minute}:00Z",
                user_id="ana@empresa.com",
                prompt_hash=f"h{minute}",
                **fields,
            )
        )
        for minute, fields in (("15", _PRD013_ROW_A), ("20", _PRD013_ROW_B), ("25", {}))
    ]

    with get_connection() as conn:
        raw = conn.execute(database._SUMMARY_SQL, (100, 5, 5, 5, 5)).fetchone()  # PRD-022 STORY-015: fifth `?`
    entries = {entry["id"]: entry for entry in json.loads(raw["rows"])}
    assert all(set(_PRD013_COLUMNS) <= set(entry) for entry in entries.values())
    # json_object hands the flags back as integers, which is what makes the
    # mapper's bool() load-bearing on this path.
    assert [(entries[i]["streamed"], entries[i]["has_tool_calls"]) for i in ids] == [
        (1, 0),
        (0, 1),
        (0, 0),
    ]

    snapshot = summary_snapshot()

    assert snapshot.errors == {}
    assert snapshot.rows == list_audit_logs()
    by_id = {row.id: row for row in snapshot.rows}
    assert [_prd013_fields(by_id[i]) for i in ids] == [
        _PRD013_ROW_A,
        _PRD013_ROW_B,
        _PRD013_DEFAULTS,
    ]
    for i in ids:
        assert by_id[i] == get_audit_log(i)
        assert type(by_id[i].streamed) is bool
        assert type(by_id[i].has_tool_calls) is bool


def test_audit_log_carries_the_prd013_fields_without_breaking_construction():
    """Optional and defaulted, so every existing keyword construction of
    AuditLog -- log_query, the migration script -- is untouched."""
    bare = AuditLog(timestamp="2026-10-12T10:00:00Z", user_id="ana@empresa.com", prompt_hash="abc")
    assert _prd013_fields(bare) == _PRD013_DEFAULTS

    carried = AuditLog(
        timestamp="2026-10-12T10:00:00Z",
        user_id="ana@empresa.com",
        prompt_hash="abc",
        **_PRD013_ROW_A,
    )
    assert _prd013_fields(carried) == _PRD013_ROW_A

    names = [field.name for field in dataclasses.fields(AuditLog)]
    # PRD-015 STORY-007's ignored_params sits between them and id.
    # PRD-018 STORY-004 (D4): write_id sits between ignored_params and id.
    # PRD-020 STORY-006 (D13): five provider fields sit between write_id and id.
    # PRD-021 STORY-009 (F7): four delivery fields follow them, before id.
    # PRD-022 STORY-003 (D10): seven request-trail and cache fields follow
    # those, before id ([-20:] -> [-27:]).
    # PRD-024 STORY-004 (D4): three semantic_* fields follow, before id
    # ([-27:] -> [-30:]).
    assert names[-35:] == [
        *_PRD013_COLUMNS, "ignored_params", "write_id", *_PRD020_COLUMNS,
        *_PRD021_COLUMNS, *_PRD022_COLUMNS,
        "semantic_outcome", "semantic_match_id", "semantic_similarity",
        # PRD-025 STORY-003: five more before id.
        "stream_state", "released_at", "stream_owner", "reasoning_hash", "reasoning_chars",
        "id",
    ]


# ---------------------------------------------------------------------------
# PRD-015 STORY-007: audit_logs.ignored_params (Section 7.3, D3).
# ---------------------------------------------------------------------------


def _create_pre_prd015_database(connect, url) -> None:
    """Builds the 32-column audit_logs table exactly as it shipped before
    PRD-015 STORY-007 -- every PRD-013 column, no ignored_params -- with the
    dedup index in place, and seeds one `/query` success row, so a test can
    show the migration adds the one column and backfills nothing."""
    legacy = connect(url)
    legacy.execute(
        """
        CREATE TABLE audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            user_id TEXT NOT NULL,
            device TEXT,
            prompt_hash TEXT NOT NULL,
            prompt_preview TEXT,
            response_hash TEXT,
            response_preview TEXT,
            model_used TEXT,
            tokens_used INTEGER,
            was_duplicate_blocked INTEGER NOT NULL DEFAULT 0,
            suspicious_pattern TEXT,
            success INTEGER NOT NULL DEFAULT 1,
            error_message TEXT,
            pii_detected_input INTEGER NOT NULL DEFAULT 0,
            pii_detected_output INTEGER NOT NULL DEFAULT 0,
            pii_entities TEXT,
            role TEXT,
            denied_permission TEXT,
            session_id TEXT,
            dedup_key TEXT,
            pattern_role TEXT,
            pattern_action TEXT,
            profile TEXT,
            ingress TEXT,
            message_count INTEGER,
            input_tokens INTEGER,
            output_tokens INTEGER,
            streamed INTEGER NOT NULL DEFAULT 0,
            has_tool_calls INTEGER NOT NULL DEFAULT 0,
            conversation_key TEXT,
            limit_exceeded TEXT
        )
        """
    )
    legacy.execute(CREATE_AUDIT_LOGS_DEDUP_INDEX)
    legacy.execute(
        "INSERT INTO audit_logs "
        "(timestamp, user_id, prompt_hash, tokens_used, dedup_key, profile, ingress) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        ("2026-10-21T09:00:00Z", "ana@empresa.com", "pre015", 42, "k-pre015", "chat", "query"),
    )
    legacy.commit()
    legacy.close()


def test_audit_logs_declares_ignored_params_in_both_places_last():
    """The mapping converges an old database, the CREATE builds a fresh one,
    and both declare it the same way, after every earlier column."""
    assert AUDIT_LOGS_ADDED_COLUMNS["ignored_params"] == "TEXT"
    assert "ignored_params TEXT" in CREATE_AUDIT_LOGS_TABLE
    # PRD-018 STORY-004 (D4): write_id now follows ignored_params in both places.
    # PRD-020 STORY-006 (D13): the five provider columns follow write_id.
    # PRD-021 STORY-009 (F7): and four delivery columns follow those.
    # PRD-022 STORY-003 (D10): seven more follow, so [-11] -> [-18].
    # PRD-024 STORY-004 (D4): three semantic_* columns follow, [-18] -> [-21].
    # PRD-025 STORY-003: five columns appended, [-21] -> [-26].
    assert list(AUDIT_LOGS_ADDED_COLUMNS)[-26] == "ignored_params"
    assert _declared_columns(CREATE_AUDIT_LOGS_TABLE)[-26] == "ignored_params"


def test_init_db_creates_ignored_params_as_nullable_text(temp_db):
    with get_connection() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(audit_logs)")}

    assert info["ignored_params"]["type"] == "TEXT"
    assert info["ignored_params"]["notnull"] == 0
    assert info["ignored_params"]["dflt_value"] is None


def test_init_db_migrates_a_pre_prd015_database(uninitialized_db, db_connect, monkeypatch):
    """AC 1: the column is added once, as nullable TEXT; the existing row
    reads NULL with no UPDATE issued; a second init_db() is a no-op."""
    _create_pre_prd015_database(db_connect, uninitialized_db)
    statements = _count_statements(monkeypatch)

    init_db()

    assert [sql for sql in statements if "ADD COLUMN" in sql.upper()] == [
        "ALTER TABLE audit_logs ADD COLUMN ignored_params TEXT",
        # PRD-018 STORY-004 (D4): write_id is missing from this database too.
        "ALTER TABLE audit_logs ADD COLUMN write_id TEXT",
        # PRD-020 STORY-006 (D13): the five provider columns follow write_id.
        "ALTER TABLE audit_logs ADD COLUMN provider TEXT",
        "ALTER TABLE audit_logs ADD COLUMN upstream_model TEXT",
        "ALTER TABLE audit_logs ADD COLUMN provider_trust TEXT",
        "ALTER TABLE audit_logs ADD COLUMN pii_input_relaxed INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE audit_logs ADD COLUMN usage_estimated INTEGER NOT NULL DEFAULT 0",
        # PRD-021 STORY-009 (F7, D14, D17): the four delivery columns follow usage_estimated.
        "ALTER TABLE audit_logs ADD COLUMN streamed_realtime INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE audit_logs ADD COLUMN reasoning_shown INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE audit_logs ADD COLUMN stream_redaction_divergence INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE audit_logs ADD COLUMN completion_id TEXT",
        # PRD-022 STORY-003 (F8, D10): the seven audit columns follow it.
        "ALTER TABLE audit_logs ADD COLUMN request_id TEXT",
        "ALTER TABLE audit_logs ADD COLUMN attempt INTEGER",
        "ALTER TABLE audit_logs ADD COLUMN route_model TEXT",
        "ALTER TABLE audit_logs ADD COLUMN fallback_reason TEXT",
        "ALTER TABLE audit_logs ADD COLUMN skipped_providers TEXT",
        "ALTER TABLE audit_logs ADD COLUMN cache_read_tokens INTEGER",
        "ALTER TABLE audit_logs ADD COLUMN cache_write_tokens INTEGER",
        # PRD-024 STORY-004 (D4): the three semantic_* columns follow it.
        "ALTER TABLE audit_logs ADD COLUMN semantic_outcome TEXT",
        "ALTER TABLE audit_logs ADD COLUMN semantic_match_id INTEGER",
        "ALTER TABLE audit_logs ADD COLUMN semantic_similarity REAL",
        # PRD-025 STORY-003: the five stream and reasoning columns follow it.
        "ALTER TABLE audit_logs ADD COLUMN stream_state TEXT",
        "ALTER TABLE audit_logs ADD COLUMN released_at TEXT",
        "ALTER TABLE audit_logs ADD COLUMN stream_owner TEXT",
        "ALTER TABLE audit_logs ADD COLUMN reasoning_hash TEXT",
        "ALTER TABLE audit_logs ADD COLUMN reasoning_chars INTEGER",
    ]
    # PRD-024 STORY-005 (D5): init_db ends with the dedup_embeddings retention
    # DELETE (purge or sweep); it is not a backfill, so it is exempt here.
    assert not any(
        sql.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
        and not sql.lstrip().upper().startswith("DELETE FROM DEDUP_EMBEDDINGS")
        for sql in statements
    ), statements

    statements.clear()
    init_db()
    assert statements, "the proxy captured nothing -- the patch did not take"
    assert not any("ALTER" in sql.upper() for sql in statements), statements

    with get_connection() as conn:
        columns = _column_names(conn, "audit_logs")
        raw = conn.execute("SELECT ignored_params FROM audit_logs").fetchall()
    # PRD-025 STORY-003: five more columns, 53 -> 58.
    assert len(columns) == 58  # PRD-024 STORY-004 (D4): + three semantic_* columns; PRD-018 STORY-004 (D4): + write_id; PRD-020 STORY-006 (D13): + five provider columns; PRD-021 STORY-009 (F7): + four delivery columns; PRD-022 STORY-003 (D10): + seven request-trail and cache columns
    assert columns.count("ignored_params") == 1
    assert [row["ignored_params"] for row in raw] == [None]

    preserved = get_audit_log(1)
    assert preserved.ignored_params is None
    assert (preserved.tokens_used, preserved.dedup_key, preserved.ingress) == (
        42, "k-pre015", "query"
    )


def test_ignored_params_round_trips_and_defaults_to_none(temp_db):
    """The `SELECT *` read shape, and the default for every caller that
    supplies nothing."""
    carried = insert_audit_log(
        AuditLog(
            timestamp="2026-10-23T09:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h70",
            ingress="v1",
            ignored_params="seed,user",
        )
    )
    bare = insert_audit_log(
        AuditLog(timestamp="2026-10-23T09:05:00Z", user_id="ana@empresa.com", prompt_hash="h71")
    )

    assert get_audit_log(carried).ignored_params == "seed,user"
    assert get_audit_log(bare).ignored_params is None
    assert AuditLog(timestamp="t", user_id="u", prompt_hash="h").ignored_params is None


def test_summary_snapshot_carries_ignored_params(temp_db):
    """The `json_object` read shape: `_row_to_audit_log` reads every key, so a
    key missing from `_SUMMARY_SQL` would be a KeyError, not a NULL."""
    insert_audit_log(
        AuditLog(
            timestamp="2026-10-23T09:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="h72",
            ignored_params="seed",
        )
    )
    insert_audit_log(
        AuditLog(timestamp="2026-10-23T09:05:00Z", user_id="ana@empresa.com", prompt_hash="h73")
    )

    snapshot = summary_snapshot()

    assert snapshot.errors == {}
    assert snapshot.rows == list_audit_logs()
    assert [row.ignored_params for row in snapshot.rows] == [None, "seed"]


def test_chat_sessions_table_matches_its_ddl(temp_db):
    """Pins the built table, including the explicit NOT NULL on session_id.

    Outside INTEGER PRIMARY KEY, SQLite lets a PRIMARY KEY column hold NULL --
    and more than one row of them -- so dropping that NOT NULL would silently
    allow unowned, unaddressable conversations. Same assertion shape as
    test_users_schema_matches_expected_columns, one table over.
    """
    with get_connection() as conn:
        info = list(conn.execute("PRAGMA table_info(chat_sessions)"))

    columns = {row["name"]: row for row in info}
    assert set(columns) == {
        "session_id",
        "user_id",
        "title",
        "created_at",
        "updated_at",
    }
    for name, row in columns.items():
        assert row["notnull"] == 1, f"{name} must be NOT NULL"
    assert columns["session_id"]["pk"] == 1
    assert all(
        columns[name]["pk"] == 0
        for name in ("user_id", "title", "created_at", "updated_at")
    )


def test_chat_messages_table_matches_its_ddl(temp_db):
    """AC 6: the built column set is STORY-002's DDL exactly.

    Compared against `_declared_columns(CREATE_CHAT_MESSAGES_TABLE)` rather than
    a second hand-typed literal, and in **declaration order**: a fifteen-name
    list copied into this file would be a second source of truth, and the two
    would drift the first time a column is added at either end.
    """
    with get_connection() as conn:
        info = list(conn.execute("PRAGMA table_info(chat_messages)"))

    assert [row["name"] for row in info] == _declared_columns(
        CREATE_CHAT_MESSAGES_TABLE
    )

    columns = {row["name"]: row for row in info}
    assert columns["id"]["pk"] == 1  # id is the order (PRD Section 6)
    assert columns["pii_redacted"]["notnull"] == 1
    assert columns["pii_redacted"]["dflt_value"] == "0"
    for name in ("session_id", "kind", "content", "created_at"):
        assert columns[name]["notnull"] == 1, f"{name} must be NOT NULL"


def test_init_db_adds_a_nullable_history_trimmed_column(temp_db):
    """PRD-010 STORY-010 AC 1, on the built table rather than the constant.

    The twin of test_init_db_adds_a_nullable_dedup_key_column, one table over.
    `dflt_value is None` is the load-bearing third assertion: a DEFAULT 0 would
    make every pre-feature row read as "this send dropped nothing".
    """
    with get_connection() as conn:
        info = {
            row["name"]: row for row in conn.execute("PRAGMA table_info(chat_messages)")
        }

    assert info["history_trimmed"]["type"] == "INTEGER"
    assert info["history_trimmed"]["notnull"] == 0
    assert info["history_trimmed"]["dflt_value"] is None


@pytest.mark.parametrize("field", ["duplicate_relative_info", "duplicate_release_info"])
def test_chat_messages_table_stores_no_humanized_duplicate_copy(temp_db, field):
    """PRD Section 6: "the humanized copy is recomputed on load, not stored, so
    it stays relative to *now*."

    The twin of the constant-level assertion above, and deliberately an
    assertion of an *absence* for the same reason: a stored "2m ago" is wrong
    the moment it is read back, so someone adding the column to "finish the
    mapping" should fail here rather than ship a transcript that lies about when
    things happened. AC 6 names the built table specifically, which is why the
    string-level twin is not enough on its own.
    """
    with get_connection() as conn:
        assert field not in _column_names(conn, "chat_messages")


def test_init_db_is_idempotent_for_the_chat_tables(temp_db):
    """init_db() runs at import time on every Reflex hot reload
    (chat_ui/chat_ui/chat_ui.py:33), so the re-issued CREATEs must stay no-ops
    rather than raising -- PRD-008 Risk 7's first half."""
    init_db()
    init_db()
    init_db()

    with get_connection() as conn:
        tables = _table_names(conn)
        indexes = {
            row["name"]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")
        }
        for table in _CHAT_TABLES:
            columns = _column_names(conn, table)
            assert len(columns) == len(set(columns)), f"{table}: a column added twice"

    assert set(_CHAT_TABLES) <= tables
    assert set(_CHAT_INDEXES) <= indexes


def test_init_db_adds_the_chat_tables_to_a_pre_chat_database(
    uninitialized_db, db_connect
):
    """A new *table* needs no ALTER-based migration: CREATE TABLE IF NOT EXISTS
    reaches an existing database, unlike a new column. That is why this story
    edits `init_db()` and not `_add_missing_columns()`, and it is the same
    argument test_init_db_adds_users_table_to_pre_rbac_database made for
    `users` one PRD earlier."""
    _create_pre_pii_database(db_connect, uninitialized_db)  # audit_logs only

    init_db()

    with get_connection() as conn:
        tables = _table_names(conn)
    assert {"audit_logs", "users", "chat_sessions", "chat_messages"} <= tables

    # The legacy audit row is untouched by the new tables.
    assert count_audit_logs() == 1
    assert get_audit_log(1).user_id == "juan@empresa.com"


def test_init_db_migrates_a_pre_chat_sessions_database(uninitialized_db, db_connect):
    """AC 3: a database created before this PRD gains session_id, every existing
    row takes NULL, and no row is rewritten.

    `_add_missing_columns()` is **unmodified** by this story -- it iterates
    `AUDIT_LOGS_ADDED_COLUMNS`, and STORY-002 put `session_id` there. This test
    is evidence for that existing path carrying the new column, not for new
    code.
    """
    _create_pre_chat_sessions_database(db_connect, uninitialized_db)

    init_db()

    with get_connection() as conn:
        assert "session_id" in _column_names(conn, "audit_logs")

    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.user_id == "carla@empresa.com"
    assert preserved.role == "user"  # the row was migrated, not rewritten
    assert preserved.session_id is None

    # And inserts still work against the upgraded table -- the failure this
    # migration exists to prevent is "table audit_logs has no column named ...".
    #
    # The new row carries its session_id as of STORY-008, which added the column
    # to the INSERT. STORY-003 pinned this as None and said in as many words that
    # STORY-008 would have to come back and change the line deliberately -- this
    # is that change, and it is what makes the migrated table demonstrably
    # writable through the *current* write path, not merely through the one that
    # existed when the migration was written.
    insert_audit_log(
        AuditLog(
            timestamp="2026-09-01T09:30:00Z",
            user_id="bob@empresa.com",
            prompt_hash="def000",
            session_id="0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
        )
    )
    assert count_audit_logs() == 2
    assert get_audit_log(2).user_id == "bob@empresa.com"
    assert get_audit_log(2).session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"


def test_init_db_migrates_a_pre_dedup_key_database(uninitialized_db, db_connect):
    """PRD-009 STORY-002 AC 2: a database created before this PRD gains
    dedup_key and its index, the existing row reads NULL, and nothing is
    rewritten.

    `_add_missing_columns()` is **unmodified** by this story. This is evidence
    for that path carrying the new column, and for the index statement running
    only once the column exists -- placed before it, this test fails the boot.
    """
    _create_pre_dedup_key_database(db_connect, uninitialized_db)

    init_db()

    with get_connection() as conn:
        assert "dedup_key" in _column_names(conn, "audit_logs")
        assert len(_dedup_index_rows(conn)) == 1
        assert _index_columns(conn, "idx_audit_logs_dedup") == [
            "user_id",
            "dedup_key",
            "timestamp",
        ]

    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.user_id == "carla@empresa.com"
    assert preserved.session_id == "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"
    assert preserved.dedup_key is None

    insert_audit_log(
        AuditLog(
            timestamp="2026-09-16T09:30:00Z",
            user_id="bob@empresa.com",
            prompt_hash="def009",
            dedup_key="k",
        )
    )
    assert count_audit_logs() == 2
    assert get_audit_log(2).dedup_key == "k"


def test_init_db_migrates_a_pre_history_trimmed_database(
    uninitialized_db, db_connect
):
    """PRD-010 STORY-010 AC 2: a database whose chat_messages predates this PRD
    gains history_trimmed, the existing message reads NULL, and no row is
    rewritten.

    `_add_missing_columns()` is *generalized* by this story but behaviourally
    unchanged -- it took its table and mapping as parameters so this second call
    site could exist. This is evidence for that path carrying a chat column,
    exactly as the two tests above are for the audit ones.
    """
    _create_pre_history_trimmed_database(db_connect, uninitialized_db)

    init_db()

    with get_connection() as conn:
        assert "history_trimmed" in _column_names(conn, "chat_messages")

    (preserved,) = list_chat_messages(_PRE_010_SESSION_ID, "carla@empresa.com")
    assert preserved.history_trimmed is None
    assert preserved.content == "an answer"
    assert preserved.tokens_used == 7
    assert preserved.model_used == "openai/gpt-4o-mini"
    assert preserved.created_at == "2026-09-17T09:00:01Z"

    append_chat_message(
        StoredMessage(
            session_id=_PRE_010_SESSION_ID,
            kind="assistant",
            content="a newer answer",
            history_trimmed=2,
        ),
        _PRE_010_SESSION_ID,
        "carla@empresa.com",
    )

    restored = list_chat_messages(_PRE_010_SESSION_ID, "carla@empresa.com")
    assert [message.history_trimmed for message in restored] == [None, 2]


def test_init_db_adds_the_history_trimmed_column_after_creating_the_table(
    uninitialized_db, db_connect, monkeypatch
):
    """The story's ordering rule, pinned directly rather than only through its
    symptom: CREATE_CHAT_MESSAGES_TABLE precedes the ALTER that adds
    history_trimmed, on the one `_session()` connection that builds the whole
    schema.

    The mirror of test_init_db_creates_the_dedup_index_after_adding_the_column
    below, and the opposite ordering for the opposite reason: an index needs its
    column to exist first, a column pass needs its *table* to exist first.
    """
    _create_pre_history_trimmed_database(db_connect, uninitialized_db)
    statements: list[str] = []
    connections: list[object] = []

    class _RecordingConnection(_DelegatingConnection):
        def execute(self, sql, *parameters):
            statements.append(sql)
            return self._conn.execute(sql, *parameters)

    def _record(conn):
        proxy = _RecordingConnection(conn)
        connections.append(proxy)
        return proxy

    _install(monkeypatch, _record)

    init_db()

    alter = [
        i
        for i, sql in enumerate(statements)
        if "ALTER TABLE CHAT_MESSAGES ADD COLUMN HISTORY_TRIMMED"
        in " ".join(sql.upper().split())
    ]
    assert len(alter) == 1, statements
    assert CREATE_CHAT_MESSAGES_TABLE in statements, statements
    assert statements.index(CREATE_CHAT_MESSAGES_TABLE) < alter[0], statements
    # check_database_reachable()'s probe plus the one bootstrap `_session()`.
    assert len(connections) == 2


def test_init_db_adds_no_history_trimmed_alter_to_a_fresh_database(
    uninitialized_db, monkeypatch
):
    """The other half of the ordering rule, and the one a symptom cannot show.

    On a database with no tables at all, CREATE_CHAT_MESSAGES_TABLE declares the
    column itself, so the pass that follows must find it and issue **nothing**.
    A pass placed before the CREATE would instead read "no columns" from a
    PRAGMA against a table that does not exist -- indistinguishable from a table
    missing every column -- and ALTER a table that is not there, which fails
    every boot. This test is what makes that regression visible here rather than
    on first deployment.
    """
    statements: list[str] = []

    class _RecordingConnection(_DelegatingConnection):
        def execute(self, sql, *parameters):
            statements.append(sql)
            return self._conn.execute(sql, *parameters)

    _install(monkeypatch, _RecordingConnection)

    init_db()

    assert statements, "the proxy captured nothing -- the patch did not take"
    assert not any("ALTER" in sql.upper() for sql in statements), statements
    assert CREATE_CHAT_MESSAGES_TABLE in statements, statements

    monkeypatch.undo()
    with get_connection() as conn:
        assert "history_trimmed" in _column_names(conn, "chat_messages")


# --- PRD-013 STORY-008: users limit overrides --------------------------------


def test_init_db_migrates_a_pre_user_limits_database(uninitialized_db, db_connect):
    """STORY-008 AC1: a `users` table that predates the overrides gains both
    columns through USERS_ADDED_COLUMNS, every existing row reads NULL on both,
    and nothing else about the rows changes."""
    _create_pre_user_limits_database(db_connect, uninitialized_db)

    init_db()

    with get_connection() as conn:
        columns = _column_names(conn, "users")
    assert "token_budget_daily" in columns
    assert "requests_per_minute" in columns

    dana = get_user("dana")
    assert dana.token_budget_daily is None
    assert dana.requests_per_minute is None
    assert (dana.role, dana.token_hash, dana.active, dana.created_at) == (
        "user", "hash-dana", True, "2026-10-01T09:00:00Z",
    )
    eli = get_user("eli")
    assert eli.token_budget_daily is None
    assert eli.requests_per_minute is None
    assert eli.active is False  # the revoked row is migrated, not reactivated
    # The lookup path that resolve() uses reads the migrated row too.
    assert find_user_by_token_hash("hash-dana").token_budget_daily is None


def test_init_db_adds_the_user_limit_columns_after_creating_the_table(
    uninitialized_db, db_connect, monkeypatch
):
    """The ordering rule for the third pass, pinned directly:
    CREATE_USERS_TABLE precedes both ALTERs, on the one bootstrap connection.
    The same rule, for the same reason, as the chat_messages pass."""
    _create_pre_user_limits_database(db_connect, uninitialized_db)
    statements: list[str] = []
    connections: list[object] = []

    class _RecordingConnection(_DelegatingConnection):
        def execute(self, sql, *parameters):
            statements.append(sql)
            return self._conn.execute(sql, *parameters)

    def _record(conn):
        proxy = _RecordingConnection(conn)
        connections.append(proxy)
        return proxy

    _install(monkeypatch, _record)

    init_db()

    normalized = [" ".join(sql.upper().split()) for sql in statements]
    alters = [
        i
        for i, sql in enumerate(normalized)
        if sql.startswith("ALTER TABLE USERS ADD COLUMN")
    ]
    assert len(alters) == 2, statements
    assert CREATE_USERS_TABLE in statements, statements
    assert statements.index(CREATE_USERS_TABLE) < alters[0], statements
    # check_database_reachable()'s probe plus the one bootstrap `_session()`.
    assert len(connections) == 2


def test_init_db_adds_no_user_limit_alter_to_a_fresh_database(
    uninitialized_db, monkeypatch
):
    """On a database with no tables, CREATE_USERS_TABLE declares both columns
    itself, so the pass that follows must find them and issue nothing."""
    statements: list[str] = []

    class _RecordingConnection(_DelegatingConnection):
        def execute(self, sql, *parameters):
            statements.append(sql)
            return self._conn.execute(sql, *parameters)

    _install(monkeypatch, _RecordingConnection)

    init_db()

    assert statements, "the proxy captured nothing -- the patch did not take"
    assert not any("ALTER TABLE USERS" in sql.upper() for sql in statements), statements

    monkeypatch.undo()
    with get_connection() as conn:
        columns = _column_names(conn, "users")
    assert "token_budget_daily" in columns
    assert "requests_per_minute" in columns


_DANA_HASH = "hash-dana"


def _insert_dana() -> None:
    insert_user(User(user_id="dana", role="user", token_hash=_DANA_HASH))


def test_set_user_limits_sets_one_column_and_leaves_the_other(temp_db):
    _insert_dana()
    set_user_limits("dana", requests_per_minute=30)

    assert set_user_limits("dana", token_budget_daily=5_000_000) is True

    dana = get_user("dana")
    assert dana.token_budget_daily == 5_000_000
    assert dana.requests_per_minute == 30  # untouched by the second call


def test_set_user_limits_none_clears_to_null(temp_db):
    _insert_dana()
    set_user_limits("dana", token_budget_daily=100, requests_per_minute=10)

    assert set_user_limits("dana", token_budget_daily=None) is True

    dana = get_user("dana")
    assert dana.token_budget_daily is None
    assert dana.requests_per_minute == 10


def test_set_user_limits_sets_both_in_one_call(temp_db):
    _insert_dana()

    assert set_user_limits("dana", token_budget_daily=7, requests_per_minute=8)

    dana = get_user("dana")
    assert (dana.token_budget_daily, dana.requests_per_minute) == (7, 8)


def test_set_user_limits_unknown_user_returns_false_and_writes_nothing(temp_db):
    assert set_user_limits("ghost", token_budget_daily=5) is False
    assert get_user("ghost") is None
    assert list_users() == []


def test_set_user_limits_with_nothing_to_set_raises(temp_db):
    _insert_dana()

    with pytest.raises(ValueError):
        set_user_limits("dana")


def test_find_user_by_token_hash_carries_the_overrides(temp_db):
    """The row resolve() reads on every request carries the overrides, so
    Identity gets them with no extra round trip (PRD-013 Section 6.6)."""
    _insert_dana()
    set_user_limits("dana", token_budget_daily=5_000_000)

    user = find_user_by_token_hash(_DANA_HASH)

    assert user.token_budget_daily == 5_000_000
    assert user.requests_per_minute is None


def test_init_db_creates_the_dedup_index_after_adding_the_column(
    uninitialized_db, db_connect, monkeypatch
):
    """The story's ordering rule, pinned directly rather than only through its
    symptom: the ALTER that adds dedup_key precedes the index on it, on the one
    `_session()` connection that builds the whole schema."""
    _create_pre_dedup_key_database(db_connect, uninitialized_db)
    statements: list[str] = []
    connections: list[object] = []

    class _RecordingConnection(_DelegatingConnection):
        def execute(self, sql, *parameters):
            statements.append(sql)
            return self._conn.execute(sql, *parameters)

    def _record(conn):
        proxy = _RecordingConnection(conn)
        connections.append(proxy)
        return proxy

    _install(monkeypatch, _record)

    init_db()

    alter = [
        i
        for i, sql in enumerate(statements)
        if "ALTER TABLE AUDIT_LOGS ADD COLUMN DEDUP_KEY" in " ".join(sql.upper().split())
    ]
    assert len(alter) == 1, statements
    assert CREATE_AUDIT_LOGS_DEDUP_INDEX in statements, statements
    assert alter[0] < statements.index(CREATE_AUDIT_LOGS_DEDUP_INDEX), statements
    # check_database_reachable()'s probe plus the one bootstrap `_session()`.
    assert len(connections) == 2
    assert statements.count("SELECT 1") == 1, statements


def test_bootstrap_disabled_creates_no_chat_tables(database_url, monkeypatch):
    """AC 5, the half the existing bootstrap test cannot reach.

    `test_bootstrap_disabled_skips_the_guard_and_the_schema` points the module
    at a dead endpoint, which proves the *reachability guard* was skipped but
    leaves no database to interrogate afterwards. This one runs against the
    reachable test endpoint on an empty database, so it can assert what the
    other cannot: with the flag off, `init_db()` returns before issuing a single
    statement, and the two new tables are no exception to that.
    """
    monkeypatch.setattr(settings, "DB_BOOTSTRAP_ENABLED", False)

    init_db()

    with get_connection() as conn:
        assert _table_names(conn) == set()


def test_find_user_by_token_hash_returns_active_user(temp_db):
    insert_user(
        User(
            user_id="ana",
            role="user",
            token_hash="hash-ana",
            created_at="2026-08-28T10:00:00Z",
        )
    )

    found = find_user_by_token_hash("hash-ana")

    assert found is not None
    assert found.user_id == "ana"
    assert found.role == "user"
    assert found.active is True
    assert found.created_at == "2026-08-28T10:00:00Z"


def test_find_user_by_token_hash_ignores_deactivated_user(temp_db):
    """Revocation must break credential resolution while leaving the row
    readable administratively -- both halves of AC2 in one assertion set."""
    insert_user(User(user_id="ana", role="user", token_hash="hash-ana"))
    deactivate_user("ana")

    assert find_user_by_token_hash("hash-ana") is None

    still_there = get_user("ana")
    assert still_there is not None
    assert still_there.active is False


def test_find_user_by_token_hash_unknown_returns_none(temp_db):
    assert find_user_by_token_hash("nope") is None


def test_find_user_by_token_hash_returns_none_when_users_table_does_not_exist(
    uninitialized_db,
):
    """PRD-007 STORY-002 characterization test.

    Pins the `except sqlite3.OperationalError` arm at app/db/database.py:289:
    a missing `users` table is folded into the same "no match" outcome as an
    unknown credential, rather than escaping to the caller.

    Asserted by return value, never by exception type -- STORY-004 replaces
    the driver's exception with a module-owned one, and this test must keep
    passing across that swap untouched.
    """
    assert find_user_by_token_hash("any-hash") is None


def test_find_user_by_token_hash_is_exact_not_prefix(temp_db):
    """Guards against anyone turning the `=` into a LIKE: a prefix match would
    let a truncated digest authenticate."""
    insert_user(User(user_id="ana", role="user", token_hash="abc123"))

    assert find_user_by_token_hash("abc") is None
    assert find_user_by_token_hash("abc123") is not None


def test_deactivate_user_retains_the_row(temp_db):
    """Revocation is not deletion: audit_logs rows carry a bare user_id with no
    foreign key, so deleting the user would orphan the audit trail."""
    insert_user(
        User(
            user_id="ana",
            role="user",
            token_hash="hash-ana",
            created_at="2026-08-28T10:00:00Z",
        )
    )

    assert deactivate_user("ana") is True

    revoked = get_user("ana")
    assert revoked is not None
    assert revoked.active is False
    assert revoked.created_at == "2026-08-28T10:00:00Z"
    assert revoked.role == "user"


def test_deactivate_user_unknown_returns_false(temp_db):
    assert deactivate_user("ghost") is False


def test_deactivate_user_is_idempotent(temp_db):
    """rowcount counts matched rows, not changed ones, so a second deactivation
    still reports True. Documented so nobody "fixes" it into False later."""
    insert_user(User(user_id="ana", role="user", token_hash="hash-ana"))

    assert deactivate_user("ana") is True
    assert deactivate_user("ana") is True
    assert get_user("ana").active is False


def test_count_active_users_empty_returns_zero(temp_db):
    assert count_active_users() == 0


def test_count_active_users_excludes_deactivated(temp_db):
    insert_user(User(user_id="ana", role="user", token_hash="h-ana"))
    insert_user(User(user_id="bob", role="auditor", token_hash="h-bob"))
    insert_user(User(user_id="cleo", role="admin", token_hash="h-cleo"))

    deactivate_user("bob")

    assert count_active_users() == 2
    assert len(list_users()) == 3  # the revoked row is retained


def test_find_user_by_token_hash_uses_the_index(temp_db):
    """AC5: the lookup is on the hot path of every authenticated request, so it
    must not degrade to a table scan as the users table grows."""
    insert_user(User(user_id="ana", role="user", token_hash="hash-ana"))

    with get_connection() as conn:
        plan = " ".join(
            row["detail"]
            for row in conn.execute(
                "EXPLAIN QUERY PLAN "
                "SELECT * FROM users WHERE token_hash = ? AND active = 1",
                ("hash-ana",),
            )
        )

    assert "idx_users_token_hash" in plan, plan
    assert "SCAN" not in plan.upper(), plan


def test_insert_and_read_user_round_trip(temp_db):
    entry = User(
        user_id="ana@empresa.com",
        role="auditor",
        token_hash="a" * 64,
        active=False,
        created_at="2026-08-28T10:30:00Z",
    )

    returned = insert_user(entry)
    fetched = get_user("ana@empresa.com")

    assert returned == "ana@empresa.com"
    assert fetched is not None
    assert fetched.user_id == entry.user_id
    assert fetched.role == entry.role
    assert fetched.token_hash == entry.token_hash
    assert fetched.active is False
    assert fetched.created_at == entry.created_at


def test_insert_user_defaults_created_at_to_utc_now(temp_db):
    insert_user(User(user_id="ana", role="user", token_hash="hash-ana"))

    created_at = get_user("ana").created_at

    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", created_at)
    # Same format as audit_logger.py, so both tables sort and compare alike.
    assert datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ")


def test_insert_user_rejects_duplicate_user_id(temp_db):
    insert_user(User(user_id="ana", role="user", token_hash="h-1"))

    with pytest.raises(IntegrityError) as exc_info:
        insert_user(User(user_id="ana", role="admin", token_hash="h-2"))

    # The module-owned type carries which constraint failed, so a caller can tell
    # this apart from a duplicate token_hash (PRD-007 STORY-004 AC1).
    assert exc_info.value.constraint == "users.user_id"


def test_insert_user_rejects_duplicate_token_hash(temp_db):
    """The index is UNIQUE on purpose: without it, two rows could share a
    credential and the lookup would return an arbitrary winner."""
    insert_user(User(user_id="ana", role="user", token_hash="shared-hash"))

    with pytest.raises(IntegrityError) as exc_info:
        insert_user(User(user_id="bob", role="user", token_hash="shared-hash"))

    assert exc_info.value.constraint == "users.token_hash"


def test_no_driver_exception_escapes_app_db(temp_db):
    """PRD-007 STORY-004 AC2: every driver exception is translated at the
    module boundary, so no caller ever sees a sqlite3 type."""
    with get_connection() as conn:
        conn.execute("DROP TABLE audit_logs")

    with pytest.raises(MissingRelationError) as exc_info:
        count_audit_logs()

    raised = exc_info.value
    assert raised.relation == "audit_logs"
    # A subclass of the general failure on purpose: duplicate_checker catches
    # StorageError and must keep catching a missing table, exactly as
    # `except sqlite3.Error` did before the translation existed.
    assert isinstance(raised, StorageError)
    assert not isinstance(raised, sqlite3.Error)


def test_find_user_by_token_hash_raises_when_the_failure_is_not_a_missing_table(
    temp_db, monkeypatch
):
    """The 401 arm is narrow by design (PRD-007 STORY-004, Design Note 3).

    Before the translation it caught every sqlite3.OperationalError, so a locked
    or unreadable database resolved as "no match" -- a real storage outage
    reported as a bad credential. Only a missing `users` table folds into None
    now; anything else must surface. The induced failure is the libSQL driver's
    own shape since STORY-006, which is the point: the arm has to stay narrow
    across a driver swap, not merely across a refactor.

    Mirrors the connection-patching idiom at test_init_db_issues_no_alter... --
    a proxy stands in for the connection so the failure is induced at execute
    time rather than by writing a broken database to disk.
    """

    class _LockedConnection:
        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, *exc_info):
            return self._conn.__exit__(*exc_info)

        def execute(self, *args, **kwargs):
            # The driver's real failure shape, captured from the live endpoint by
            # PRD-007 STORY-006: libSQL raises a bare `builtins.ValueError` whose
            # message is Hrana-wrapped, and `_translated()` recognises it by that
            # wrapper rather than by an exception type there is none of.
            raise ValueError(
                "Hrana: `stream error: `Error { message: \"SQLite error: database "
                'is locked", code: "SQLITE_BUSY" }``'
            )

    real_get_connection = database.get_connection
    monkeypatch.setattr(
        database, "get_connection", lambda: _LockedConnection(real_get_connection())
    )

    with pytest.raises(StorageError) as exc_info:
        find_user_by_token_hash("any-hash")

    assert not isinstance(exc_info.value, MissingRelationError)
    assert "locked" in str(exc_info.value)


def test_get_user_missing_returns_none(temp_db):
    assert get_user("ghost") is None


def test_list_users_includes_deactivated(temp_db):
    insert_user(User(user_id="ana", role="user", token_hash="h-ana"))
    insert_user(User(user_id="bob", role="user", token_hash="h-bob"))

    deactivate_user("bob")

    assert len(list_users()) == 2


def test_set_user_token_hash_rotates_the_credential(temp_db):
    insert_user(User(user_id="ana", role="user", token_hash="old-hash"))

    assert set_user_token_hash("ana", "new-hash") is True

    assert find_user_by_token_hash("old-hash") is None
    rotated = find_user_by_token_hash("new-hash")
    assert rotated is not None
    assert rotated.user_id == "ana"


def test_set_user_token_hash_unknown_returns_false(temp_db):
    assert set_user_token_hash("ghost", "hash") is False


# PRD-007 STORY-006: the shared client itself
# ---------------------------------------------------------------------------


def test_the_shared_client_is_reused_across_calls(temp_db):
    """PRD-007 Section 6 Pattern 1. Against a remote endpoint every construction
    is a TCP + TLS handshake, so a client built per call would make a single
    admin console load pay ten of them. Asserted by identity, because "it is
    reused" is the whole claim -- a correct-looking module that quietly rebuilds
    passes every other test in this file."""
    first = database._shared_client()

    count_audit_logs()

    assert database._shared_client() is first


def test_the_shared_client_is_rebuilt_when_the_database_url_changes(
    temp_db, monkeypatch
):
    """The cache is keyed on the URL, and it has to be.

    Every fixture in `tests/conftest.py` repoints `settings.DATABASE_URL` on the
    constructed `Settings` instance. A client cached without regard to that
    would keep serving the endpoint it was first built against -- so one test's
    reads would come from another's database, and the whole suite would report
    green while testing one thing.
    """
    first = database._shared_client()

    monkeypatch.setattr(settings, "DATABASE_URL", "http://127.0.0.1:59999")

    assert database._shared_client() is not first


# PRD-008 STORY-024: recovering a dead stream
# ---------------------------------------------------------------------------
#
# The client above is cached for the life of the process, and the stream behind
# it is server-side state the server expires when it goes quiet. Before this
# story nothing ever set `_client = None`, so an idle process was a dead one:
# the first request after the pause failed and so did every one after it.
#
# **None of this can be reached by waiting.** Every pytest run is a fresh
# process that queries continuously, so the stream is never idle long enough to
# expire -- which is exactly why the defect survived 1472 passing tests. The
# dead stream is therefore simulated, and the one assertion that needs a wall
# clock is the manual boot in the story's AC 9.

#: The idle-expiry message, captured verbatim from the live driver twice: the
#: PRD-007 STORY-009 report and the PRD-008 STORY-014 report record the same
#: text. Pinned as a literal for the reason `_MISSING_RELATION` is -- libSQL
#: raises a bare ValueError, so message text is the only thing to branch on.
_STREAM_EXPIRED_TEXT = (
    "Hrana: `api error: `status=400 Bad Request, "
    'body={"message":"The stream has expired due to inactivity",'
    '"code":"STREAM_EXPIRED"}``'
)

#: The post-restart message, captured verbatim during STORY-024 by restarting
#: the libSQL server under a live process. Worth noting that it is **not** shaped
#: like the one above: the body is plain text, with no JSON and no `code` field
#: to branch on even if this module wanted to -- which is the second reason the
#: classifier reads message text. `libsql-server` raises it from
#: `ProtocolError::BatonInvalid`, for a stream handle the server no longer has.
_INVALID_BATON_TEXT = (
    "Hrana: `api error: `status=400 Bad Request, "
    "body=Received an invalid baton``"
)


@pytest.fixture
def _restore_client_cache():
    """Drops all three pieces of client cache state after the test.

    Separate from `_restore_shared_client` below, which these tests could
    otherwise have borrowed: the tests in this section stub `_client` outright
    and force the idle gate open by rewinding `_client_used_at`, so a stale
    timestamp left behind would make the *next* test probe, or decline to, for
    reasons that have nothing to do with it.
    """
    yield
    database._client = None
    database._client_key = None
    database._client_used_at = 0.0


class _StandInClient:
    """A client that fails its first `execute()` and delegates afterwards.

    Everything but `execute` is delegated, so the object is a usable client for
    `_Connection`'s `commit()` / `rollback()` as well -- the same
    proxy-over-the-real-thing idiom as `_LockedConnection` and the recording
    connections elsewhere in this file, one level lower down.
    """

    def __init__(self, real, message: str, failures: int = 1) -> None:
        self._real = real
        self._message = message
        self._remaining = failures
        self.statements: list = []

    def execute(self, sql, *parameters):
        self.statements.append(sql)
        if self._remaining > 0:
            self._remaining -= 1
            raise ValueError(self._message)
        return self._real.execute(sql, *parameters)

    def __getattr__(self, name):
        return getattr(self._real, name)


def _counting_connect(monkeypatch, result) -> list:
    """Points `libsql.connect` at `result` and records every construction.

    Construction count is the assertion these tests turn on: "the dead client
    was discarded and a new one was built" is a claim about `libsql.connect`
    being called, and "the reconnect happens at most once" is a claim about how
    many times.
    """
    built: list = []

    def _connect(url, auth_token=None):
        built.append(url)
        return result

    monkeypatch.setattr(database.libsql, "connect", _connect)
    return built


def test_a_dead_stream_is_discarded_and_the_call_is_served(
    temp_db, monkeypatch, _restore_client_cache
):
    """AC 1 and AC 4: the caller sees a result, not a StorageError.

    The stand-in raises the captured expiry text on its first call and serves
    the second, and `libsql.connect` hands the recovery that same object back --
    so both of its arms are exercised by one call, and the construction counter
    is what proves the dead client was actually discarded rather than retried
    in place. Retrying in place cannot work: the baton the client holds is for a
    stream the server has already dropped.
    """
    real = database._shared_client()
    stand_in = _StandInClient(real, _STREAM_EXPIRED_TEXT)
    database._client = stand_in
    database._client_used_at = 0.0  # past the idle gate, so the probe fires
    built = _counting_connect(monkeypatch, stand_in)

    total = count_audit_logs()

    assert total == 0
    assert len(built) == 1
    assert stand_in.statements[0] == "SELECT 1"
    assert len(stand_in.statements) == 2


def test_a_second_connection_failure_surfaces_rather_than_looping(
    temp_db, monkeypatch, _restore_client_cache
):
    """AC 2. A database that is genuinely down must stay visible.

    The replacement client is dead too, and the failure it raises has to reach
    the caller as a `StorageError`. Asserting the construction count is what
    makes a retry loop fail this test rather than hang it -- a loop would build
    a third client, and a fourth.
    """
    real = database._shared_client()
    dead = _StandInClient(real, _STREAM_EXPIRED_TEXT, failures=99)
    database._client = dead
    database._client_used_at = 0.0
    built = _counting_connect(monkeypatch, dead)
    monkeypatch.setattr(database, "_retry_sleep", lambda seconds: None)

    with pytest.raises(StorageError) as exc_info:
        count_audit_logs()

    assert not isinstance(exc_info.value, (IntegrityError, MissingRelationError))
    # PRD-018 D5: `count_audit_logs` is a READ unit, retried at most three times,
    # each attempt on a freshly built client (one from the idle probe's
    # replacement, two from `_unit_of_work`'s rebuilds after `_translated()`
    # dropped the dead one). Still bounded, still a `StorageError`: the premise
    # of "a down database stays visible" holds. This was `== 1` before the retry.
    assert len(built) == database._RETRY_MAX_ATTEMPTS
    assert database._client is None  # dropped, so the next call rebuilds


@pytest.mark.parametrize(
    "message, recognised",
    [
        (_STREAM_EXPIRED_TEXT, True),
        (_INVALID_BATON_TEXT, True),
        ("Received an invalid baton", True),
        ('Hrana: `... "SQLite error: UNIQUE constraint failed: users.token_hash"', False),
        ('Hrana: `... "SQLite error: no such table: users"', False),
    ],
)
def test_the_captured_dead_stream_messages_are_told_from_statement_failures(
    message, recognised
):
    """AC 5, and the negative half of AC 3.

    The two messages this defect actually produces are recognised, and the two
    the schema produces are not -- a classifier that could not tell them apart
    would reconnect on a constraint violation, which is a write the database
    correctly refused.
    """
    assert database._is_dead_stream(message) is recognised


def test_a_constraint_violation_does_not_discard_the_client(
    temp_db, _restore_client_cache
):
    """AC 3, against the real driver rather than a stand-in.

    A duplicate `user_id` is the constraint this schema actually violates, so
    the message is the driver's own and not a literal this file composed.
    """
    insert_user(User(user_id="ana", role="user", token_hash="h-ana"))
    before = database._shared_client()

    with pytest.raises(IntegrityError):
        insert_user(User(user_id="ana", role="user", token_hash="h-otro"))

    assert database._client is before


def test_a_missing_table_does_not_discard_the_client(
    temp_db, monkeypatch, _restore_client_cache
):
    """AC 3's other half. `no such table` is a schema fault, not a dead stream."""
    before = database._shared_client()

    class _NoSuchTable:
        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, *exc_info):
            return self._conn.__exit__(*exc_info)

        def execute(self, *args, **kwargs):
            raise _driver_error("no such table: audit_logs")

    _install(monkeypatch, _NoSuchTable)

    with pytest.raises(MissingRelationError):
        count_audit_logs()

    assert database._client is before


def test_a_dead_stream_mid_statement_invalidates_without_retrying(
    temp_db, monkeypatch, _restore_client_cache
):
    """AC 6, which is the constraint the whole design is shaped around.

    A stream can die after the probe has passed -- inside the transaction
    `_session()` has already opened. `_translated()` may therefore *invalidate*
    but must never *retry*: the caller's body has run, and replaying half a
    transaction is a worse defect than the one this story fixes. So the count of
    executes must be exactly one, the caller must still see a `StorageError`,
    and the recovery must be deferred to the next call, which finds no cached
    client and builds one.
    """
    executes: list = []

    class _DyingStream:
        def __init__(self, conn):
            self._conn = conn

        def __enter__(self):
            self._conn.__enter__()
            return self

        def __exit__(self, *exc_info):
            return self._conn.__exit__(*exc_info)

        def execute(self, sql, *parameters):
            executes.append(sql)
            raise ValueError(_STREAM_EXPIRED_TEXT)

    _install(monkeypatch, _DyingStream)

    # PRD-018 D1: the no-retry contract belongs to `_translated()` / `_session()`,
    # and that is what this pins, so it drives them directly. The public read now
    # retries one level up, in `_unit_of_work`, which
    # `tests/test_db_resilience_retry.py` covers.
    with pytest.raises(StorageError):
        with database._session() as conn:
            conn.execute("SELECT COUNT(*) AS n FROM audit_logs")

    assert executes == ["SELECT COUNT(*) AS n FROM audit_logs"]
    assert database._client is None


def test_many_threads_finding_the_stream_dead_together_build_one_client(
    temp_db, monkeypatch, _restore_client_cache
):
    """The recovery must not undo STORY-006's central measurement.

    Eight threads writing through a client *per thread* lost 169 of 200 writes
    to `TRANSACTION_TIMEOUT`; one shared client lost none. A recovery that let
    every thread that discovered the dead stream build its own replacement would
    reconstruct that configuration at exactly the worst moment -- the first
    burst of traffic after a quiet period, which is when the whole rebuild
    happens. So the probe and the rebuild both run under `_client_lock`, and the
    proof is arithmetic: eight threads, **one** construction.
    """
    real = database._shared_client()
    stand_in = _StandInClient(real, _STREAM_EXPIRED_TEXT)
    database._client = stand_in
    database._client_used_at = 0.0
    built = _counting_connect(monkeypatch, stand_in)

    failures = _run_concurrently(8, count_audit_logs)

    assert failures == []
    assert len(built) == 1


def test_a_busy_client_is_not_probed(temp_db, _restore_client_cache):
    """The cost bound, made falsifiable.

    The probe is gated on idle time precisely so an active process never pays
    for it. Two reads issued back to back must put two statements on the wire
    and nothing else -- if the gate were ever removed, or the threshold set to
    zero, this test is what fails.
    """
    real = database._shared_client()
    recorder = _StandInClient(real, _STREAM_EXPIRED_TEXT, failures=0)
    database._client = recorder
    database._client_used_at = time.monotonic()

    count_audit_logs()
    count_audit_logs()

    assert "SELECT 1" not in recorder.statements
    assert len(recorder.statements) == 2


# PRD-007 STORY-007: concurrent init_db()
# ---------------------------------------------------------------------------
#
# The race is the read-then-ALTER pair in `_add_missing_columns()`: two
# instances can both read a column as missing, and the loser's ALTER fails with
# `duplicate column name`. Because init_db() runs at import time, the loser is a
# container that will not boot.
#
# Four of the six tests below are *deterministic* -- they reproduce the loser's
# condition directly rather than hoping an interleave occurs. The two N-thread
# tests at the end are realism, and say so in their own docstrings: on their own
# they would pass whether or not the race ever happened, which is exactly the
# kind of evidence AC7 rejects.


class _DelegatingConnection:
    """Base for the connection proxies below: passes everything through.

    Same idiom as `_RecordingConnection` and `_LockedConnection` above, which
    STORY-006 introduced because the libSQL connection has no
    `set_trace_callback` equivalent to hook instead.
    """

    def __init__(self, conn):
        self._conn = conn

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self._conn.__exit__(*exc_info)

    def execute(self, sql, *parameters):
        return self._conn.execute(sql, *parameters)


class _StaleReadConnection(_DelegatingConnection):
    """Reports `audit_logs` as having no columns; everything else is real."""

    def execute(self, sql, *parameters):
        if _is_table_info(sql):
            return []
        return self._conn.execute(sql, *parameters)


class _GatedConnection(_DelegatingConnection):
    """Holds the caller at `gate` once its PRAGMA table_info has returned."""

    def __init__(self, conn, gate):
        super().__init__(conn)
        self._gate = gate

    def execute(self, sql, *parameters):
        result = self._conn.execute(sql, *parameters)
        if _is_table_info(sql):
            # Materialise before waiting: the caller must already hold its stale
            # view, and no cursor may stay open across the barrier.
            result = result.fetchall()
            self._gate.wait()
        return result


class _FailingAlterConnection(_DelegatingConnection):
    """Passes everything through but fails every ADD COLUMN."""

    def __init__(self, conn, message):
        super().__init__(conn)
        self._message = message

    def execute(self, sql, *parameters):
        if _is_add_column(sql):
            raise _driver_error(self._message)
        return self._conn.execute(sql, *parameters)


def _is_table_info(sql: str) -> bool:
    return sql.strip().upper().startswith("PRAGMA TABLE_INFO")


def _is_add_column(sql: str) -> bool:
    return "ADD COLUMN" in sql.upper()


def _install(monkeypatch, make_proxy) -> None:
    """Points `database.get_connection` at a proxy over the real connection."""
    real_get_connection = database.get_connection
    monkeypatch.setattr(
        database, "get_connection", lambda: make_proxy(real_get_connection())
    )


def _driver_error(message: str) -> ValueError:
    """The driver's real failure shape, captured from the live endpoint.

    libSQL raises a bare `builtins.ValueError` whose message is Hrana-wrapped,
    and `_translated()` recognises it by that wrapper rather than by an
    exception type there is none of (STORY-001 3.5).
    """
    return ValueError(
        'Hrana: `stream error: `Error { message: "SQLite error: '
        + message
        + '", code: "SQLITE_UNKNOWN" }`'
    )


def _run_concurrently(count, work):
    """Runs `work` in `count` threads released together, and returns failures.

    The barrier is the point: started sequentially the threads would finish one
    after another and the interleave under test would never occur.

    The workers reach the database through `database.get_connection()` like
    everything else. STORY-006 measured a client per thread losing 169 of 200
    writes to TRANSACTION_TIMEOUT, so a test that built its own client would be
    testing a configuration the application does not use.
    """
    start = threading.Barrier(count, timeout=30)
    failures: list = []
    lock = threading.Lock()

    def worker():
        try:
            start.wait()
            work()
        except BaseException as exc:  # noqa: BLE001 -- reported, never swallowed
            with lock:
                failures.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads), "a worker hung"
    return failures


def test_add_missing_columns_treats_an_existing_column_as_success(
    temp_db, monkeypatch
):
    """The losing instance's exact condition, without needing a race to occur.

    This is the deterministic half of AC7. `temp_db` leaves the schema current,
    and the proxy reports `audit_logs` as having no columns at all -- the stale
    read a loser gets when another instance ALTERs between its PRAGMA and its
    own ALTER. All five ADD COLUMNs therefore fire against a table that already
    has them, and every one of them fails. init_db() must still return.

    The users-table assertion is not incidental: it proves the statements
    *after* the swallowed failures still landed, i.e. that a converging instance
    finishes its migration rather than committing a half-built schema.

    Since PRD-010 STORY-010 this covers **both** tables that migrate columns.
    The proxy blanks every `PRAGMA table_info`, and `init_db()` now runs a pass
    over `chat_messages` too, so that ALTER also fires against a table that
    already has the column and must converge the same way.
    """
    _install(monkeypatch, _StaleReadConnection)

    init_db()  # must not raise

    monkeypatch.undo()
    with get_connection() as conn:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]
        chat_columns = _column_names(conn, "chat_messages")
        users = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()

    for name in AUDIT_LOGS_ADDED_COLUMNS:
        assert columns.count(name) == 1, f"{name} present {columns.count(name)} times"
    for name in CHAT_MESSAGES_ADDED_COLUMNS:
        assert chat_columns.count(name) == 1, (
            f"{name} present {chat_columns.count(name)} times"
        )
    assert users is not None, "the statements after the swallowed failures were lost"


def test_two_init_db_calls_interleaved_between_read_and_alter_both_succeed(
    uninitialized_db, db_connect, monkeypatch
):
    """The race itself, forced rather than hoped for -- the other half of AC7.

    Both threads are held at a barrier *after* their PRAGMA returns and before
    either ALTERs, so both are guaranteed to act on the same stale view. That is
    precisely the interleave PRAGMA(A) -> PRAGMA(B) -> ALTER(A) -> ALTER(B) that
    Section 6 Pattern 5 describes, and here it happens on every run.

    Two details that keep this safe. The barrier is released only after
    `execute()` has returned, so no thread blocks while the driver holds
    anything -- `_client_lock` guards client *construction*, never execution.
    And the barrier carries a timeout, so a deadlock fails the test instead of
    hanging the suite.
    """
    _create_pre_pii_database(db_connect, uninitialized_db)
    gate = threading.Barrier(2, timeout=30)
    _install(monkeypatch, lambda conn: _GatedConnection(conn, gate))

    failures = _run_concurrently(2, init_db)

    assert not failures, f"a concurrent init_db() raised: {failures}"

    monkeypatch.undo()
    with get_connection() as conn:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]

    assert set(AUDIT_LOGS_ADDED_COLUMNS) <= set(columns)
    assert len(columns) == len(set(columns)), "a column was added twice"
    assert count_audit_logs() == 1
    assert get_audit_log(1).user_id == "juan@empresa.com"


def test_two_init_db_calls_racing_on_session_id_both_converge(
    uninitialized_db, db_connect, monkeypatch
):
    """PRD-008 STORY-003 AC 4, and the reason it says "assert it, do not assume it".

    The two tests above already force the interleave, but they run against
    `_create_pre_pii_database`, where five columns are missing and the assertion
    is the generic `set(AUDIT_LOGS_ADDED_COLUMNS) <= set(columns)`. That set
    grew when STORY-002 added `session_id`, so those tests began covering the
    new column without anyone deciding they should -- and they would keep
    passing if `session_id` ever left the migration path, because four other
    columns would still be racing.

    Here it is the **only** column in flight: the fixture is `main`'s current
    19-column shape, so both threads read a stale PRAGMA missing exactly one
    column and both attempt `ADD COLUMN session_id`. One wins, one gets
    `duplicate column name`, and `_is_duplicate_column()` is what turns the
    loser's failure into convergence.

    `_add_missing_columns()` is unmodified by this story. This is evidence for
    an existing guarantee carrying a new column, not for new code -- which is
    exactly what the story asked to be proven rather than assumed.

    PRD-009 note: since STORY-002 `dedup_key` is in flight here too; the
    assertions below still name `session_id`, and
    `test_two_init_db_calls_racing_on_dedup_key_both_converge` isolates the other.
    """
    _create_pre_chat_sessions_database(db_connect, uninitialized_db)
    gate = threading.Barrier(2, timeout=30)
    _install(monkeypatch, lambda conn: _GatedConnection(conn, gate))

    failures = _run_concurrently(2, init_db)

    assert not failures, f"a concurrent init_db() raised: {failures}"

    monkeypatch.undo()
    with get_connection() as conn:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]

    assert columns.count("session_id") == 1, columns
    assert set(AUDIT_LOGS_ADDED_COLUMNS) <= set(columns)
    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.user_id == "carla@empresa.com"
    assert preserved.session_id is None


def test_two_init_db_calls_racing_on_dedup_key_both_converge(
    uninitialized_db, db_connect, monkeypatch
):
    """PRD-009 STORY-002 AC 3, asserted the way the session_id race above is.

    The fixture is the pre-PRD-009 20-column shape, so `dedup_key` is the
    **only** column in flight: both threads read a stale PRAGMA, both attempt
    `ADD COLUMN dedup_key`, and `_is_duplicate_column()` turns the loser's
    failure into convergence. Both then run `CREATE INDEX IF NOT EXISTS`, so the
    single index afterwards shows that statement is race-safe too.

    `_add_missing_columns()` is unmodified by this story -- evidence for an
    existing guarantee carrying a new column, not for new code.
    """
    _create_pre_dedup_key_database(db_connect, uninitialized_db)
    gate = threading.Barrier(2, timeout=30)
    _install(monkeypatch, lambda conn: _GatedConnection(conn, gate))

    failures = _run_concurrently(2, init_db)

    assert not failures, f"a concurrent init_db() raised: {failures}"

    monkeypatch.undo()
    with get_connection() as conn:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]
        index_rows = _dedup_index_rows(conn)

    assert columns.count("dedup_key") == 1, columns
    assert set(AUDIT_LOGS_ADDED_COLUMNS) <= set(columns)
    assert len(index_rows) == 1, index_rows
    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.user_id == "carla@empresa.com"
    assert preserved.dedup_key is None


def test_two_init_db_calls_racing_on_history_trimmed_both_converge(
    uninitialized_db, db_connect, monkeypatch
):
    """PRD-010 STORY-010 AC 3, asserted the way the two audit races above are.

    The fixture's chat_messages is the pre-PRD-010 15-column shape and its
    audit_logs is current, so `history_trimmed` is the **only** column in
    flight: both threads read a stale PRAGMA, both attempt
    `ADD COLUMN history_trimmed`, and `_is_duplicate_column()` turns the loser's
    failure into convergence rather than a container that will not boot.

    Each thread now crosses the reusable barrier three times, once per table,
    because `_GatedConnection` gates on every `PRAGMA table_info` and
    `init_db()` reads three (`users` joined in PRD-013 STORY-008). Both threads
    run the identical path, so the cycles match; an asymmetric
    one would raise `BrokenBarrierError` inside the 30 s timeout and fail this
    test rather than hang the suite.
    """
    _create_pre_history_trimmed_database(db_connect, uninitialized_db)
    gate = threading.Barrier(2, timeout=30)
    _install(monkeypatch, lambda conn: _GatedConnection(conn, gate))

    failures = _run_concurrently(2, init_db)

    assert not failures, f"a concurrent init_db() raised: {failures}"

    monkeypatch.undo()
    with get_connection() as conn:
        columns = _column_names(conn, "chat_messages")

    assert columns.count("history_trimmed") == 1, columns
    assert set(CHAT_MESSAGES_ADDED_COLUMNS) <= set(columns)
    assert len(columns) == len(set(columns)), "a column was added twice"

    (preserved,) = list_chat_messages(_PRE_010_SESSION_ID, "carla@empresa.com")
    assert preserved.content == "an answer"
    assert preserved.tokens_used == 7
    assert preserved.history_trimmed is None


def test_add_missing_columns_propagates_a_failure_that_is_not_a_duplicate_column(
    uninitialized_db, db_connect, monkeypatch
):
    """AC3's second half. "Column already exists" is one specific condition.

    A locked or unreachable database failing an ALTER must still reach the
    caller: a migration that reports success without having run would hide a
    broken schema behind a healthy-looking boot, which is a worse failure than
    the crash this story removes.
    """
    _create_pre_pii_database(db_connect, uninitialized_db)
    _install(
        monkeypatch, lambda conn: _FailingAlterConnection(conn, "database is locked")
    )

    with pytest.raises(StorageError) as exc_info:
        init_db()

    assert not isinstance(exc_info.value, MissingRelationError)
    assert "locked" in str(exc_info.value)


def test_add_missing_columns_propagates_a_duplicate_naming_a_different_column(
    uninitialized_db, db_connect, monkeypatch
):
    """The predicate checks the column name, not merely the phrase.

    A duplicate reported for a column we did not ask for means the statement
    that failed was not the one we think it was. That is why
    `_is_duplicate_column()` takes `name` at all, and this is the test that
    keeps it from decaying into a substring match on "duplicate column name".
    """
    _create_pre_pii_database(db_connect, uninitialized_db)
    _install(
        monkeypatch,
        lambda conn: _FailingAlterConnection(
            conn, "duplicate column name: some_other_column"
        ),
    )

    with pytest.raises(StorageError) as exc_info:
        init_db()

    assert "some_other_column" in str(exc_info.value)


def test_concurrent_init_db_on_an_empty_database_converges(database_url):
    """AC1: N instances booting together on an empty database all return.

    Honest about what it proves, and measured rather than guessed: run against
    the pre-STORY-007 `_add_missing_columns()` this test still passes. On an
    *empty* database `CREATE TABLE IF NOT EXISTS` builds the current schema
    outright, so no ALTER is ever needed and there is no race to lose. It is
    therefore realism, not evidence -- which is the standard AC7 sets. The
    deterministic proof is
    `test_add_missing_columns_treats_an_existing_column_as_success` and
    `test_two_init_db_calls_interleaved_between_read_and_alter_both_succeed`
    above. This one is here because "the whole of init_db(), under real
    concurrency, end to end" is a different claim from either of those, and it
    is the claim the PRD's Risk 3 mitigation names.
    """
    failures = _run_concurrently(8, init_db)

    assert not failures, f"a concurrent init_db() raised: {failures}"

    with get_connection() as conn:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]
        users = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='users'"
        ).fetchone()
        index = conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='index' AND name='idx_users_token_hash'"
        ).fetchone()

    assert set(AUDIT_LOGS_ADDED_COLUMNS) <= set(columns)
    assert len(columns) == len(set(columns)), "a column was added twice"
    assert users is not None
    assert index is not None


def test_concurrent_init_db_on_a_partially_migrated_database_converges(
    uninitialized_db, db_connect
):
    """AC2: the same, against a table missing a subset of the added columns.

    The pre-PII fixture is the case with real migration work in it -- five
    ALTERs that must each run exactly once across eight instances -- and the
    surviving row is what keeps "additive only" honest under concurrency.

    Same caveat as the test above: realism, not deterministic evidence.
    """
    _create_pre_pii_database(db_connect, uninitialized_db)

    failures = _run_concurrently(8, init_db)

    assert not failures, f"a concurrent init_db() raised: {failures}"

    with get_connection() as conn:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]

    assert set(AUDIT_LOGS_ADDED_COLUMNS) <= set(columns)
    assert len(columns) == len(set(columns)), "a column was added twice"
    assert count_audit_logs() == 1
    preserved = get_audit_log(1)
    assert preserved.user_id == "juan@empresa.com"
    assert preserved.pii_detected_input is False


# --------------------------------------------------------------------------
# STORY-008 -- the startup guard: fail fast, legibly, and without the token.
# --------------------------------------------------------------------------

#: A closed port on loopback. No DNS lookup and no route to wait on -- the
#: connection is refused immediately, which is the unreachable case the guard is
#: written against, at the lowest wall-clock cost available.
_UNREACHABLE_URL = "http://127.0.0.1:1"

#: Stands in for a real credential the way `tests/test_config.py`'s sentinel
#: does. If it ever reaches a failure message, PRD Section 9 has been broken.
_TOKEN_SENTINEL = "s3cret-turso-token-value"

#: The unreachable message the driver actually produces, recorded verbatim by
#: STORY-006 (report, error-surface table). Note the absent `code:` field, which
#: is why the classifier reads message text and not a code.
_REAL_UNREACHABLE_TEXT = (
    "Hrana: `http error: error sending request for url "
    "(http://127.0.0.1:1/v2/pipeline): client error (Connect): "
    "tcp connect error: Connection refused (os error 111)`"
)


@pytest.fixture
def _restore_shared_client():
    """Drops the process-wide client after a test repoints DATABASE_URL.

    `_shared_client()` keys on `(URL, token)` and rebuilds when either changes,
    so this is belt and braces -- but a test that deliberately points the module
    at a dead endpoint is the last place to rely on a cache invalidating itself.
    """
    yield
    database._client = None
    database._client_key = None


@pytest.mark.parametrize(
    "url, must_not_contain",
    [
        (f"libsql://db-org.turso.io?authToken={_TOKEN_SENTINEL}", _TOKEN_SENTINEL),
        ("https://user:pw@db-org.turso.io/some/path", "pw"),
        ("http://127.0.0.1:8080", "@"),
    ],
)
def test_safe_endpoint_drops_query_userinfo_and_path(url, must_not_contain):
    """AC3, structurally: the only part of DATABASE_URL a message may quote."""
    safe = database._safe_endpoint(url)

    assert must_not_contain not in safe
    assert "?" not in safe and "@" not in safe
    assert "db-org.turso.io" in safe or "127.0.0.1" in safe


def test_safe_endpoint_keeps_the_port_so_the_message_identifies_the_database():
    """AC1 wants the endpoint named. A scheme alone would not tell two apart."""
    assert database._safe_endpoint("http://127.0.0.1:8080") == "http://127.0.0.1:8080"


def test_safe_endpoint_degrades_rather_than_echoing_an_unparseable_url():
    assert "not a url at all" not in database._safe_endpoint("not a url at all")


def test_redacted_removes_a_token_carried_in_driver_text(monkeypatch):
    """Both forms: the query-string parameter and the configured value itself."""
    monkeypatch.setattr(settings, "TURSO_AUTH_TOKEN", _TOKEN_SENTINEL)
    message = (
        f"Hrana: `http error: url (libsql://db.turso.io?authToken={_TOKEN_SENTINEL}) "
        f"rejected the credential {_TOKEN_SENTINEL}`"
    )

    scrubbed = database._redacted(message)

    assert _TOKEN_SENTINEL not in scrubbed
    assert "authToken=***" in scrubbed


@pytest.mark.parametrize(
    "marker",
    ["401", "Unauthorized", "authentication failed", "invalid token", "expired token"],
)
def test_classify_names_the_token_setting_for_an_auth_failure(marker):
    """AC2: an operator sent to the credential, not to the network."""
    error = database._classify_startup_failure(
        ValueError(f"Hrana: `api error: {marker}`"), "libsql://db-org.turso.io"
    )

    assert isinstance(error, DatabaseAuthError)
    assert "TURSO_AUTH_TOKEN" in str(error)
    assert error.endpoint == "libsql://db-org.turso.io"


@pytest.mark.parametrize(
    "message",
    [_REAL_UNREACHABLE_TEXT, "Hrana: `something nobody has seen before`"],
)
def test_classify_falls_back_to_unreachable(message):
    """The real driver text, and an unrecognized failure.

    The fallback direction is the assertion: an unclassifiable failure must not
    accuse a credential that may be perfectly good.
    """
    error = database._classify_startup_failure(ValueError(message), "http://127.0.0.1:1")

    assert isinstance(error, DatabaseUnreachableError)
    assert "DATABASE_URL" in str(error)
    assert "http://127.0.0.1:1" in str(error)


@pytest.mark.parametrize("marker", ["401 Unauthorized", "Connection refused"])
def test_no_guard_message_ever_echoes_the_token(marker, monkeypatch):
    """AC3 on both branches, with the token in all three places it can hide: the
    setting, the URL the driver quotes back, and the driver's own text."""
    monkeypatch.setattr(settings, "TURSO_AUTH_TOKEN", _TOKEN_SENTINEL)
    url = f"libsql://db-org.turso.io?authToken={_TOKEN_SENTINEL}"
    driver_text = f"Hrana: `http error: url ({url}) {marker} for {_TOKEN_SENTINEL}`"

    error = database._classify_startup_failure(
        ValueError(driver_text), database._safe_endpoint(url)
    )

    assert _TOKEN_SENTINEL not in str(error)
    assert _TOKEN_SENTINEL not in error.endpoint


def test_init_db_fails_fast_against_an_unreachable_endpoint(
    monkeypatch, _restore_shared_client
):
    """AC1: the boot path raises rather than returning and failing later.

    `http://` passes STORY-005's validator (it is the local-dev scheme), so what
    fails here is this story's guard and not the configuration check -- the
    exception type is the proof.
    """
    monkeypatch.setattr(settings, "DATABASE_URL", _UNREACHABLE_URL)
    database._client = None
    database._client_key = None

    with pytest.raises(DatabaseUnreachableError) as exc_info:
        init_db()

    assert "DATABASE_URL" in str(exc_info.value)
    assert "127.0.0.1:1" in str(exc_info.value)


def test_guard_issues_exactly_one_extra_statement(temp_db, monkeypatch):
    """AC5: one round trip, not a handshake-plus-retry loop.

    Same recording-proxy idiom as
    `test_init_db_issues_no_alter_when_schema_is_current`.
    """
    statements: list[str] = []
    real_get_connection = database.get_connection

    class _RecordingConnection:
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

    monkeypatch.setattr(
        database,
        "get_connection",
        lambda: _RecordingConnection(real_get_connection()),
    )

    check_database_reachable()

    assert statements == ["SELECT 1"]


def test_guard_does_not_run_outside_init_db(temp_db, monkeypatch):
    """AC7: startup, not liveness.

    After a successful start the guard must never fire again -- if a later
    version wired a reachability check into the operational path, this booby
    trap would spring on the first ordinary write or read.
    """

    def _explode() -> None:
        raise AssertionError("the guard re-fired outside init_db()")

    monkeypatch.setattr(database, "check_database_reachable", _explode)

    insert_audit_log(
        AuditLog(
            timestamp="2026-09-01T10:00:00Z",
            user_id="ana@empresa.com",
            prompt_hash="abc123",
            prompt_preview="hola",
            model_used="gpt-4",
        )
    )

    assert count_audit_logs() == 1


def test_bootstrap_disabled_skips_the_guard_and_the_schema(
    monkeypatch, _restore_shared_client
):
    """The Docker builder stage's case: import the app with no database at all.

    PRD Section 11 requires the build to succeed without a reachable database,
    and `reflex export` imports `chat_ui.chat_ui`, which calls `init_db()`.
    """
    monkeypatch.setattr(settings, "DATABASE_URL", _UNREACHABLE_URL)
    monkeypatch.setattr(settings, "DB_BOOTSTRAP_ENABLED", False)
    database._client = None
    database._client_key = None

    init_db()  # must not raise, and must not have reached the network


# ---------------------------------------------------------------------------
# PRD-020 STORY-006: five provider columns on audit_logs (D13).
# ---------------------------------------------------------------------------

#: name -> DDL, in the order the mapping ALTERs and the CREATE declares. A
#: literal, not read from AUDIT_LOGS_ADDED_COLUMNS: it is what that is checked
#: against.
_PRD020_COLUMNS = {
    "provider": "TEXT",
    "upstream_model": "TEXT",
    "provider_trust": "TEXT",
    "pii_input_relaxed": "INTEGER NOT NULL DEFAULT 0",
    "usage_estimated": "INTEGER NOT NULL DEFAULT 0",
}
_PRD020_FLAGS = ("pii_input_relaxed", "usage_estimated")
_PRD020_ROW_A = {
    "provider": "openrouter",
    "upstream_model": "anthropic/claude-3.5-sonnet",
    "provider_trust": "external",
    "pii_input_relaxed": False,
    "usage_estimated": True,
}
_PRD020_ROW_B = {
    "provider": "lmstudio",
    "upstream_model": "bonsai-27b",
    "provider_trust": "local",
    "pii_input_relaxed": True,
    "usage_estimated": False,
}
_PRD020_DEFAULTS = {
    "provider": None,
    "upstream_model": None,
    "provider_trust": None,
    "pii_input_relaxed": False,
    "usage_estimated": False,
}


def _prd020_fields(entry: AuditLog) -> dict:
    return {name: getattr(entry, name) for name in _PRD020_COLUMNS}


@pytest.mark.parametrize(("name", "ddl"), list(_PRD020_COLUMNS.items()), ids=list(_PRD020_COLUMNS))
def test_audit_logs_declares_each_prd020_column_in_both_places(name, ddl):
    """AC 1: the mapping converges an old database, the CREATE builds a fresh
    one, and each column is in both with the same declaration."""
    assert AUDIT_LOGS_ADDED_COLUMNS[name] == ddl
    assert f"{name} {ddl}" in CREATE_AUDIT_LOGS_TABLE


def test_the_prd020_columns_are_declared_last_and_in_order():
    # PRD-021 STORY-009 (F7): four columns now follow PRD-020's five, so the
    # PRD-020 block is the five just before the last four.
    # PRD-022 STORY-003 (D10): seven more follow those four, so [-9:-4] ->
    # [-16:-11].
    # PRD-024 STORY-004 (D4): three semantic_* columns follow, [-16:-11] ->
    # [-19:-14].
    # PRD-025 STORY-003: five columns appended, [-19:-14] -> [-24:-19].
    assert list(AUDIT_LOGS_ADDED_COLUMNS)[-24:-19] == list(_PRD020_COLUMNS)
    assert _declared_columns(CREATE_AUDIT_LOGS_TABLE)[-24:-19] == list(_PRD020_COLUMNS)


@pytest.mark.parametrize("name", list(_PRD020_COLUMNS))
def test_init_db_creates_each_prd020_column_with_its_shape(temp_db, name):
    with get_connection() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(audit_logs)")}

    assert info[name]["type"] == _PRD020_COLUMNS[name].split()[0]
    if name in _PRD020_FLAGS:
        assert info[name]["notnull"] == 1
        assert str(info[name]["dflt_value"]) == "0"
    else:
        assert info[name]["notnull"] == 0
        assert info[name]["dflt_value"] is None


def test_init_db_converges_an_older_database_to_the_prd020_columns(
    uninitialized_db, db_connect, monkeypatch
):
    """AC 1, old-DB half: the five are ALTERed in once, the seeded row reads
    NULL/NULL/NULL/0/0 with no UPDATE issued, and a second boot is a no-op."""
    _create_pre_prd015_database(db_connect, uninitialized_db)
    statements = _count_statements(monkeypatch)

    init_db()

    # PRD-021 STORY-009 (F7): the four delivery ALTERs now follow PRD-020's five.
    # PRD-022 STORY-003 (D10): seven ALTERs follow the four, so [-9:-4] -> [-16:-11].
    # PRD-024 STORY-004 (D4): three semantic_* ALTERs follow, [-16:-11] -> [-19:-14].
    # PRD-025 STORY-003: five ALTERs follow, [-19:-14] -> [-24:-19].
    assert [s for s in statements if "ADD COLUMN" in s.upper()][-24:-19] == [
        f"ALTER TABLE audit_logs ADD COLUMN {name} {ddl}"
        for name, ddl in _PRD020_COLUMNS.items()
    ]
    # PRD-024 STORY-005 (D5): init_db ends with the dedup_embeddings retention
    # DELETE (purge or sweep); it is not a backfill, so it is exempt here.
    assert not any(
        s.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
        and not s.lstrip().upper().startswith("DELETE FROM DEDUP_EMBEDDINGS")
        for s in statements
    ), statements

    statements.clear()
    init_db()
    assert statements, "the proxy captured nothing -- the patch did not take"
    assert not any("ALTER" in s.upper() for s in statements), statements

    with get_connection() as conn:
        raw = conn.execute(
            f"SELECT {', '.join(_PRD020_COLUMNS)} FROM audit_logs ORDER BY id"
        ).fetchall()
    assert len(raw) == 1
    assert tuple(raw[0][name] for name in _PRD020_COLUMNS) == (None, None, None, 0, 0)
    assert _prd020_fields(get_audit_log(1)) == _PRD020_DEFAULTS


def test_prd020_fields_round_trip_on_both_read_shapes(temp_db):
    """AC 2 and 3: two rows with a different value in every field and opposite
    flags, plus a default row, through `SELECT *` (get/list) and through the
    hand-written `_SUMMARY_SQL` json_object (raw keys, then summary_snapshot)."""
    ids = [
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-11-18T09:{minute}:00Z",
                user_id="ana@empresa.com",
                prompt_hash=f"h{minute}",
                **fields,
            )
        )
        for minute, fields in (("05", _PRD020_ROW_A), ("10", _PRD020_ROW_B), ("15", {}))
    ]

    assert [_prd020_fields(get_audit_log(i)) for i in ids] == [
        _PRD020_ROW_A,
        _PRD020_ROW_B,
        _PRD020_DEFAULTS,
    ]
    with get_connection() as conn:
        stored = conn.execute(
            "SELECT pii_input_relaxed, usage_estimated FROM audit_logs ORDER BY id"
        ).fetchall()
        raw = conn.execute(database._SUMMARY_SQL, (100, 5, 5, 5, 5)).fetchone()  # PRD-022 STORY-015: fifth `?`
    assert [(r["pii_input_relaxed"], r["usage_estimated"]) for r in stored] == [
        (0, 1), (1, 0), (0, 0),
    ]
    entries = {entry["id"]: entry for entry in json.loads(raw["rows"])}
    assert all(set(_PRD020_COLUMNS) <= set(entry) for entry in entries.values())
    assert [(entries[i]["pii_input_relaxed"], entries[i]["usage_estimated"]) for i in ids] == [
        (0, 1), (1, 0), (0, 0),
    ]

    snapshot = summary_snapshot()
    assert snapshot.errors == {}
    assert snapshot.rows == list_audit_logs()
    by_id = {row.id: row for row in snapshot.rows}
    for i in ids:
        assert by_id[i] == get_audit_log(i)
        assert type(by_id[i].pii_input_relaxed) is bool
        assert type(by_id[i].usage_estimated) is bool
    # A miscount in insert_audit_log's hand-counted lists shifts a neighbour.
    assert get_audit_log(ids[0]).prompt_hash == "h05"
    assert get_audit_log(ids[0]).write_id is None

# ---------------------------------------------------------------------------
# PRD-021 STORY-009: four delivery columns on audit_logs (F7, D14, D17).
# ---------------------------------------------------------------------------

#: name -> DDL, in the order the mapping ALTERs and the CREATE declares. A
#: literal, like _PRD020_COLUMNS: it is what AUDIT_LOGS_ADDED_COLUMNS is
#: checked against.
_PRD021_COLUMNS = {
    "streamed_realtime": "INTEGER NOT NULL DEFAULT 0",
    "reasoning_shown": "INTEGER NOT NULL DEFAULT 0",
    "stream_redaction_divergence": "INTEGER NOT NULL DEFAULT 0",
    "completion_id": "TEXT",
}
_PRD021_FLAGS = ("streamed_realtime", "reasoning_shown", "stream_redaction_divergence")
_PRD021_ROW_A = {
    "streamed_realtime": True,
    "reasoning_shown": False,
    "stream_redaction_divergence": True,
    "completion_id": "chatcmpl-harness-rt-aaa",
}
_PRD021_ROW_B = {
    "streamed_realtime": False,
    "reasoning_shown": True,
    "stream_redaction_divergence": False,
    "completion_id": "chatcmpl-harness-rt-bbb",
}
_PRD021_DEFAULTS = {
    "streamed_realtime": False,
    "reasoning_shown": False,
    "stream_redaction_divergence": False,
    "completion_id": None,
}


def _prd021_fields(entry: AuditLog) -> dict:
    return {name: getattr(entry, name) for name in _PRD021_COLUMNS}


@pytest.mark.parametrize(("name", "ddl"), list(_PRD021_COLUMNS.items()), ids=list(_PRD021_COLUMNS))
def test_audit_logs_declares_each_prd021_column_in_both_places(name, ddl):
    """AC 1: the mapping converges an old database, the CREATE builds a fresh
    one, and each column is in both with the same declaration."""
    assert AUDIT_LOGS_ADDED_COLUMNS[name] == ddl
    assert f"{name} {ddl}" in CREATE_AUDIT_LOGS_TABLE


def test_the_prd021_columns_are_declared_last_and_in_order():
    """AC 1: after PRD-020's five (provider ... usage_estimated), in both lists."""
    # PRD-022 STORY-003 (D10) appends seven columns after these four, so the
    # positional anchors move by seven: the same order claim, re-anchored
    # ([-4:] -> [-11:-7], [-5] -> [-12]). PRD-022's own block checks the tail.
    # PRD-024 STORY-004 (D4): three semantic_* columns follow PRD-022's seven,
    # so [-11:-7] -> [-14:-10] and [-12] -> [-15].
    # PRD-025 STORY-003: five columns appended, [-14:-10] -> [-19:-15], [-15] -> [-20].
    assert list(AUDIT_LOGS_ADDED_COLUMNS)[-19:-15] == list(_PRD021_COLUMNS)
    assert _declared_columns(CREATE_AUDIT_LOGS_TABLE)[-19:-15] == list(_PRD021_COLUMNS)
    assert list(AUDIT_LOGS_ADDED_COLUMNS)[-20] == "usage_estimated"


@pytest.mark.parametrize("name", list(_PRD021_COLUMNS))
def test_init_db_creates_each_prd021_column_with_its_shape(temp_db, name):
    with get_connection() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(audit_logs)")}

    assert info[name]["type"] == _PRD021_COLUMNS[name].split()[0]
    if name in _PRD021_FLAGS:
        assert info[name]["notnull"] == 1
        assert str(info[name]["dflt_value"]) == "0"
    else:
        assert info[name]["notnull"] == 0
        assert info[name]["dflt_value"] is None


def test_init_db_converges_an_older_database_to_the_prd021_columns(
    uninitialized_db, db_connect, monkeypatch
):
    """AC 2: an older database gets exactly the four ALTERed in (after PRD-020's
    five), the seeded row reads 0/0/0/NULL with no UPDATE issued, and a second
    boot is a no-op."""
    _create_pre_prd015_database(db_connect, uninitialized_db)
    statements = _count_statements(monkeypatch)

    init_db()

    # PRD-022 STORY-003 (D10): seven ALTERs follow these four; [-4:] -> [-11:-7].
    # PRD-024 STORY-004 (D4): three semantic_* ALTERs follow, [-11:-7] -> [-14:-10].
    # PRD-025 STORY-003: five ALTERs follow, [-14:-10] -> [-19:-15].
    assert [s for s in statements if "ADD COLUMN" in s.upper()][-19:-15] == [
        f"ALTER TABLE audit_logs ADD COLUMN {name} {ddl}"
        for name, ddl in _PRD021_COLUMNS.items()
    ]
    # PRD-024 STORY-005 (D5): init_db ends with the dedup_embeddings retention
    # DELETE (purge or sweep); it is not a backfill, so it is exempt here.
    assert not any(
        s.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
        and not s.lstrip().upper().startswith("DELETE FROM DEDUP_EMBEDDINGS")
        for s in statements
    ), statements

    statements.clear()
    init_db()
    assert statements, "the proxy captured nothing -- the patch did not take"
    assert not any("ALTER" in s.upper() for s in statements), statements

    with get_connection() as conn:
        raw = conn.execute(
            f"SELECT {', '.join(_PRD021_COLUMNS)} FROM audit_logs ORDER BY id"
        ).fetchall()
    assert len(raw) == 1
    assert tuple(raw[0][name] for name in _PRD021_COLUMNS) == (0, 0, 0, None)
    assert _prd021_fields(get_audit_log(1)) == _PRD021_DEFAULTS


def test_a_fresh_database_has_the_prd021_columns_without_any_alter(
    uninitialized_db, monkeypatch
):
    """AC 2: the CREATE declares them, so a new database issues no ALTER."""
    statements = _count_statements(monkeypatch)

    init_db()

    assert not any("ADD COLUMN" in s.upper() for s in statements), statements
    with get_connection() as conn:
        names = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]
    assert set(_PRD021_COLUMNS) <= set(names)


def test_prd021_fields_round_trip_on_both_read_shapes(temp_db):
    """AC 2 and 3: two rows with opposite flags and a different id, plus a
    default row, through `SELECT *` (get/list) and through the hand-written
    `_SUMMARY_SQL` json_object (raw keys, then summary_snapshot)."""
    ids = [
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-11-18T09:{minute}:00Z",
                user_id="ana@empresa.com",
                prompt_hash=f"h{minute}",
                **fields,
            )
        )
        for minute, fields in (("05", _PRD021_ROW_A), ("10", _PRD021_ROW_B), ("15", {}))
    ]

    assert [_prd021_fields(get_audit_log(i)) for i in ids] == [
        _PRD021_ROW_A,
        _PRD021_ROW_B,
        _PRD021_DEFAULTS,
    ]
    names = ", ".join(_PRD021_COLUMNS)
    with get_connection() as conn:
        stored = conn.execute(f"SELECT {names} FROM audit_logs ORDER BY id").fetchall()
        raw = conn.execute(database._SUMMARY_SQL, (100, 5, 5, 5, 5)).fetchone()  # PRD-022 STORY-015: fifth `?`
    assert [tuple(r[n] for n in _PRD021_COLUMNS) for r in stored] == [
        (1, 0, 1, "chatcmpl-harness-rt-aaa"),
        (0, 1, 0, "chatcmpl-harness-rt-bbb"),
        (0, 0, 0, None),
    ]
    entries = {entry["id"]: entry for entry in json.loads(raw["rows"])}
    assert all(set(_PRD021_COLUMNS) <= set(entry) for entry in entries.values())
    assert [entries[i]["completion_id"] for i in ids] == [
        "chatcmpl-harness-rt-aaa", "chatcmpl-harness-rt-bbb", None,
    ]

    snapshot = summary_snapshot()
    assert snapshot.errors == {}
    assert snapshot.rows == list_audit_logs()
    by_id = {row.id: row for row in snapshot.rows}
    for i in ids:
        assert by_id[i] == get_audit_log(i)
        for name in _PRD021_FLAGS:
            assert type(getattr(by_id[i], name)) is bool
    # A miscount in insert_audit_log's hand-counted lists shifts a neighbour.
    assert get_audit_log(ids[0]).prompt_hash == "h05"
    assert get_audit_log(ids[0]).write_id is None


# ---------------------------------------------------------------------------
# PRD-022 STORY-003: seven request-trail and cache columns on audit_logs
# (F8, D10).
# ---------------------------------------------------------------------------

#: name -> DDL, in the order the mapping ALTERs and the CREATE declares. A
#: literal, like _PRD021_COLUMNS. All nullable, no default clause.
_PRD022_COLUMNS = {
    "request_id": "TEXT",
    "attempt": "INTEGER",
    "route_model": "TEXT",
    "fallback_reason": "TEXT",
    "skipped_providers": "TEXT",
    "cache_read_tokens": "INTEGER",
    "cache_write_tokens": "INTEGER",
}
_PRD022_ROW_A = {
    "request_id": "7b1f0c9e-5a3d-4e21-9c44-0a1b2c3d4e5f",
    "attempt": 1,
    "route_model": "anthropic/claude-sonnet",
    "fallback_reason": "unavailable",
    "skipped_providers": "openrouter,ollama",
    "cache_read_tokens": 128,
    "cache_write_tokens": 64,
}
_PRD022_ROW_B = {
    "request_id": "0d9e8f7a-6b5c-4d3e-8f2a-1b0c9d8e7f6a",
    "attempt": 2,
    "route_model": "free/for-all",
    "fallback_reason": None,
    "skipped_providers": None,
    "cache_read_tokens": 0,
    "cache_write_tokens": None,
}
_PRD022_DEFAULTS = {name: None for name in _PRD022_COLUMNS}


def _prd022_fields(entry: AuditLog) -> dict:
    return {name: getattr(entry, name) for name in _PRD022_COLUMNS}


@pytest.mark.parametrize(("name", "ddl"), list(_PRD022_COLUMNS.items()), ids=list(_PRD022_COLUMNS))
def test_audit_logs_declares_each_prd022_column_in_both_places(name, ddl):
    """AC 1: the mapping converges an old database, the CREATE builds a fresh
    one, and each column is in both with the same declaration."""
    assert AUDIT_LOGS_ADDED_COLUMNS[name] == ddl
    assert f"{name} {ddl}" in CREATE_AUDIT_LOGS_TABLE


def test_the_prd022_columns_are_declared_last_and_in_order():
    """AC 1: after PRD-021's four (streamed_realtime ... completion_id), last
    in both lists and in the dataclass (before `id`)."""
    # PRD-024 STORY-004 (D4): three semantic_* columns follow PRD-022's seven,
    # so the PRD-022 block is [-10:-3] ([-7:] -> [-10:-3], [-8] -> [-11]).
    # PRD-025 STORY-003: five columns appended, [-10:-3] -> [-15:-8], [-11] -> [-16].
    assert list(AUDIT_LOGS_ADDED_COLUMNS)[-15:-8] == list(_PRD022_COLUMNS)
    assert _declared_columns(CREATE_AUDIT_LOGS_TABLE)[-15:-8] == list(_PRD022_COLUMNS)
    assert list(AUDIT_LOGS_ADDED_COLUMNS)[-16] == "completion_id"
    names = [field.name for field in dataclasses.fields(AuditLog)]
    assert names[-16:] == [
        *_PRD022_COLUMNS, "semantic_outcome", "semantic_match_id",
        "semantic_similarity",
        # PRD-025 STORY-003: five more before id.
        "stream_state", "released_at", "stream_owner", "reasoning_hash", "reasoning_chars",
        "id",
    ]


@pytest.mark.parametrize("name", list(_PRD022_COLUMNS))
def test_init_db_creates_each_prd022_column_with_its_shape(temp_db, name):
    with get_connection() as conn:
        info = {row["name"]: row for row in conn.execute("PRAGMA table_info(audit_logs)")}

    assert info[name]["type"] == _PRD022_COLUMNS[name]
    assert info[name]["notnull"] == 0
    assert info[name]["dflt_value"] is None


def test_init_db_converges_an_older_database_to_the_prd022_columns(
    uninitialized_db, db_connect, monkeypatch
):
    """AC 1: an older database gets exactly the seven ALTERed in (after
    PRD-021's four), the seeded row reads all NULL with no UPDATE issued, and a
    second boot is a no-op."""
    _create_pre_prd015_database(db_connect, uninitialized_db)
    statements = _count_statements(monkeypatch)

    init_db()

    # PRD-024 STORY-004 (D4): three semantic_* ALTERs follow, [-7:] -> [-10:-3].
    # PRD-025 STORY-003: five ALTERs follow, [-10:-3] -> [-15:-8].
    assert [s for s in statements if "ADD COLUMN" in s.upper()][-15:-8] == [
        f"ALTER TABLE audit_logs ADD COLUMN {name} {ddl}"
        for name, ddl in _PRD022_COLUMNS.items()
    ]
    # PRD-024 STORY-005 (D5): init_db ends with the dedup_embeddings retention
    # DELETE (purge or sweep); it is not a backfill, so it is exempt here.
    assert not any(
        s.lstrip().upper().startswith(("UPDATE", "INSERT", "DELETE"))
        and not s.lstrip().upper().startswith("DELETE FROM DEDUP_EMBEDDINGS")
        for s in statements
    ), statements

    statements.clear()
    init_db()
    assert statements, "the proxy captured nothing -- the patch did not take"
    assert not any("ALTER" in s.upper() for s in statements), statements

    with get_connection() as conn:
        raw = conn.execute(
            f"SELECT {', '.join(_PRD022_COLUMNS)} FROM audit_logs ORDER BY id"
        ).fetchall()
    assert len(raw) == 1
    assert tuple(raw[0][name] for name in _PRD022_COLUMNS) == (None,) * 7
    assert _prd022_fields(get_audit_log(1)) == _PRD022_DEFAULTS


def test_a_fresh_database_has_the_prd022_columns_without_any_alter(
    uninitialized_db, monkeypatch
):
    """AC 1: the CREATE declares them, so a new database issues no ALTER."""
    statements = _count_statements(monkeypatch)

    init_db()

    assert not any("ADD COLUMN" in s.upper() for s in statements), statements
    with get_connection() as conn:
        names = [row["name"] for row in conn.execute("PRAGMA table_info(audit_logs)")]
    assert set(_PRD022_COLUMNS) <= set(names)


def test_prd022_fields_round_trip_on_both_read_shapes_and_filter_by_request_id(temp_db):
    """AC 1 and 4: two rows with different values plus a default row, through
    `SELECT *` (get/list) and the hand-written `_SUMMARY_SQL` json_object (raw
    keys, then summary_snapshot); then the exact-match `request_id` filter."""
    ids = [
        insert_audit_log(
            AuditLog(
                timestamp=f"2026-11-20T09:{minute}:00Z",
                user_id="ana@empresa.com",
                prompt_hash=f"h{minute}",
                **fields,
            )
        )
        for minute, fields in (("05", _PRD022_ROW_A), ("10", _PRD022_ROW_B), ("15", {}))
    ]

    assert [_prd022_fields(get_audit_log(i)) for i in ids] == [
        _PRD022_ROW_A,
        _PRD022_ROW_B,
        _PRD022_DEFAULTS,
    ]
    with get_connection() as conn:
        raw = conn.execute(database._SUMMARY_SQL, (100, 5, 5, 5, 5)).fetchone()  # PRD-022 STORY-015: fifth `?`
    entries = {entry["id"]: entry for entry in json.loads(raw["rows"])}
    assert all(set(_PRD022_COLUMNS) <= set(entry) for entry in entries.values())
    assert [entries[i]["request_id"] for i in ids] == [
        _PRD022_ROW_A["request_id"], _PRD022_ROW_B["request_id"], None,
    ]

    snapshot = summary_snapshot()
    assert snapshot.errors == {}
    assert snapshot.rows == list_audit_logs()
    for i in ids:
        assert {r.id: r for r in snapshot.rows}[i] == get_audit_log(i)
    # A miscount in insert_audit_log's hand-counted lists shifts a neighbour.
    assert get_audit_log(ids[0]).prompt_hash == "h05"

    # The filter: exact, bound, combinable with the others.
    only_a = _PRD022_ROW_A["request_id"]
    assert count_audit_logs(request_id=only_a) == 1
    assert [r.id for r in list_audit_logs(request_id=only_a)] == [ids[0]]
    assert count_audit_logs(request_id=only_a[:8]) == 0
    assert count_audit_logs(request_id="%") == 0
    assert count_audit_logs(user_id="nobody@empresa.com", request_id=only_a) == 0
    assert count_audit_logs() == 3
