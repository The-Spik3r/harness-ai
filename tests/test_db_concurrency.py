"""What two threads, or two instances, do to each other's work in `app/db/database.py`.

The libSQL client served one call at a time in each process, so most of these
interleavings could not happen inside one. With a connection per unit of work they can,
and each read-then-write sequence is made safe by a constraint, a single statement or a
lock. Every test here forces the interleaving it is about: one side is held just before
its commit (`_Held`) until the other is seen waiting, or seen finishing without waiting.

Two `init_db()` at once are in tests/test_db.py, beside the rest of the schema tests.
"""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import psycopg
import pytest

from app.config import settings
from app.db import database, storage_counters
from app.db.database import get_connection
from app.db.errors import IntegrityError, StorageError
from app.db.models import AuditLog, StoredMessage, User
from tests.test_mcp_correlation import _by_id, _gateway, _insert_v1

_WAIT = 5.0  # no wait below is expected to last longer than a few milliseconds


def _waiting() -> int:
    """How many statements of this database are waiting for a lock right now."""
    with psycopg.connect(settings.DATABASE_URL, autocommit=True) as watcher:
        return watcher.execute(
            "SELECT count(*) FROM pg_stat_activity"
            " WHERE datname = current_database() AND wait_event_type = 'Lock'"
        ).fetchone()[0]


def _until_someone_waits() -> None:
    deadline = time.monotonic() + _WAIT
    while not _waiting():
        assert time.monotonic() < deadline, "nothing ever waited: the two sides did not meet"
        time.sleep(0.01)


class _Held:
    """The connection of one unit of work, stopped between its last statement and its commit."""

    def __init__(self, conn, reached: threading.Event, release: threading.Event):
        self._conn, self._reached, self._release = conn, reached, release

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc_info):
        self._reached.set()
        assert self._release.wait(_WAIT)
        return self._conn.__exit__(*exc_info)

    def execute(self, sql, *parameters):
        return self._conn.execute(sql, *parameters)


@pytest.fixture
def held(temp_db, monkeypatch):
    """`held(fn)` runs `fn` in a thread and returns once it stands before its commit.

    What it returns is called to let it commit, and gives `fn`'s result.
    """
    real = database.get_connection
    marked: set[int] = set()
    pool = ThreadPoolExecutor(1)
    release = threading.Event()

    def start(fn):
        reached = threading.Event()

        def connection():
            if threading.get_ident() in marked:
                marked.discard(threading.get_ident())
                return _Held(real(), reached, release)
            return real()

        monkeypatch.setattr(database, "get_connection", connection)

        def run():
            marked.add(threading.get_ident())
            return fn()

        future = pool.submit(run)
        assert reached.wait(_WAIT), "the held side never got to its commit"

        def finish():
            release.set()
            return future.result(_WAIT)

        return finish

    yield start
    release.set()
    pool.shutdown()


def _second(fn):
    """`fn` in another thread, returned once it is waiting for the first side."""
    pool = ThreadPoolExecutor(1)
    future = pool.submit(fn)
    pool.shutdown(wait=False)
    _until_someone_waits()
    assert not future.done()
    return future


def _outcome(fn):
    """`fn()`, or the exception it raised."""
    try:
        return fn()
    except Exception as exc:
        return exc


def _entry(**over) -> AuditLog:
    return AuditLog(
        **{"timestamp": "2026-09-16T09:00:00Z", "user_id": "ana", "prompt_hash": "h", **over}
    )


def _value(sql: str, *parameters):
    with get_connection() as conn:
        return conn.execute(sql, parameters).fetchone()[0]


# --- One transaction per unit of work ----------------------------------------


def test_a_rollback_in_one_thread_leaves_the_other_threads_row(held):
    """The defect that started this: with one shared client, B's rollback discarded A's
    uncommitted audit row, and A then committed nothing and reported it as saved."""
    finish = held(lambda: database.insert_audit_log(_entry(dedup_key="k")))

    assert database.count_audit_logs() == 0  # not visible before its commit
    with pytest.raises(RuntimeError):
        with get_connection() as conn:
            conn.execute("INSERT INTO users VALUES ('bob', 'user', 'h', 1, 't')")
            raise RuntimeError("B gives up")

    audit_id = finish()
    assert database.get_audit_log(audit_id) is not None
    assert database.get_user("bob") is None
    # And a committed row is what the next duplicate lookup sees, whoever asks.
    assert database.find_duplicate_timestamp("ana", "k", "2026-09-16T08:00:00Z")


def test_writes_from_many_threads_are_all_there(temp_db):
    with ThreadPoolExecutor(16) as pool:
        ids = list(
            pool.map(lambda n: database.insert_audit_log(_entry(prompt_hash=str(n))), range(200))
        )
    assert len(set(ids)) == 200
    assert database.count_audit_logs() == 200


