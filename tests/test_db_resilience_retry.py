"""PRD-018 STORY-003 (D1, D3, D5, Sections 6.1 and 6.3): `_unit_of_work` and statement kinds.

Covers the retry boundary: the kind x failure-class matrix, the budget (attempts,
full-jitter waits, the start deadline), the connection each attempt gets, the logs,
`create_chat_session`'s duplicate-on-retry rule, and the pin that gives every public
storage function a declared kind.

Every test here is non-`db`: `tests/db_fakes.py` stands in for the server under the
real pool, wrapper and retry loop. The `db` counterpart, against a real one, is
`tests/test_db_resilience_faults.py`.
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import ast
import inspect
import logging
import re
from pathlib import Path

import psycopg
import pytest

from app.config import settings
from app.db import database
from app.db.database import (
    FailureClass,
    StatementKind,
    _retryable,
    _unit_of_work,
)
from app.db.errors import (
    IntegrityError,
    MissingRelationError,
    StorageError,
    StorageUnavailableError,
)
from tests.db_fakes import NO_TABLE, UNIQUE_TOKEN_HASH, World
from tests.db_faults import (
    CONNECT_REFUSED,
    CONNECTION_LOST,
    DEADLOCK,
    NO_ANSWER,
    STATEMENT_TIMEOUT,
    UNIQUE_SESSION_ID,
)

K = StatementKind
F = FailureClass

_LOG = "app.db.database"


def _records(caplog):
    return [r for r in caplog.records if r.name == _LOG]


@pytest.fixture(autouse=True)
def _capture(caplog):
    caplog.set_level(logging.INFO, logger=_LOG)


# --- AC 1, AC 2: the kind x class matrix -------------------------------------

# name -> (failure, failing op, retried for READ, IDEMPOTENT, NON_IDEMPOTENT)
_MATRIX = {
    "not_sent": (CONNECT_REFUSED, "connect", True, True, True),
    "lost_on_execute": (CONNECTION_LOST, "execute", True, True, True),
    "no_answer_on_execute": (NO_ANSWER, "execute", True, True, True),
    "deadlock": (DEADLOCK, "execute", True, True, True),
    "statement_timeout": (STATEMENT_TIMEOUT, "execute", True, True, True),
    "deadlock_on_commit": (DEADLOCK, "commit", True, True, True),
    # The one question a replay can get wrong: was the COMMIT applied?
    "lost_on_commit": (CONNECTION_LOST, "commit", True, True, False),
    "no_answer_on_commit": (NO_ANSWER, "commit", True, True, False),
    "statement_constraint": (UNIQUE_TOKEN_HASH, "execute", False, False, False),
    "statement_missing_relation": (NO_TABLE, "execute", False, False, False),
}
_CASES = [
    pytest.param(name, kind, retried, id=f"{name}-{kind.value}")
    for name, (_, _, *flags) in _MATRIX.items()
    for kind, retried in zip((K.READ, K.IDEMPOTENT, K.NON_IDEMPOTENT), flags)
]


@pytest.mark.parametrize("name, kind, retried", _CASES)
def test_the_kind_by_class_matrix(monkeypatch, name, kind, retried):
    """AC 1 / AC 2: each kind retries exactly the classes PRD 6.3 allows."""
    make, op, *_ = _MATRIX[name]
    world = World(monkeypatch, {op: make})
    if retried:
        assert world.run(kind) == "ok"
        assert len(world.lent) == 2
        assert world.sleeps == [0.05]
        return
    with pytest.raises(StorageError) as raised:
        world.run(kind)
    assert len(world.lent) == 1 and world.sleeps == []
    # AC 2: the exception type and message are what the connection alone raises.
    direct_world = World(monkeypatch, {op: make})
    with pytest.raises(StorageError) as direct:
        with database.get_connection() as conn:
            direct_world.fn()(conn)
    if name.startswith("statement"):
        assert type(raised.value) is type(direct.value)
    else:
        # PRD-018 D7 / PRD 6.1 (STORY-005): an infrastructure failure leaves
        # _unit_of_work as StorageUnavailableError raised from the original;
        # the message is unchanged.
        assert type(raised.value) is StorageUnavailableError
        assert type(raised.value.__cause__) is type(direct.value)
        assert raised.value.retry_after_seconds == 1
    assert str(raised.value) == str(direct.value)
    if name == "statement_constraint":
        assert type(raised.value) is IntegrityError
    if name == "statement_missing_relation":
        assert type(raised.value) is MissingRelationError


def test_a_statement_failure_leaves_the_client_alone(monkeypatch):
    """6.2 rule 2: STATEMENT is never retried and never costs a connection."""
    world = World(monkeypatch, {"execute": UNIQUE_TOKEN_HASH})
    with pytest.raises(IntegrityError):
        world.run(K.READ)
    assert not world.opened[0].closed


@pytest.mark.parametrize("failure", list(F))
@pytest.mark.parametrize("kind", list(K))
def test_retryable_over_the_whole_table(kind, failure):
    """D3, as an explicit table rather than a restatement of the code."""
    expected = {
        F.NOT_SENT: True,
        F.DEAD_STREAM: True,
        F.ROLLED_BACK: True,
        F.OUTCOME_UNKNOWN: kind is not K.NON_IDEMPOTENT,
        F.STATEMENT: False,
    }[failure]
    assert _retryable(kind, failure) is expected


# --- AC 1: the budget --------------------------------------------------------


def test_the_budget_constants():
    """D5, Section 6.6: three attempts, 50 ms then 200 ms, a 2 s start deadline."""
    assert database._RETRY_MAX_ATTEMPTS == 3
    assert database._RETRY_BACKOFF_CAPS_SECONDS == (0.05, 0.2)
    assert database._RETRY_START_DEADLINE_SECONDS == 2.0
    assert (
        len(database._RETRY_BACKOFF_CAPS_SECONDS) == database._RETRY_MAX_ATTEMPTS - 1
    )


def test_a_persistent_dead_stream_runs_three_times_and_raises_the_last(monkeypatch):
    world = World(monkeypatch, *[{"execute": CONNECTION_LOST}] * 5)
    with pytest.raises(StorageError) as raised:
        world.run(K.READ)
    assert world.runs == 3
    assert len(world.opened) == 3
    assert world.sleeps == [0.05, 0.2]  # worst-case jitter
    assert "server closed the connection unexpectedly" in str(raised.value)
    assert raised.value.__cause__ is not None


def test_full_jitter_is_uniform_up_to_the_cap():
    draws = [database._full_jitter(0.2) for _ in range(1000)]
    assert all(0.0 <= d <= 0.2 for d in draws)
    assert len(set(draws)) > 1


def test_jitter_is_asked_for_the_caps_in_order(monkeypatch):
    world = World(monkeypatch, *[{"execute": CONNECTION_LOST}] * 3, jitter=lambda cap: 0.0)
    with pytest.raises(StorageError):
        world.run(K.READ)
    assert world.caps == [0.05, 0.2]
    assert world.sleeps == [0.0, 0.0]


def test_an_attempt_started_inside_the_deadline_is_allowed(monkeypatch):
    """1.99 s into the first attempt with no wait: the second still starts."""
    world = World(
        monkeypatch, {"execute": CONNECTION_LOST}, jitter=lambda cap: 0.0
    )
    assert world.run(K.READ, world.fn(advance=1.99)) == "ok"
    assert world.runs == 2


def test_no_attempt_starts_past_the_deadline(monkeypatch, caplog):
    world = World(
        monkeypatch, {"execute": CONNECTION_LOST}, jitter=lambda cap: 0.0
    )
    with pytest.raises(StorageError):
        world.run(K.READ, world.fn(advance=2.01), name="slow_op")
    assert world.runs == 1
    warnings = [r for r in _records(caplog) if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "retry exhausted op=slow_op class=dead_stream attempts=1 reason=deadline" in (
        warnings[0].getMessage()
    )


def test_the_start_check_projects_the_wait(monkeypatch):
    """1.96 s + a 50 ms wait would start at 2.01 s: refused, not slept into."""
    world = World(monkeypatch, {"execute": CONNECTION_LOST})
    with pytest.raises(StorageError):
        world.run(K.READ, world.fn(advance=1.96))
    assert world.runs == 1
    assert world.sleeps == []


def test_a_stalled_first_attempt_is_never_followed_by_a_retry(monkeypatch):
    """A server that stopped answering costs one statement timeout, not three: the
    deadline cannot cut the first attempt but must refuse to start another after it."""
    world = World(monkeypatch, {"execute": NO_ANSWER})
    with pytest.raises(StorageError):
        world.run(K.READ, world.fn(advance=21.0))
    assert world.runs == 1


# --- the connection of each attempt --------------------------------------------


@pytest.mark.parametrize(
    "make, op, fresh",
    [
        (CONNECTION_LOST, "execute", True),
        (CONNECTION_LOST, "commit", True),
        (NO_ANSWER, "execute", True),
        (DEADLOCK, "execute", False),
        (STATEMENT_TIMEOUT, "execute", False),
    ],
)
def test_a_retry_gets_a_new_connection_when_the_old_one_is_lost(monkeypatch, make, op, fresh):
    """After a deadlock or a statement timeout the connection is fine and is used again."""
    world = World(monkeypatch, {op: make})
    assert world.run(K.READ) == "ok"
    first, second = world.lent
    assert (first is not second) is fresh
    assert first.closed is fresh


def test_one_loss_spares_the_other_attempts_the_same_discovery(monkeypatch):
    """A restarted server killed every pooled connection: the first loss drops them all."""
    world = World(monkeypatch)
    lent = [world.pool.acquire() for _ in range(3)]
    for connection in lent:
        world.pool.release(connection)
    world.lent.clear()
    world.scripts = [{"execute": CONNECTION_LOST}]
    assert world.run(K.NON_IDEMPOTENT) == "ok"
    assert world.runs == 2
    assert all(connection.closed for connection in lent)


# --- pass-through ------------------------------------------------------------


def test_our_own_storage_error_is_not_classified_or_retried(monkeypatch, caplog):
    """`append_chat_message`'s ownership refusal is not a driver failure."""
    world = World(monkeypatch)
    refusal = StorageError("chat session not available for this owner")

    def body(conn):
        world.runs += 1
        raise refusal

    with pytest.raises(StorageError) as raised:
        world.run(K.NON_IDEMPOTENT, body)
    assert raised.value is refusal
    assert world.runs == 1
    assert not world.opened
    assert _records(caplog) == []


