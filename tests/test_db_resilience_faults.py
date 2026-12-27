"""PRD-018 STORY-003 (D1, D3, D18): the retry boundary against the real driver.

`tests/test_db_resilience_retry.py` proves the rules with fake connections. These tests
prove them where the failure modes are real: `FaultScript` (`tests/db_faults.py`)
wraps the pool's connections over PRD-014's recorder, so a real server executes
whatever the proxy forwards, and the assertions read the rows it holds.

Every test requests `faulty_db`, so it is a `db` test by fixture closure and needs
no `_DB_NODEIDS` entry.

Which fault models which case is in `tests/db_faults.py`. The one to keep in mind:
nothing is durable before the COMMIT, so a response lost on `execute` is undone, and
only a forwarded `commit` whose response is replaced by an error models "the effect
landed".
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import logging

import pytest

from app.db import database
from app.db.database import (
    admit_usage,
    create_chat_session,
    find_user_by_token_hash,
    get_chat_session,
    get_connection,
    get_user,
    init_db,
    insert_action_decisions,
    insert_user,
    touch_chat_session,
)
from app.db.errors import StorageError
from app.db.models import ActionDecisionRow, User
from tests.db_faults import (
    ADMIN_SHUTDOWN,
    CONNECT_REFUSED,
    CONNECTION_LOST,
    DEADLOCK,
    NO_ANSWER,
    Fault,
)

_LOG = "app.db.database"
_BEFORE_FORWARD = [
    pytest.param(CONNECTION_LOST, id="connection_lost"),
    pytest.param(ADMIN_SHUTDOWN, id="admin_shutdown"),
    pytest.param(NO_ANSWER, id="no_answer"),
    pytest.param(DEADLOCK, id="deadlock"),
]
_TOKEN_HASH = "hash-secret-dana"


def _retry_records(caplog):
    return [r for r in caplog.records if r.name == _LOG]


def _usage_row(user_id):
    with get_connection() as conn:
        return conn.execute(
            "SELECT * FROM usage_daily WHERE user_id = %s", (user_id,)
        ).fetchone()


def _seed_user():
    insert_user(User(user_id="dana", role="user", token_hash=_TOKEN_HASH))


def _decision(tool_call_id):
    return ActionDecisionRow(
        timestamp="2026-11-17T10:00:00Z",
        audit_id=None,
        session_id=None,
        user_id="dana",
        role="user",
        tool_call_id=tool_call_id,
        tool_name="read_file",
        operation_kind="read",
        target_preview=None,
        arguments_hash="h",
        arguments_preview=None,
        decision="allow",
        rule="r",
        reason="why",
        granted_by=None,
        classifications="[]",
        policy_digest="d",
    )


# --- AC 4: a before-forward failure returns the fault-free result -------------


@pytest.mark.parametrize("text", _BEFORE_FORWARD)
def test_a_read_survives_a_failure_before_the_statement_runs(faulty_db, text):
    _seed_user()
    expected = get_user("dana")
    connects = faulty_db.connects
    prefix = "SELECT * FROM USERS WHERE TOKEN_HASH"
    baseline = faulty_db.forwarded(prefix)
    faulty_db.add(Fault(text, sql=prefix))

    assert find_user_by_token_hash(_TOKEN_HASH) == expected

    assert faulty_db.forwarded(prefix) - baseline == 1  # only the retry reached the server
    assert faulty_db.connects == connects + (text is not DEADLOCK)  # a new one if it was lost


@pytest.mark.parametrize("text", _BEFORE_FORWARD)
def test_an_idempotent_update_survives_a_failure_before_the_statement_runs(
    faulty_db, text
):
    _seed_user()
    session_id = create_chat_session("dana", "hello")
    with get_connection() as conn:
        conn.execute(
            "UPDATE chat_sessions SET updated_at = %s WHERE session_id = %s",
            ("2000-01-01T00:00:00Z", session_id),
        )
    faulty_db.add(Fault(text, sql="UPDATE CHAT_SESSIONS SET UPDATED_AT"))

    assert touch_chat_session(session_id, "dana") is True

    assert get_chat_session(session_id, "dana").updated_at != "2000-01-01T00:00:00Z"


@pytest.mark.parametrize("text", _BEFORE_FORWARD)
def test_an_idempotent_insert_survives_a_failure_before_the_statement_runs(
    faulty_db, text
):
    _seed_user()
    faulty_db.add(Fault(text, sql="INSERT INTO CHAT_SESSIONS"))

    session_id = create_chat_session("dana", "hello")

    with get_connection() as conn:
        rows = conn.execute("SELECT session_id, user_id FROM chat_sessions").fetchall()
    assert [(r["session_id"], r["user_id"]) for r in rows] == [(session_id, "dana")]


@pytest.mark.parametrize("text", _BEFORE_FORWARD)
def test_a_non_idempotent_write_survives_a_failure_before_the_statement_runs(
    faulty_db, text
):
    clean = admit_usage("u-clean")
    faulty_db.add(Fault(text, sql="INSERT INTO USAGE_DAILY"))

    admitted = admit_usage("u-fault")

    assert (admitted.day, admitted.window_requests, admitted.tokens_today) == (
        clean.day,
        clean.window_requests,
        clean.tokens_today,
    )
    assert _usage_row("u-fault")["requests"] == 1  # counted once, not twice
    assert _usage_row("u-clean")["requests"] == 1


def test_a_connection_refused_is_retried_even_for_a_counter(faulty_db):
    database._renew_pool()
    faulty_db.add(Fault(CONNECT_REFUSED, op="connect"))

    admit_usage("u-connect")

    assert _usage_row("u-connect")["requests"] == 1


def test_a_connection_lost_on_commit_leaves_a_counter_unreplayed_either_way(faulty_db):
    """Whether the server saw the COMMIT is not knowable, so a counter that did not land
    is refused like one that did. libSQL's text said which it was; PostgreSQL's cannot."""
    faulty_db.add(Fault(CONNECTION_LOST, op="commit"))

    with pytest.raises(StorageError):
        admit_usage("u-commit")

    assert _usage_row("u-commit") is None
    assert faulty_db.forwarded("INSERT INTO USAGE_DAILY") == 1


# --- AC 4: the effect landed and the response was lost -------------------------


def test_a_landed_outcome_unknown_on_a_counter_is_not_replayed(faulty_db, caplog):
    """The commit reached the server; only its answer was lost. `admit_usage` is
    NON_IDEMPOTENT, so it must propagate rather than count the request twice."""
    faulty_db.add(Fault(CONNECTION_LOST, op="commit", when="after"))

    with pytest.raises(StorageError):
        admit_usage("u-landed")

    assert _usage_row("u-landed")["requests"] == 1  # moved by exactly one
    assert faulty_db.forwarded("INSERT INTO USAGE_DAILY") == 1
    assert not [r for r in _retry_records(caplog) if "retry op=" in r.getMessage()]


def test_a_lost_execute_response_inside_a_transaction_lands_nothing(faulty_db):
    """The server rolls back a transaction whose client is gone, so the unit is run
    again and counted once. This is why the landed case above uses `commit`."""
    faulty_db.add(Fault(CONNECTION_LOST, sql="INSERT INTO USAGE_DAILY", when="after"))

    admit_usage("u-lost")

    assert _usage_row("u-lost")["requests"] == 1
    assert faulty_db.forwarded("INSERT INTO USAGE_DAILY") == 2


# --- replay semantics ----------------------------------------------------------


def test_a_replayed_batch_lands_once_with_ids_in_input_order(faulty_db):
    """Row 2 of attempt 1 fails: nothing of that attempt survives and `ids` starts
    over, so the caller gets exactly three ids, matching exactly three rows."""
    rows = [_decision("call-1"), _decision("call-2"), _decision("call-3")]
    faulty_db.add(Fault(CONNECTION_LOST, sql="INSERT INTO ACTION_DECISIONS", nth=2))

    ids = insert_action_decisions(rows)

    with get_connection() as conn:
        stored = conn.execute(
            "SELECT id, tool_call_id FROM action_decisions ORDER BY id"
        ).fetchall()
    assert [r["tool_call_id"] for r in stored] == ["call-1", "call-2", "call-3"]
    assert ids == [r["id"] for r in stored]


def test_a_session_created_by_a_lost_commit_is_returned_not_raised(faulty_db):
    """PRD 6.3 row 11 against the real constraint: the retry re-sends the same
    id, the server says it exists, and that means the first attempt landed."""
    _seed_user()
    faulty_db.add(Fault(CONNECTION_LOST, op="commit", when="after"))

    session_id = create_chat_session("dana", "hello")

    with get_connection() as conn:
        rows = conn.execute("SELECT session_id, user_id FROM chat_sessions").fetchall()
    assert [(r["session_id"], r["user_id"]) for r in rows] == [(session_id, "dana")]


# --- AC 5: logs and the boot path ------------------------------------------------


def test_one_retry_is_one_info_line_without_sql_or_secrets(faulty_db, caplog):
    caplog.set_level(logging.INFO, logger=_LOG)
    _seed_user()
    faulty_db.add(Fault(CONNECTION_LOST, sql="SELECT * FROM USERS WHERE TOKEN_HASH"))

    find_user_by_token_hash(_TOKEN_HASH)

    records = _retry_records(caplog)
    assert [r.levelno for r in records] == [logging.INFO]
    assert records[0].getMessage().startswith(
        "retry op=find_user_by_token_hash class=dead_stream attempt=1 detail="
    )
    text = "\n".join(r.getMessage() for r in records)
    assert "SELECT" not in text and "usage_daily" not in text
    assert _TOKEN_HASH not in text


def test_an_exhausted_budget_is_two_info_lines_and_one_warning(faulty_db, caplog):
    caplog.set_level(logging.INFO, logger=_LOG)
    _seed_user()
    faulty_db.add(
        Fault(CONNECTION_LOST, sql="SELECT * FROM USERS WHERE TOKEN_HASH", times=3)
    )

    with pytest.raises(StorageError):
        find_user_by_token_hash(_TOKEN_HASH)

    records = _retry_records(caplog)
    assert [r.levelno for r in records] == [logging.INFO, logging.INFO, logging.WARNING]
    assert "reason=max_attempts" in records[2].getMessage()
    assert _TOKEN_HASH not in "\n".join(r.getMessage() for r in records)


def test_init_db_still_fails_fast_with_no_retry(faulty_db, caplog):
    """D17: the boot path never meets `_unit_of_work`."""
    caplog.set_level(logging.INFO, logger=_LOG)
    with get_connection() as conn:
        conn.execute("DROP TABLE audit_logs")
    prefix = "CREATE TABLE IF NOT EXISTS AUDIT_LOGS"
    faulty_db.add(Fault(CONNECTION_LOST, sql=prefix, times=5))

    with pytest.raises(StorageError):
        init_db()

    assert len([c for c in faulty_db.calls if c[1].startswith(prefix)]) == 1
    assert _retry_records(caplog) == []