# --- Usage counters ----------------------------------------------------------


def test_every_concurrent_admit_gets_its_own_count(temp_db):
    """Two admits that read the same count would both pass a limit only one may."""
    with ThreadPoolExecutor(16) as pool:
        admits = list(pool.map(lambda _: database.admit_usage("ana"), range(64)))

    assert _value("SELECT sum(requests) FROM usage_daily WHERE user_id = 'ana'") == 64
    seen = [(a.day, a.window_start, a.window_requests) for a in admits]
    assert len(set(seen)) == 64  # also across a minute boundary
    if len({a.window_start for a in admits}) == 1:
        assert sorted(a.window_requests for a in admits) == list(range(1, 65))


def test_an_admit_that_waited_past_the_minute_does_not_reopen_the_old_window(temp_db):
    """Its minute is read before it waits for the row, so it can be applied after an
    admit of the next minute. Resetting the window would grant a second allowance."""
    first = database.admit_usage("ana")
    with get_connection() as conn:
        conn.execute(
            "UPDATE usage_daily SET window_start = window_start + 1, window_requests = 5"
        )

    late = database.admit_usage("ana")

    if late.window_start == first.window_start + 1:  # no minute passed meanwhile
        assert late.window_requests == 6


def test_concurrent_charges_and_admits_lose_no_token(temp_db):
    day = database.admit_usage("ana").day

    def work(n):
        database.charge_usage("ana", day, 2, 3, 0) if n % 2 else database.admit_usage("ana")

    with ThreadPoolExecutor(16) as pool:
        list(pool.map(work, range(80)))
    with get_connection() as conn:
        row = conn.execute(
            "SELECT input_tokens, output_tokens FROM usage_daily WHERE user_id = 'ana' AND day = %s",
            (day,),
        ).fetchone()
    assert tuple(row) == (80, 120)


# --- Keyed writes ------------------------------------------------------------


def test_a_replay_that_meets_the_original_uncommitted_returns_its_id(held):
    """A retry after a lost connection can run while the server still commits the first
    attempt. It waits on the unique index, and its read-back then sees the row."""
    finish = held(lambda: database.insert_audit_log(_entry(write_id="w1")))
    replay = _second(lambda: database.insert_audit_log(_entry(write_id="w1")))

    original = finish()

    assert replay.result(_WAIT) == original
    assert database.count_audit_logs() == 1


def test_a_replay_of_a_write_that_rolled_back_writes_it(temp_db):
    first = psycopg.connect(settings.DATABASE_URL)
    first.execute(
        "INSERT INTO audit_logs (timestamp, user_id, prompt_hash, write_id)"
        " VALUES ('t', 'ana', 'h', 'w1')"
    )
    replay = _second(lambda: database.insert_audit_log(_entry(write_id="w1")))

    first.rollback()
    first.close()

    assert database.get_audit_log(replay.result(_WAIT)).user_id == "ana"
    assert database.count_audit_logs() == 1


# --- Users -------------------------------------------------------------------


@pytest.mark.parametrize(
    "same, constraint", [("user_id", "users_pkey"), ("token_hash", "idx_users_token_hash")]
)
def test_one_of_many_concurrent_creations_wins(temp_db, same, constraint):
    def create(n):
        ids = {"user_id": f"u{n}", "token_hash": f"h{n}", same: "same"}
        return _outcome(lambda: database.insert_user(User(role="user", **ids)))

    with ThreadPoolExecutor(8) as pool:
        results = list(pool.map(create, range(8)))

    refused = [r for r in results if isinstance(r, Exception)]
    assert len(refused) == 7
    assert {type(r) for r in refused} == {IntegrityError}
    assert all(constraint in str(r) for r in refused), refused
    assert database.count_active_users() == 1


# --- Chat sessions -----------------------------------------------------------


def _message(text: str) -> StoredMessage:
    return StoredMessage(session_id="ignored", kind="user", content=text)


def test_a_session_deleted_during_an_append_takes_the_message_with_it(held):
    session = database.create_chat_session("ana", "t")
    finish = held(lambda: database.append_chat_message(_message("m"), session, "ana"))
    delete = _second(lambda: database.delete_chat_session(session, "ana"))

    finish()

    assert delete.result(_WAIT) is True
    assert _value("SELECT count(*) FROM chat_messages") == 0


def test_an_append_that_meets_a_delete_is_refused_and_writes_nothing(held):
    session = database.create_chat_session("ana", "t")
    database.append_chat_message(_message("first"), session, "ana")
    finish = held(lambda: database.delete_chat_session(session, "ana"))
    append = _second(
        lambda: _outcome(lambda: database.append_chat_message(_message("late"), session, "ana"))
    )

    assert finish() is True

    refused = append.result(_WAIT)
    assert isinstance(refused, StorageError) and "not available" in str(refused)
    assert _value("SELECT count(*) FROM chat_messages") == 0