@pytest.mark.parametrize(
    "error", [KeyError("bug"), ValueError("not the driver's")], ids=["key", "value"]
)
def test_a_non_driver_exception_passes_through_as_the_same_object(monkeypatch, error):
    world = World(monkeypatch)

    def body(conn):
        world.runs += 1
        raise error

    with pytest.raises(type(error)) as raised:
        world.run(K.READ, body)
    assert raised.value is error
    assert world.runs == 1


# --- AC 5: logs --------------------------------------------------------------


def test_one_info_line_per_retry(monkeypatch, caplog):
    world = World(monkeypatch, {"execute": CONNECTION_LOST}, {"execute": CONNECTION_LOST})
    assert world.run(K.READ, name="get_user") == "ok"
    records = _records(caplog)
    assert [r.levelno for r in records] == [logging.INFO, logging.INFO]
    messages = [r.getMessage() for r in records]
    assert re.match(r"^retry op=get_user class=dead_stream attempt=1 detail=", messages[0])
    assert re.match(r"^retry op=get_user class=dead_stream attempt=2 detail=", messages[1])


def test_an_exhausted_budget_logs_one_warning(monkeypatch, caplog):
    world = World(monkeypatch, *[{"execute": CONNECTION_LOST}] * 3)
    with pytest.raises(StorageError):
        world.run(K.READ, name="get_user")
    records = _records(caplog)
    assert [r.levelno for r in records] == [logging.INFO, logging.INFO, logging.WARNING]
    assert re.match(
        r"^retry exhausted op=get_user class=dead_stream attempts=3 "
        r"reason=max_attempts detail=",
        records[2].getMessage(),
    )


