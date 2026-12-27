"""PRD-018 STORY-002 (D2, Section 6.2): the failure classifier, for PostgreSQL.

Covers `database._classify(exc, phase)`, the closed `FailureClass` / `Phase`
vocabularies, and what `_Connection` does with a failure: the type and text callers see,
what never reaches them, and what happens to the connection and the transaction.

Every test here is non-`db`: `tests/db_fakes.py` stands in for the server. The same
failures from a real one are in `tests/test_db.py`.
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import traceback
import typing

import psycopg
import pytest
from psycopg import errors

from app.config import settings
from app.db import database
from app.db.database import FailureClass, Phase, _classify, _Connection, _failure_of
from app.db.errors import IntegrityError, MissingRelationError, StorageError
from tests.db_fakes import NO_TABLE, NOT_NULL_ROLE, UNIQUE_TOKEN_HASH, World
from tests.db_faults import (
    ADMIN_SHUTDOWN,
    CONNECT_REFUSED,
    CONNECTION_LOST,
    DEADLOCK,
    NO_ANSWER,
    STATEMENT_TIMEOUT,
)

F = FailureClass
_PHASES = typing.get_args(Phase)


def _state(code):
    """An exception of the class psycopg uses for a SQLSTATE."""
    return errors.lookup(code)("boom")


# (exception, class on execute, class on commit)
_FIXTURES = [
    # found by the client: no SQLSTATE
    (CONNECTION_LOST(), F.DEAD_STREAM, F.OUTCOME_UNKNOWN),
    (NO_ANSWER(), F.DEAD_STREAM, F.OUTCOME_UNKNOWN),
    (psycopg.InterfaceError("the connection is closed"), F.DEAD_STREAM, F.OUTCOME_UNKNOWN),
    (psycopg.ProgrammingError("cannot adapt type"), F.STATEMENT, F.OUTCOME_UNKNOWN),
    (psycopg.DataError("cannot dump lists of mixed types"), F.STATEMENT, F.OUTCOME_UNKNOWN),
    # the connection is over
    (_state("08006"), F.DEAD_STREAM, F.OUTCOME_UNKNOWN),  # connection failure
    (ADMIN_SHUTDOWN(), F.DEAD_STREAM, F.OUTCOME_UNKNOWN),  # 57P01
    (_state("57P02"), F.DEAD_STREAM, F.OUTCOME_UNKNOWN),  # crash of another backend
    (_state("57P03"), F.DEAD_STREAM, F.OUTCOME_UNKNOWN),  # starting up
    (_state("25P03"), F.DEAD_STREAM, F.OUTCOME_UNKNOWN),  # idle in transaction
    (_state("0A000"), F.DEAD_STREAM, F.OUTCOME_UNKNOWN),  # stale plan
    # the server gave the transaction up
    (DEADLOCK(), F.ROLLED_BACK, F.ROLLED_BACK),  # 40P01
    (_state("40001"), F.ROLLED_BACK, F.ROLLED_BACK),  # serialization failure
    (STATEMENT_TIMEOUT(), F.ROLLED_BACK, F.OUTCOME_UNKNOWN),  # 57014
    (_state("55P03"), F.ROLLED_BACK, F.OUTCOME_UNKNOWN),  # lock timeout
    (_state("53100"), F.ROLLED_BACK, F.OUTCOME_UNKNOWN),  # disk full
    (_state("53200"), F.ROLLED_BACK, F.OUTCOME_UNKNOWN),  # out of memory
    (_state("58030"), F.ROLLED_BACK, F.OUTCOME_UNKNOWN),  # I/O error
    (_state("XX000"), F.ROLLED_BACK, F.OUTCOME_UNKNOWN),  # internal error
    (_state("25006"), F.ROLLED_BACK, F.OUTCOME_UNKNOWN),  # read-only: a standby
    # the server refused the statement
    (_state("23505"), F.STATEMENT, F.STATEMENT),  # unique
    (_state("23502"), F.STATEMENT, F.STATEMENT),  # not null
    (_state("42P01"), F.STATEMENT, F.OUTCOME_UNKNOWN),  # missing table
    (_state("42601"), F.STATEMENT, F.OUTCOME_UNKNOWN),  # syntax
    (_state("22021"), F.STATEMENT, F.OUTCOME_UNKNOWN),  # bad byte sequence
    (_state("25P02"), F.STATEMENT, F.OUTCOME_UNKNOWN),  # in a failed transaction
]
_IDS = [f"{type(exc).__name__}-{exc.sqlstate}" for exc, *_ in _FIXTURES]


@pytest.mark.parametrize("exc, on_execute, on_commit", _FIXTURES, ids=_IDS)
def test_classify_fixture_table(exc, on_execute, on_commit):
    """AC 1: every failure classifies as expected, in each phase."""
    assert _classify(exc, "execute") is on_execute
    assert _classify(exc, "commit") is on_commit


@pytest.mark.parametrize("exc", [row[0] for row in _FIXTURES], ids=_IDS)
def test_a_failure_to_connect_is_not_sent_whatever_it_is(exc):
    assert _classify(exc, "connect") is F.NOT_SENT


@pytest.mark.parametrize("exc", [row[0] for row in _FIXTURES], ids=_IDS)
def test_a_commit_failure_is_only_harmless_when_the_server_says_so(exc):
    """AC 2: a COMMIT whose answer was lost may have been applied. Only a transaction
    rollback (class 40) and a deferred constraint (23) say it was not."""
    known = exc.sqlstate is not None and exc.sqlstate[:2] in ("40", "23")
    assert (_classify(exc, "commit") is F.OUTCOME_UNKNOWN) is not known


def test_the_vocabularies_are_closed():
    assert {c.value for c in FailureClass} == {
        "not_sent",
        "dead_stream",
        "outcome_unknown",
        "rolled_back",
        "statement",
    }
    assert FailureClass.NOT_SENT == "not_sent"  # the str mixin
    assert _PHASES == ("connect", "execute", "commit")


def test_classify_is_pure(monkeypatch):
    """D2: no settings, no connection, no I/O. Any settings read would raise on None."""
    monkeypatch.setattr(database, "settings", None)
    for exc, on_execute, _ in _FIXTURES:
        assert _classify(exc, "execute") is on_execute


# --- what callers see ---------------------------------------------------------


def _raised_by(world, act=lambda conn: conn.execute("SELECT 1")):
    with pytest.raises(StorageError) as raised:
        with _Connection(world.pool) as conn:
            act(conn)
    return raised.value


@pytest.mark.parametrize(
    "make, phase, expected",
    [
        (CONNECT_REFUSED, "connect", F.NOT_SENT),
        (CONNECTION_LOST, "execute", F.DEAD_STREAM),
        (CONNECTION_LOST, "commit", F.OUTCOME_UNKNOWN),
        (DEADLOCK, "execute", F.ROLLED_BACK),
        (UNIQUE_TOKEN_HASH, "execute", F.STATEMENT),
    ],
)
def test_the_wrapper_raises_our_type_with_its_class(monkeypatch, make, phase, expected):
    exc = _raised_by(World(monkeypatch, {phase: make}))
    assert _failure_of(exc) is expected
    assert str(exc).startswith(f"PostgreSQL {phase} failed: ")


def test_a_constraint_is_named_by_its_column(monkeypatch):
    exc = _raised_by(World(monkeypatch, {"execute": UNIQUE_TOKEN_HASH}))
    assert type(exc) is IntegrityError and exc.constraint == "users.token_hash"
    exc = _raised_by(World(monkeypatch, {"execute": NOT_NULL_ROLE}))
    assert type(exc) is IntegrityError and exc.constraint == "users.role"


def test_a_missing_table_is_its_own_type(monkeypatch):
    exc = _raised_by(World(monkeypatch, {"execute": NO_TABLE}))
    assert type(exc) is MissingRelationError and exc.relation == "users"


@pytest.mark.parametrize("phase", ["connect", "execute", "commit"])
def test_the_driver_exception_never_travels_with_ours(monkeypatch, phase):
    """Its text quotes row values; a traceback prints `__cause__` and `__context__`."""
    exc = _raised_by(World(monkeypatch, {phase: UNIQUE_TOKEN_HASH}))
    assert exc.__cause__ is None and exc.__context__ is None
    assert "s3cret-row-value" not in "".join(traceback.format_exception(exc))


@pytest.mark.parametrize(
    "exc",
    [
        errors.SyntaxError('syntax error at or near "s3cret"'),
        errors.InvalidTextRepresentation('invalid input syntax for type bigint: "s3cret"'),
        psycopg.ProgrammingError("cannot adapt 's3cret'"),
        psycopg.ProgrammingError('missing "=" after "s3cret" in connection info string'),
    ],
)
def test_a_text_that_can_quote_a_value_is_not_repeated(exc):
    assert "s3cret" not in database._describe(exc, "execute")
    assert type(exc).__name__ in database._describe(exc, "execute")


def test_the_password_is_redacted_from_a_connection_failure(monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", "postgresql://u:p%40ss-w0rd@db:5432/x")
    for spelling in ("p%40ss-w0rd", "p@ss-w0rd"):
        text = database._describe(psycopg.OperationalError(f"failed: {spelling}"), "connect")
        assert spelling not in text and "***" in text


def test_a_non_driver_exception_passes_through_as_the_same_object(monkeypatch):
    world = World(monkeypatch)
    original = KeyError("our own bug")

    def act(conn):
        conn.execute("SELECT 1")
        raise original

    with pytest.raises(KeyError) as raised:
        with _Connection(world.pool) as conn:
            act(conn)
    assert raised.value is original
    assert world.lent[0].rollbacks == 1 and world.lent[0].commits == 0


# --- what happens to the transaction and the connection ------------------------


def test_a_handle_borrows_on_the_first_statement_and_returns_on_exit(monkeypatch):
    world = World(monkeypatch)
    with _Connection(world.pool) as conn:
        assert world.lent == []
        assert conn.execute("SELECT 1").fetchone() == (1,)
        assert world.pool._idle == []
    assert [c for c, _ in world.pool._idle] == world.lent
    assert world.lent[0].commits == 1
    with _Connection(world.pool):
        pass  # nothing was run, so nothing is borrowed or committed
    assert len(world.lent) == 1


@pytest.mark.parametrize(
    "make, kept",
    [
        (UNIQUE_TOKEN_HASH, True),
        (DEADLOCK, True),
        (STATEMENT_TIMEOUT, True),
        (CONNECTION_LOST, False),
        (ADMIN_SHUTDOWN, False),
        (NO_ANSWER, False),
    ],
)
def test_only_a_lost_connection_is_thrown_away(monkeypatch, make, kept):
    world = World(monkeypatch, {"execute": make})
    _raised_by(world)
    (connection,) = world.opened
    assert connection.closed is not kept
    assert [c for c, _ in world.pool._idle] == ([connection] if kept else [])


def test_a_connection_whose_commit_went_unanswered_is_thrown_away(monkeypatch):
    world = World(monkeypatch, {"commit": NO_ANSWER})
    _raised_by(world)
    assert world.opened[0].closed


@pytest.mark.parametrize("make", [UNIQUE_TOKEN_HASH, CONNECTION_LOST])
def test_a_failed_transaction_cannot_go_on(monkeypatch, make):
    """A caller that swallows a failure must not commit the half that worked, and after a
    lost connection the rest must not land alone in a new transaction."""
    world = World(monkeypatch, {"execute": make})
    conn = _Connection(world.pool)
    with pytest.raises(StorageError) as first:
        conn.execute("INSERT 1")
    with pytest.raises(StorageError) as second:
        conn.execute("INSERT 2")
    assert second.value is first.value
    with pytest.raises(StorageError) as commit:
        conn.commit()
    assert commit.value is first.value
    assert len(world.lent) == 1 and world.lent[0].commits == 0
    assert [sql for sql, _ in world.lent[0].executes] == ["INSERT 1"]
    conn.execute("INSERT 3")  # the rollback inside commit() ended it: a new transaction
    conn.rollback()
    assert len(world.lent) == 2


def test_a_rollback_that_fails_never_replaces_the_error_that_led_to_it(monkeypatch):
    """The old driver raised from the rollback and hid the body's error behind it."""
    world = World(monkeypatch, {"execute": UNIQUE_TOKEN_HASH, "rollback": CONNECTION_LOST})
    assert type(_raised_by(world)) is IntegrityError
    assert world.opened[0].closed

    world = World(monkeypatch, {"rollback": CONNECTION_LOST})
    with pytest.raises(KeyError):
        with _Connection(world.pool) as conn:
            conn.execute("SELECT 1")
            raise KeyError("body")
    assert world.opened[0].closed


def test_a_handle_dropped_without_with_gives_its_connection_back(monkeypatch):
    world = World(monkeypatch)
    conn = _Connection(world.pool)
    conn.execute("SELECT 1")
    del conn
    assert [c for c, _ in world.pool._idle] == world.lent
    assert world.lent[0].rollbacks == 1


def test_a_nul_character_is_stored_as_the_replacement_character(monkeypatch):
    """PostgreSQL text cannot hold U+0000, and a prompt can."""
    world = World(monkeypatch)
    with _Connection(world.pool) as conn:
        conn.execute("INSERT", ("a\x00b", b"\x00", 3, None))
    assert world.lent[0].executes[0][1] == ("a�b", b"\x00", 3, None)