def test_an_append_blocks_neither_another_append_nor_a_touch(held):
    session = database.create_chat_session("ana", "t")
    finish = held(lambda: database.append_chat_message(_message("one"), session, "ana"))

    second = database.append_chat_message(_message("two"), session, "ana")
    assert database.touch_chat_session(session, "ana") is True
    assert database.rename_chat_session(session, "ana", "new") is True

    first = finish()
    assert [m.id for m in database.list_chat_messages(session, "ana")] == [first, second]


def test_one_of_two_concurrent_deletes_reports_the_deletion(held):
    session = database.create_chat_session("ana", "t")
    finish = held(lambda: database.delete_chat_session(session, "ana"))
    other = _second(lambda: database.delete_chat_session(session, "ana"))

    assert (finish(), other.result(_WAIT)) == (True, False)


# --- MCP links ---------------------------------------------------------------


def test_two_gateway_calls_cannot_claim_the_same_v1_row(held):
    v1 = _insert_v1()
    finish = held(_gateway)
    second = _second(_gateway)

    first_id, second_id = finish(), second.result(_WAIT)

    rows = _by_id()
    assert rows[first_id].linked_decision_id == v1
    assert rows[second_id].linked_decision_id is None


def test_a_second_v1_row_goes_to_the_second_call(held):
    older, newer = _insert_v1(write_id="a"), _insert_v1(write_id="b")
    finish = held(_gateway)
    second = _second(_gateway)

    claimed = [_by_id()[i].linked_decision_id for i in (finish(), second.result(_WAIT))]

    assert claimed == [newer, older]


# --- Deadlocks and sweeps ----------------------------------------------------


def test_a_deadlock_is_retried_and_both_units_land(temp_db):
    """The server ends one of the two; its transaction left nothing, so it runs again."""
    for name in ("a", "b"):
        database.insert_user(User(user_id=name, role="user", token_hash=name))
    both = threading.Barrier(2)
    before = dict(storage_counters.snapshot().retries)
    attempts: list[str] = []

    def unit(first, second):
        def op(conn):
            attempts.append(first)
            sql = "UPDATE users SET token_budget_daily = COALESCE(token_budget_daily, 0) + 1 WHERE user_id = %s"
            conn.execute(sql, (first,))
            if len(attempts) <= 2:
                both.wait(_WAIT)
            conn.execute(sql, (second,))

        # NON_IDEMPOTENT: the strictest kind may still run again after a rollback.
        database._unit_of_work("deadlock", database.StatementKind.NON_IDEMPOTENT, op)

    with ThreadPoolExecutor(2) as pool:
        for future in [pool.submit(unit, "a", "b"), pool.submit(unit, "b", "a")]:
            future.result(_WAIT * 2)

    assert [database.get_user(n).token_budget_daily for n in ("a", "b")] == [2, 2]
    assert len(attempts) == 3
    assert dict(storage_counters.snapshot().retries) != before


def test_the_boot_sweep_does_not_wait_for_a_row_being_pruned(temp_db, monkeypatch):
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_MODE", "shadow")
    for audit_id in (1, 2):
        with get_connection() as conn:
            conn.execute(
                "INSERT INTO dedup_embeddings (audit_id, user_id, context_hash, timestamp,"
                " model_version, veto_hash, embedding) VALUES (%s, 'u', 'c', %s, 'm', 'v', 'x')",
                (audit_id, "2020-01-01T00:00:00Z"),
            )
    with psycopg.connect(settings.DATABASE_URL) as other:
        other.execute("DELETE FROM dedup_embeddings WHERE audit_id = 1")
        started = time.monotonic()
        database.init_db()
        assert time.monotonic() - started < _WAIT / 2
        other.rollback()
    assert _value("SELECT array_agg(audit_id) FROM dedup_embeddings") == [1]


def test_concurrent_semantic_inserts_of_one_user_all_land(temp_db):
    """Each prunes the same expired rows; whoever comes second finds them gone."""
    now, old = "2026-09-16T09:00:00Z", "2026-09-10T09:00:00Z"
    with ThreadPoolExecutor(8) as pool:
        for stamp, first in ((old, 0), (now, 100)):
            list(
                pool.map(
                    lambda n: database.insert_dedup_embedding(
                        first + n, "ana", "c", stamp, "m", "v", b"x"
                    ),
                    range(40),
                )
            )
    assert _value("SELECT count(*) FROM dedup_embeddings") == 40
    assert _value("SELECT min(audit_id) FROM dedup_embeddings") == 100