@pytest.mark.parametrize("make", [CONNECTION_LOST, NO_ANSWER])
def test_a_refused_retry_on_an_infrastructure_class_logs_one_warning(monkeypatch, caplog, make):
    """Orchestrator decision 4: a NON_IDEMPOTENT refusal is visible in the logs."""
    world = World(monkeypatch, {"commit": make})
    with pytest.raises(StorageError):
        world.run(K.NON_IDEMPOTENT, name="admit_usage")
    records = _records(caplog)
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING
    assert re.match(
        r"^retry refused op=admit_usage class=outcome_unknown "
        r"kind=non_idempotent detail=",
        records[0].getMessage(),
    )


@pytest.mark.parametrize("make", [UNIQUE_TOKEN_HASH, NO_TABLE], ids=["constraint", "relation"])
def test_a_statement_failure_logs_nothing(monkeypatch, caplog, make):
    world = World(monkeypatch, {"execute": make})
    with pytest.raises(StorageError):
        world.run(K.NON_IDEMPOTENT)
    assert _records(caplog) == []


def test_logs_carry_neither_the_credential_nor_echoed_sql(monkeypatch, caplog):
    monkeypatch.setattr(
        settings, "DATABASE_URL", "postgresql://harness:s3cr3t-password@db.example/harness"
    )

    def leaking():
        return psycopg.OperationalError("connection failed: denied for s3cr3t-password")

    def echoing():
        return psycopg.errors.InternalError_('at or near "SELECT secret_column"')

    world = World(monkeypatch, {"connect": leaking}, {"execute": leaking}, {"execute": echoing})
    with pytest.raises(StorageError):
        world.run(K.READ)
    text = "\n".join(r.getMessage() for r in _records(caplog))
    assert "s3cr3t-password" not in text
    assert "***" in text
    assert "secret_column" not in text
    assert "SELECT 1" not in text  # the unit's own SQL never reaches a log


def test_a_long_detail_is_cut(monkeypatch, caplog):
    world = World(monkeypatch, {"execute": lambda: psycopg.OperationalError("x" * 2000)})
    world.run(K.READ)
    assert len(_records(caplog)[0].getMessage()) < 800


# --- create_chat_session: the duplicate-on-retry rule ------------------------


def test_a_duplicate_session_id_on_a_retry_is_success(monkeypatch):
    """PRD 6.3 row 11: attempt 1's commit response was lost; attempt 2 finds the row."""
    world = World(
        monkeypatch,
        {"commit": CONNECTION_LOST},
        {"execute": UNIQUE_SESSION_ID},
    )
    session_id = database.create_chat_session("u1", "title")
    first, second = world.lent
    assert first.executes[0][1] == second.executes[0][1]  # same id, same timestamps
    assert session_id == first.executes[0][1][0]


def test_a_duplicate_session_id_on_the_first_attempt_is_raised(monkeypatch):
    world = World(monkeypatch, {"execute": UNIQUE_SESSION_ID})
    with pytest.raises(IntegrityError):
        database.create_chat_session("u1", "title")
    assert len(world.lent) == 1


def test_a_different_constraint_on_a_retry_is_raised(monkeypatch):
    World(monkeypatch, {"commit": CONNECTION_LOST}, {"execute": UNIQUE_TOKEN_HASH})
    with pytest.raises(IntegrityError):
        database.create_chat_session("u1", "title")


# --- AC 3: every public function has a declared kind -------------------------

# name -> kind, with the PRD 6.3 row it comes from.
_EXPECTED_KINDS = {
    # PRD-018 D4 (STORY-004): IDEMPOTENT when keyed, i.e. every row carries a
    # write_id. The kind is chosen per call; _PER_CALL_KIND pins the exact
    # expression, and an unkeyed call is NON_IDEMPOTENT (tests/
    # test_db_resilience_write_id.py).
    "insert_audit_log": K.IDEMPOTENT,  # rows 6, 8
    # PRD-018 D11 (STORY-009): every journaled row is keyed, so the drain unit is
    # a literal IDEMPOTENT, not _keyed_kind(...).
    "drain_journal_entry": K.IDEMPOTENT,
    "find_duplicate_timestamp": K.READ,  # row 5
    "find_semantic_candidates": K.READ,  # PRD-024 STORY-004 (Section 6.3)
    "insert_dedup_embedding": K.NON_IDEMPOTENT,  # PRD-024 STORY-005 (D5, F5)
    "list_semantic_shadow_rows": K.READ,  # PRD-024 STORY-013 (F7)
    "insert_mcp_discovery": K.IDEMPOTENT,  # PRD-025 STORY-010 (D11): keyed by write_id
    "list_mcp_discovery": K.READ,  # PRD-025 STORY-011 (F8)
    "mark_audit_log_failed": K.IDEMPOTENT,  # row 10
    "sweep_stale_stream_rows": K.IDEMPOTENT,  # PRD-025 STORY-005 (D5)
    "get_audit_log": K.READ,  # admin read
    "count_audit_logs": K.READ,
    "list_audit_logs": K.READ,
    "count_blocked_duplicates": K.READ,  # summary reads
    "count_blocked_suspicious": K.READ,
    "count_unique_users": K.READ,
    "count_successful_queries": K.READ,
    "top_models": K.READ,
    "top_users": K.READ,
    "count_pii_detected_queries": K.READ,
    "top_pii_entities": K.READ,
    "sum_input_tokens": K.READ,
    "sum_output_tokens": K.READ,
    "count_blocked_usage_limits": K.READ,
    "summary_snapshot": K.READ,
    "get_user": K.READ,  # CLI read
    "find_user_by_token_hash": K.READ,  # row 1
    "list_users": K.READ,
    "count_active_users": K.READ,
    "insert_user": K.NON_IDEMPOTENT,  # 6.3 prose: a replay could misreport a duplicate
    "deactivate_user": K.IDEMPOTENT,  # 6.3 prose
    "set_user_token_hash": K.IDEMPOTENT,
    "set_user_limits": K.IDEMPOTENT,
    "admit_usage": K.NON_IDEMPOTENT,  # row 4 (O3)
    "charge_usage": K.NON_IDEMPOTENT,  # row 7
    "usage_snapshot": K.READ,
    "create_chat_session": K.IDEMPOTENT,  # row 11
    "get_chat_session": K.READ,  # rows 2, 14
    "list_chat_sessions": K.READ,
    "rename_chat_session": K.IDEMPOTENT,  # 6.3 prose
    "touch_chat_session": K.IDEMPOTENT,  # row 13
    "delete_chat_session": K.IDEMPOTENT,  # 6.3 prose
    "append_chat_message": K.NON_IDEMPOTENT,  # row 12
    "list_chat_messages": K.READ,  # row 3
    "count_chat_sessions": K.READ,
    "insert_action_decisions": K.IDEMPOTENT,  # row 9, when keyed (PRD-018 D4, STORY-004)
    "list_action_decisions": K.READ,
    "count_action_decisions": K.READ,
    # PRD-023 STORY-008 (D21): the gateway outcome UPDATE and the correlation read.
    "update_action_outcome": K.IDEMPOTENT,
    "find_linkable_v1_decision": K.READ,
    # PRD-023 STORY-016 (D15, M7): the gateway insert that claims its `/v1` row in one
    # statement; keyed, so a replay meets ON CONFLICT(write_id).
    "insert_mcp_decision_linked": K.IDEMPOTENT,
}
# PRD-018 D4 (STORY-004): the only two units whose kind is an expression, not a
# constant. The expression is pinned verbatim, so neither can drift to a constant
# NON_IDEMPOTENT/IDEMPOTENT, and no other function can join without editing this.
_PER_CALL_KIND = {
    "insert_audit_log": "_keyed_kind([entry.write_id])",
    "insert_action_decisions": "_keyed_kind([row.write_id for row in rows])",
}
# D17: the boot path keeps its direct transaction and fails fast; `get_connection` is the
# raw transaction handle thirteen test modules open themselves.
# PRD-018 STORY-012: `storage_status` reads memory only (D16), so it runs no unit.
# PRD-019 STORY-001 (D5): `check_ready` is the boot check's runtime twin, outside the
# unit on purpose: never retried, never a breaker sample.
_EXEMPT = {
    "get_connection",
    "check_database_reachable",
    "init_db",
    "storage_status",
    "check_ready",
}


def _top_level_functions():
    tree = ast.parse(Path(database.__file__).read_text(encoding="utf-8"))
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}


def _calls_to(function, name):
    return [
        node
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    ]


def test_the_table_covers_the_modules_public_functions():
    """A new public function fails here until it is given a kind."""
    public = {
        name
        for name, obj in vars(database).items()
        if inspect.isfunction(obj)
        and obj.__module__ == database.__name__
        and not name.startswith("_")
    }
    # PRD-018 STORY-009: 41 -> 42 with drain_journal_entry.
    # PRD-023 STORY-008: 42 -> 44 with update_action_outcome and
    # find_linkable_v1_decision.
    # PRD-023 STORY-016: 44 -> 45 with insert_mcp_decision_linked.
    # PRD-024 STORY-004: 45 -> 46 with find_semantic_candidates.
    # PRD-024 STORY-005: 46 -> 47 with insert_dedup_embedding.
    # PRD-024 STORY-013: 47 -> 48 with list_semantic_shadow_rows.
    # PRD-025 STORY-005 (D5): 48 -> 49 with sweep_stale_stream_rows.
    # PRD-025 STORY-010 (D11): 49 -> 50 with insert_mcp_discovery.
    # PRD-025 STORY-011 (F8): 50 -> 51 with list_mcp_discovery.
    assert len(_EXPECTED_KINDS) == 51
    assert public == set(_EXPECTED_KINDS) | _EXEMPT


def test_every_public_function_runs_one_unit_of_its_own_name_and_kind():
    """AC 3: the call site says what the table says."""
    functions = _top_level_functions()
    for name, kind in _EXPECTED_KINDS.items():
        calls = _calls_to(functions[name], "_unit_of_work")
        assert len(calls) == 1, name
        first, second = calls[0].args[:2]
        assert isinstance(first, ast.Constant) and first.value == name, name
        # PRD-018 D4 (STORY-004): the two audit inserts pin their per-call
        # expression; the other 39 still require the literal StatementKind.X.
        expected = _PER_CALL_KIND.get(name, f"StatementKind.{kind.name}")
        assert ast.unparse(second) == expected, name
    assert set(_PER_CALL_KIND) == {"insert_audit_log", "insert_action_decisions"}
    assert set(_PER_CALL_KIND) <= set(_EXPECTED_KINDS)


@pytest.mark.parametrize(
    ("write_ids", "kind"),
    [
        (["a"], K.IDEMPOTENT),
        (["a:0", "a:1"], K.IDEMPOTENT),
        ([None], K.NON_IDEMPOTENT),
        (["a:0", None], K.NON_IDEMPOTENT),
        ([], K.NON_IDEMPOTENT),
    ],
)
def test_keyed_kind_is_idempotent_only_when_every_row_is_keyed(write_ids, kind):
    """PRD-018 D4 (STORY-004): one unkeyed row makes the whole unit unsafe to replay."""
    assert database._keyed_kind(write_ids) is kind


def test_the_expected_kind_of_a_keyed_unit_is_what_keyed_kind_returns():
    """Ties the table's value to the expression it summarises."""
    assert database._keyed_kind(["x"]) is _EXPECTED_KINDS["insert_audit_log"]
    assert database._keyed_kind(["x:0"]) is _EXPECTED_KINDS["insert_action_decisions"]


def test_nothing_opens_a_session_outside_the_unit_and_the_boot_path():
    """A future function that opens its own transaction fails here, even a private one."""
    functions = _top_level_functions()
    # `_select_one` is the one statement `check_database_reachable` and `check_ready`
    # run; the probe is the breaker's. None of them moves the breaker as a sample.
    assert {n for n, f in functions.items() if _calls_to(f, "get_connection")} == {
        "_unit_of_work",
        "init_db",
        "_select_one",
        "_probe_fresh_connection",
    }


def test_the_boot_path_never_meets_the_unit_of_work():
    """D17: `init_db()` and `check_database_reachable()` keep failing fast."""
    functions = _top_level_functions()
    for name in ("init_db", "check_database_reachable"):
        assert _calls_to(functions[name], "_unit_of_work") == [], name
