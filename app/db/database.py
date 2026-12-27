import json
import logging
import os
import random
import re
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import (
    Any,
    Callable,
    Iterator,
    Literal,
    Mapping,
    Optional,
    Sequence,
    TypeVar,
)
from urllib.parse import parse_qs, unquote, urlsplit

import psycopg
from psycopg import pq
from psycopg.conninfo import conninfo_to_dict

from app.config import settings
from app.db.errors import (
    DatabaseAuthError,
    DatabaseUnreachableError,
    IntegrityError,
    MissingRelationError,
    StorageError,
    StorageUnavailableError,
)
from app.db.models import (
    ACTION_DECISION_VALUES,
    ACTION_DECISIONS_ADDED_COLUMNS,
    AUDIT_LOGS_ADDED_COLUMNS,
    CHAT_MESSAGES_ADDED_COLUMNS,
    CREATE_ACTION_DECISIONS_AUDIT_INDEX,
    CREATE_ACTION_DECISIONS_LINK_INDEX,
    CREATE_ACTION_DECISIONS_TABLE,
    CREATE_ACTION_DECISIONS_USER_TS_INDEX,
    CREATE_ACTION_DECISIONS_WRITE_ID_INDEX,
    CREATE_AUDIT_LOGS_DEDUP_INDEX,
    CREATE_AUDIT_LOGS_STREAM_STATE_INDEX,
    CREATE_AUDIT_LOGS_TABLE,
    CREATE_AUDIT_LOGS_WRITE_ID_INDEX,
    CREATE_CHAT_MESSAGES_SESSION_INDEX,
    CREATE_CHAT_MESSAGES_TABLE,
    CREATE_CHAT_SESSIONS_TABLE,
    CREATE_CHAT_SESSIONS_USER_INDEX,
    CREATE_DEDUP_EMBEDDINGS_SCOPE_INDEX,
    CREATE_DEDUP_EMBEDDINGS_TABLE,
    CREATE_DEDUP_EMBEDDINGS_TS_INDEX,
    CREATE_MCP_DISCOVERY_TABLE,
    CREATE_MCP_DISCOVERY_USER_TS_INDEX,
    CREATE_MCP_DISCOVERY_WRITE_ID_INDEX,
    CREATE_USAGE_DAILY_TABLE,
    CREATE_USERS_TABLE,
    CREATE_USERS_TOKEN_HASH_INDEX,
    USERS_ADDED_COLUMNS,
    ActionDecisionRow,
    AuditLog,
    Candidate,
    ChatSession,
    McpDiscoveryRow,
    SemanticShadowRow,
    StoredMessage,
    UsageAdmission,
    UsageDay,
    User,
)
from app.db import audit_journal, storage_counters
from app.db.storage_counters import CounterSnapshot
from app.services.circuit_breaker import BreakerOpen, BreakerStatus, CircuitBreaker

_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

logger = logging.getLogger(__name__)

# How long a pooled connection may sit unused before it is proved rather than
# trusted (PRD-008 STORY-024). A connection the server closed is found by the
# statement that uses it, and the retry below recovers; the probe is for the other
# kind, one whose server vanished without a word (a NAT entry that expired, a host
# that lost power), where that statement would wait out its whole deadline first.
# The cost is one `SELECT 1` on a call that follows a pause and nothing on a busy
# path. A constant and not a setting: a knob whose wrong value silently restores the
# defect is not worth having.
_IDLE_PROBE_AFTER_SECONDS = 5.0
_PROBE_SECONDS = 1.0

# Idle connections beyond the first are closed after this long, so a burst does not
# hold server memory for the rest of the process's life.
_IDLE_CLOSE_AFTER_SECONDS = 300.0

# How much later than the server's own `statement_timeout` the client stops waiting.
# The server's answer is the better one (the connection survives it), so it gets the
# time to arrive.
_CLIENT_GRACE_SECONDS = 1.0

# A transaction left open by a stuck thread holds its locks and stops vacuum. The
# server ends it.
_IDLE_IN_TRANSACTION_SECONDS = 60

# PRD-018 D5, Section 6.1 / 6.6. The retry budget of `_unit_of_work()`: how many
# times one storage operation may be run, how long it waits between runs, and how
# long after its first run it may still *start* another.
#
# Small on purpose. A dead connection is replaced on the first retry, so the one
# retry that matters is the first; the third attempt is slack for a retry that
# itself races a restart. The waits are **full jitter** -- `uniform(0, cap)` --
# so a burst of requests that all lost their connections do not all come back on
# the same millisecond: at most 50 ms before the second attempt and 200 ms before
# the third, 250 ms of sleeping in the worst case. A budget this small is the
# point (6.6): a storage outage must be answered quickly with a refusal, not
# absorbed into a request that hangs.
#
# **The deadline gates starting an attempt. It cannot cut one already running.**
# What bounds the running one is DB_CONNECT_TIMEOUT_SECONDS and
# DB_STATEMENT_TIMEOUT_SECONDS, and after an attempt that spent either of them the
# loop sees that this deadline has passed and raises instead of starting another.
#
# Module constants rather than settings (O6) for the reason `_IDLE_PROBE_AFTER_SECONDS`
# is one.
_RETRY_MAX_ATTEMPTS = 3
_RETRY_BACKOFF_CAPS_SECONDS = (0.05, 0.2)
_RETRY_START_DEADLINE_SECONDS = 2.0


def _full_jitter(cap: float) -> float:
    return random.uniform(0.0, cap)


# The three seams of the retry loop, read at call time so a test can drive it with
# a fake clock and no real sleeping. `_retry_jitter` is handed the **cap**, so a
# test can ask for the worst case (`lambda cap: cap`), for none (`0.0`), or record
# which caps were requested. `_retry_clock` is deliberately not `time.monotonic`
# itself, so a fake clock cannot disturb the pool's idle times above.
_retry_sleep: Callable[[float], None] = time.sleep
_retry_clock: Callable[[], float] = time.monotonic
_retry_jitter: Callable[[float], float] = _full_jitter

# PRD-018 D6, Section 6.5. The storage circuit breaker's parameters: five
# consecutive *operations* (not attempts) that ended in an infrastructure-class
# failure open it, and it stays open for ten seconds before one probe is let
# through. Constants rather than settings (O6), for the reason
# `_IDLE_PROBE_AFTER_SECONDS` is one. They are the storage instance's arguments,
# never the class's defaults: `CircuitBreaker` is shared with PRD-022 and has none.
_BREAKER_FAILURE_THRESHOLD = 5
_BREAKER_OPEN_SECONDS = 10.0


# --------------------------------------------------------------------------
# Connections
# --------------------------------------------------------------------------


class _PgConnection(psycopg.Connection):
    """A psycopg connection that never waits longer than `deadline` for an answer.

    `statement_timeout` is enforced by the server, so it does nothing when the server
    is what stopped: with `docker pause` neither it nor `tcp_user_timeout` returned
    control (.agents/spikes/postgres-evaluation.md, measure f), because the paused
    host's kernel still acknowledges every packet. `wait()` is the one place psycopg
    blocks on the socket for an execute, a commit or a rollback, and it takes a
    timeout. The GIL is released meanwhile, so only the calling thread waits.

    `generation` is the pool's, when it lent this connection (`_Pool.discard`).
    """

    deadline: Optional[float] = None
    generation: int = 0

    def wait(self, gen: Any, interval: float = 0.1, timeout: Optional[float] = None) -> Any:
        return super().wait(
            gen, interval=interval, timeout=self.deadline if timeout is None else timeout
        )


def _normal_deadline() -> float:
    return settings.DB_STATEMENT_TIMEOUT_SECONDS + _CLIENT_GRACE_SECONDS


def _open_connection() -> _PgConnection:
    """One new connection to `DATABASE_URL`, with this application's session settings.

    **`autocommit` stays off, and the failure rules rest on it**: every statement
    runs inside a transaction that only an explicit COMMIT ends, so whatever breaks
    before the COMMIT is sent, nothing was applied (`_classify`).

    The session settings travel in the startup packet (`options`) rather than as
    `SET` statements, so a connection costs no extra round trip. Options already in
    the URL come first and are kept.
    """
    url = settings.DATABASE_URL
    given = conninfo_to_dict(url).get("options") or ""
    statement_ms = max(1, round(settings.DB_STATEMENT_TIMEOUT_SECONDS * 1000))
    connection = _PgConnection.connect(
        url,
        autocommit=False,
        row_factory=_row_factory,
        connect_timeout=settings.DB_CONNECT_TIMEOUT_SECONDS,
        application_name="harness-ai",
        options=(
            f"{given} -c statement_timeout={statement_ms} "
            f"-c idle_in_transaction_session_timeout={_IDLE_IN_TRANSACTION_SECONDS * 1000}"
        ).strip(),
    )
    connection.deadline = _normal_deadline()
    return connection


class _PoolExhausted(psycopg.OperationalError):
    """Every pooled connection stayed busy for DB_CONNECT_TIMEOUT_SECONDS."""


class _Pool:
    """At most `max_size` connections, opened on demand and reused newest first.

    **Why not `psycopg_pool`.** There, opening a connection is a background worker's
    job and the caller only waits for the result. With the server down the caller
    waits out the whole pool timeout and gets a `PoolTimeout` that names no cause,
    where this application must refuse at once and say why (PRD-018 6.6), and after
    an outage the workers come back on an exponential backoff of up to minutes
    instead of when the circuit breaker asks. Here the calling thread connects, so a
    refused connection raises in that thread, immediately, as what it is. Measured
    in .agents/spikes/postgres-evaluation.md.

    **A slot is taken before a connection and given back after it**, so the number
    open can never pass `max_size`, whatever fails in between. A caller that finds no
    free slot waits up to DB_CONNECT_TIMEOUT_SECONDS and then gets `_PoolExhausted`.

    **Generations.** A server restart kills every idle connection at once. If each
    were discovered dead by the statement that borrowed it, one operation could spend
    its three attempts on three corpses. So the first loss discards the whole
    generation: idle connections are closed and lent ones are closed when they come
    back. A loss reported by a connection of an older generation changes nothing,
    because the pool was already renewed.
    """

    def __init__(self, max_size: int) -> None:
        self.max_size = max_size
        self._slots = threading.BoundedSemaphore(max_size)
        self._lock = threading.Lock()
        self._idle: list[tuple[_PgConnection, float]] = []  # newest last
        self._generation = 0

    def acquire(self) -> _PgConnection:
        if not self._slots.acquire(timeout=settings.DB_CONNECT_TIMEOUT_SECONDS):
            raise _PoolExhausted(
                f"all {self.max_size} pooled connections were busy for "
                f"{settings.DB_CONNECT_TIMEOUT_SECONDS} s (DB_POOL_MAX_SIZE)"
            )
        try:
            with self._lock:
                generation = self._generation
                connection, since = self._idle.pop() if self._idle else (None, 0.0)
            if connection is not None:
                if time.monotonic() - since < _IDLE_PROBE_AFTER_SECONDS or _answers(connection):
                    connection.deadline = _normal_deadline()
                    return connection
                self._close(connection)
                self.renew(generation)  # the others have been idle at least as long
                generation = self._generation
            connection = _open_connection()
            connection.generation = generation
            return connection
        except BaseException:
            self._slots.release()
            raise

    def release(self, connection: _PgConnection) -> None:
        """Take back a connection whose transaction has ended."""
        now = time.monotonic()
        with self._lock:
            keep = (
                not connection.closed
                and connection.generation == self._generation
                and connection.info.transaction_status == pq.TransactionStatus.IDLE
            )
            if keep:
                self._idle.append((connection, now))
            expired = []
            while len(self._idle) > 1 and now - self._idle[0][1] > _IDLE_CLOSE_AFTER_SECONDS:
                expired.append(self._idle.pop(0)[0])
        if not keep:
            expired.append(connection)
        for each in expired:
            self._close(each)
        self._slots.release()

    def discard(self, connection: _PgConnection) -> None:
        """Take back a connection that is lost, and renew the pool it came from."""
        self._close(connection)
        self.renew(connection.generation)
        self._slots.release()

    def renew(self, generation: Optional[int] = None) -> None:
        """Close every idle connection; the lent ones are closed on return.

        With `generation`, only if the pool has not been renewed since.
        """
        with self._lock:
            if generation is not None and generation != self._generation:
                return
            self._generation += 1
            idle, self._idle = self._idle, []
        for connection, _ in idle:
            self._close(connection)

    @staticmethod
    def _close(connection: _PgConnection) -> None:
        try:
            connection.close()
        except psycopg.Error:
            pass  # already gone, which is what closing it was for


def _answers(connection: _PgConnection) -> bool:
    """Whether an idle connection still has a server behind it."""
    connection.deadline = _PROBE_SECONDS
    try:
        connection.execute("SELECT 1")
        connection.rollback()
    except psycopg.Error:
        return False
    return True


_pool_lock = threading.Lock()
_pool_key: Optional[tuple] = None
_pool: Optional[_Pool] = None


def _shared_pool() -> _Pool:
    """This process's pool, built on first use: importing the module connects to nothing.

    Keyed by the settings it was built from, so a test that repoints
    `settings.DATABASE_URL` never gets another endpoint's connections, and by the
    process id: a connection inherited through `fork()` is one socket with two
    readers, so a child starts its own pool and leaves the parent's alone.
    """
    global _pool_key, _pool
    key = (
        os.getpid(),
        settings.DATABASE_URL,
        settings.db_pool_max_size,
        settings.DB_STATEMENT_TIMEOUT_SECONDS,
    )
    with _pool_lock:
        if _pool is None or _pool_key != key:
            replaced = _pool if _pool_key is not None and _pool_key[0] == key[0] else None
            _pool, _pool_key = _Pool(settings.db_pool_max_size), key
        else:
            replaced = None
        current = _pool
    if replaced is not None:
        replaced.renew()
    return current


def _renew_pool() -> None:
    """Drop this process's pooled connections; the next call opens new ones."""
    _shared_pool().renew()


def _probe_fresh_connection() -> bool:
    """The breaker's half-open probe: one `SELECT 1` on a new connection (PRD-018 6.5).

    The pool is renewed first, so the answer is about the server now and not about a
    connection from before the outage. On success the connection stays in the pool
    and the first request after the recovery does not pay for another. Not
    `check_database_reachable()`, which is the boot-time classifier (D17).

    Called only by the breaker, which never holds its own lock while it runs the
    probe (see `CircuitBreaker`).
    """
    _renew_pool()
    try:
        with get_connection() as conn:
            conn.execute("SELECT 1")
    except StorageError:
        return False
    return True


# One per process, matching the one pool per process (`_shared_pool`): `/query`,
# `/v1` and the chat UI share it in a Reflex deployment. `storage_status()`
# (STORY-012) reads `.status()`. Tests swap it per test
# (`tests/conftest.py::_fresh_storage_breaker`, which builds through
# `_new_storage_breaker()` so the swapped instance counts too).
def _count_breaker_open(frm: str, to: str, cls: str) -> None:
    """`breaker_opens`: every transition into open, a failed probe's re-open included."""
    if to == "open":
        storage_counters.breaker_opened()


def _new_storage_breaker() -> CircuitBreaker:
    """The storage breaker with its counter hook (PRD-018 D16, STORY-012)."""
    return CircuitBreaker(
        "storage",
        _BREAKER_FAILURE_THRESHOLD,
        _BREAKER_OPEN_SECONDS,
        probe=_probe_fresh_connection,
        on_transition=_count_breaker_open,
    )


_storage_breaker = _new_storage_breaker()


class _Row:
    """A result row that answers both `row["timestamp"]` and `(count,) = row`.

    Both a mapping and a sequence, like the `sqlite3.Row` the readers were written
    against: callers index it by name, and tests unpack it positionally. psycopg's
    `dict_row` and `tuple_row` each do one of the two.
    """

    __slots__ = ("_values", "_names")

    def __init__(self, values: Sequence[Any], names: dict) -> None:
        self._values = tuple(values)
        self._names = names

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                index = self._names[key]
            except KeyError:
                raise IndexError(f"No item with that key: {key!r}") from None
            return self._values[index]
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    def keys(self) -> list:
        return list(self._names)

    def __eq__(self, other) -> bool:
        if isinstance(other, _Row):
            return self._values == other._values
        if isinstance(other, tuple):
            return self._values == other
        return NotImplemented

    def __repr__(self) -> str:
        return f"_Row({dict(zip(self._names, self._values))!r})"


def _row_factory(cursor: Any) -> Callable[[Sequence[Any]], _Row]:
    names = {column.name: index for index, column in enumerate(cursor.description or ())}
    return lambda values: _Row(values, names)


def _storable(parameters: Optional[Sequence[Any]]) -> Optional[tuple]:
    """The parameters with NUL characters replaced by U+FFFD.

    PostgreSQL text cannot hold U+0000 and the driver refuses it. libSQL stored it,
    and the text is the caller's: a prompt with one NUL in it would otherwise lose
    its audit row. The stored hashes are computed before this, from the original.
    """
    if parameters is None:
        return None
    return tuple(
        value.replace("\x00", "\ufffd") if isinstance(value, str) and "\x00" in value else value
        for value in parameters
    )


class _Connection:
    """One transaction over a pooled connection.

    `with get_connection() as conn:` means "a transaction", never "a connection
    lifetime": commit on a clean exit, rollback on an exception, and the pooled
    connection goes back either way. It is borrowed by the first statement, so a
    handle nobody uses costs nothing, and after a commit or rollback the next
    statement starts a new transaction.

    **Failures leave here already translated** (`_storage_error`), and raised
    outside the `except` block that caught psycopg's exception: its text can quote
    the values of a row (`Key (token_hash)=(...) already exists`), and neither
    `__cause__` nor `__context__` may carry that into a traceback.

    **A transaction that failed stays failed.** After an error the server refuses
    further statements and turns a COMMIT into a ROLLBACK without raising, and after
    a lost connection the next statement would start a *new* transaction with half
    the work missing. So the first failure is kept and raised again by every later
    `execute` or `commit`, until the transaction is rolled back.
    """

    __slots__ = ("_pool", "_raw", "_failure")

    def __init__(self, pool: _Pool) -> None:
        self._pool = pool
        self._raw: Optional[_PgConnection] = None
        self._failure: Optional[StorageError] = None

    def execute(
        self, sql: str, parameters: Optional[Sequence[Any]] = None
    ) -> "psycopg.Cursor[_Row]":
        """Run one statement. psycopg reads the whole result here, so a fetch cannot fail."""
        if self._failure is not None:
            raise self._failure
        phase = "connect"
        try:
            if self._raw is None:
                self._raw = self._pool.acquire()
            phase = "execute"
            return self._raw.execute(sql, _storable(parameters))
        except psycopg.Error as exc:
            failure = self._failed(exc, phase)
        raise failure

    def commit(self) -> None:
        if self._failure is not None:
            failure = self._failure
            self.rollback()
            raise failure
        if self._raw is None:
            return
        try:
            self._raw.commit()
        except psycopg.Error as exc:
            failure = self._failed(exc, "commit")
        else:
            raw, self._raw = self._raw, None
            self._pool.release(raw)
            return
        self.rollback()
        raise failure

    def rollback(self) -> None:
        """End the transaction. Never raises: a rollback that cannot be sent closes the
        connection instead, which makes the server roll back as surely, so it can never
        replace the error that led here."""
        raw, self._raw, self._failure = self._raw, None, None
        if raw is None:
            return
        try:
            raw.rollback()
        except psycopg.Error:
            self._pool.discard(raw)
        else:
            self._pool.release(raw)

    close = rollback

    def allow(self, seconds: float) -> None:
        """Give this transaction's statements `seconds` instead of the normal timeout."""
        self.execute(
            "SELECT set_config('statement_timeout', %s, true)", (str(round(seconds * 1000)),)
        )
        self._raw.deadline = seconds + _CLIENT_GRACE_SECONDS

    def _failed(self, exc: psycopg.Error, phase: "Phase") -> StorageError:
        """Translate, remember, and give up a connection that can no longer be trusted."""
        self._failure = _storage_error(exc, phase)
        lost = _failure_of(self._failure) in (
            FailureClass.DEAD_STREAM,
            FailureClass.OUTCOME_UNKNOWN,
        )
        if lost and self._raw is not None:
            raw, self._raw = self._raw, None
            self._pool.discard(raw)
        return self._failure

    def __enter__(self) -> "_Connection":
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        if exc_type is None:
            self.commit()
        else:
            self.rollback()
        return False

    def __del__(self) -> None:
        # A handle dropped without `with` (a test, a script) must not keep a slot.
        if getattr(self, "_raw", None) is not None:
            self.rollback()


def get_connection() -> _Connection:
    """A transaction handle over the process-wide pool. Public: tests and scripts use it."""
    return _Connection(_shared_pool())


# --------------------------------------------------------------------------
# Failures
# --------------------------------------------------------------------------

# PRD-018 STORY-002 (D2, Section 6.2). The one place that sorts a storage failure
# into "was anything applied?", and the only one that knows a psycopg type or a
# SQLSTATE: no module outside `app/db/` learns the driver's failure shape (PRD-007
# Section 7.2, PRD-018 6.10).


class FailureClass(str, Enum):
    """What a storage failure says about whether the work was applied (PRD 6.2).

    The values are the names logs and `GET /storage/status` use; the first three
    keep the spelling they had before PostgreSQL because operators read them.

    - `NOT_SENT`: no connection, or none free; nothing ran.
    - `DEAD_STREAM`: the connection was lost before the COMMIT was sent. The server
      rolls back a transaction whose client is gone, so nothing was applied.
    - `OUTCOME_UNKNOWN`: the answer to a COMMIT was lost. It may have been applied.
    - `ROLLED_BACK`: the server ended the transaction for a reason that is not the
      statement's: a deadlock, a statement timeout, no memory or disk. Nothing was
      applied and the connection is fine.
    - `STATEMENT`: the server refused the statement itself (constraint, missing
      relation, bad SQL). Never retried, never counts toward the breaker.
    """

    NOT_SENT = "not_sent"
    DEAD_STREAM = "dead_stream"
    OUTCOME_UNKNOWN = "outcome_unknown"
    ROLLED_BACK = "rolled_back"
    STATEMENT = "statement"


class StatementKind(str, Enum):
    """How safe it is to run a unit of work twice (PRD-018 D3, Section 6.3).

    Declared per public function in `database.py`, at its `_unit_of_work()` call;
    the two audit inserts choose it per call with `_keyed_kind()` (STORY-004).

    - `READ`: changes nothing, so a replay is always safe.
    - `IDEMPOTENT`: a replay lands the same state (a fixed-value UPDATE, a DELETE,
      an INSERT whose duplicate is recognised as the first attempt's).
    - `NON_IDEMPOTENT`: a replay could land the effect twice (a counter increment,
      an INSERT with no key to recognise it by), so it is retried only when the
      failure proves the first attempt did not land.
    """

    READ = "read"
    IDEMPOTENT = "idempotent"
    NON_IDEMPOTENT = "non_idempotent"


#: The calls that reach the server and can therefore fail. A rollback is not one of
#: them: `_Connection.rollback()` never raises. Nor is a fetch: `execute` has read
#: the whole result.
Phase = Literal["connect", "execute", "commit"]

# SQLSTATE classes (PostgreSQL manual, Appendix A).
#: The connection is over: connection exception, and the operator-intervention codes
#: that end a session (shutdown, crash, starting up, database dropped, idle).
_LOST_CONNECTION_CLASS = "08"
_LOST_CONNECTION = frozenset({"57P01", "57P02", "57P03", "57P04", "57P05", "25P03", "25P04"})
#: The server gave this transaction up although the statement was fine: transaction
#: rollback (serialization failure, deadlock), insufficient resources, statement or
#: lock timeout, a standby that was promoted or demoted, and server-side faults.
_ROLLED_BACK_CLASSES = ("40", "53", "58", "XX")
_ROLLED_BACK = frozenset({"57014", "55P03", "25006"})
#: Another instance added a column, so a plan this connection prepared no longer
#: matches `SELECT *`. A new connection has no old plans.
_STALE_PLAN = "0A000"


def _classify(exc: psycopg.Error, phase: Phase) -> FailureClass:
    """Sort a driver failure into a `FailureClass` (PRD-018 D2, Section 6.2).

    **Pure**: a function of the exception and the phase.

    The phase carries most of the answer. Every statement runs in an explicit
    transaction, so a failure to `connect` or during `execute` proves nothing was
    applied, whatever the reason. Only a `commit` can leave the question open, and
    there **everything not positively known to be a refusal is `OUTCOME_UNKNOWN`**:
    a miss costs a retry that was skipped, never a replay that should not have
    happened. A `COMMIT` the client gave up waiting for is the clearest case: the
    server may still apply it.

    No SQLSTATE means the failure was found by the client: `OperationalError` and
    `InterfaceError` are the connection, anything else (a value it cannot adapt) is
    the statement.
    """
    state = exc.sqlstate
    if phase == "connect":
        return FailureClass.NOT_SENT
    if phase == "commit":
        if state is not None and state[:2] == "40":
            return FailureClass.ROLLED_BACK
        if state is not None and state[:2] == "23":
            return FailureClass.STATEMENT
        return FailureClass.OUTCOME_UNKNOWN
    if state is None:
        lost = isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError))
        return FailureClass.DEAD_STREAM if lost else FailureClass.STATEMENT
    if state[:2] == _LOST_CONNECTION_CLASS or state in _LOST_CONNECTION or state == _STALE_PLAN:
        return FailureClass.DEAD_STREAM
    if state[:2] in _ROLLED_BACK_CLASSES or state in _ROLLED_BACK:
        return FailureClass.ROLLED_BACK
    return FailureClass.STATEMENT


#: What `IntegrityError.constraint` says for each unique constraint: the column, as
#: callers know it. PostgreSQL names the constraint and not the column.
_CONSTRAINT_COLUMNS = {
    "users_pkey": "users.user_id",
    "idx_users_token_hash": "users.token_hash",
    "chat_sessions_pkey": "chat_sessions.session_id",
    "dedup_embeddings_pkey": "dedup_embeddings.audit_id",
    "idx_audit_logs_write_id": "audit_logs.write_id",
    "idx_action_decisions_write_id": "action_decisions.write_id",
    "idx_mcp_discovery_write_id": "mcp_discovery.write_id",
}

_MISSING_TABLE = "42P01"
_RELATION_NAME = re.compile(r'"([^"]+)"')

#: SQLSTATE classes whose primary message names objects, limits and roles but never
#: a value from a row or the text of the statement.
_VALUE_FREE_CLASSES = frozenset({"08", "23", "25", "28", "3D", "40", "53", "55", "57", "58"})


def _describe(exc: psycopg.Error, phase: Phase) -> str:
    """What a message may say about a driver failure: no value, no SQL, no credential.

    Built from the parts known to be safe rather than by removing the unsafe ones. The
    server's DETAIL line quotes the row, a syntax error quotes the statement, a bad
    cast quotes the parameter and a malformed URL quotes the password, so only the
    primary message of `_VALUE_FREE_CLASSES` and the text of a connection failure
    are repeated.
    """
    kind = type(exc).__name__.lstrip("_")
    state = exc.sqlstate
    detail = ""
    if state is not None:
        if state[:2] in _VALUE_FREE_CLASSES or state == _MISSING_TABLE:
            detail = exc.diag.message_primary or ""
        kind = f"{state} {kind}"
    elif isinstance(exc, psycopg.OperationalError):
        detail = " ".join(str(exc).split())
    text = f"PostgreSQL {phase} failed: {kind}"
    return _redacted(f"{text}: {detail}" if detail else text)


_FAILURE_ATTRIBUTE = "_db_failure"


def _storage_error(exc: psycopg.Error, phase: Phase) -> StorageError:
    """A driver exception as the `app/db/errors.py` type callers catch.

    The class rides on the error as an attribute, which is also what tells a driver
    failure from a `StorageError` this module raised itself (`_failure_of`).
    """
    failure = _classify(exc, phase)
    message = _describe(exc, phase)
    error = StorageError(message)
    if failure is FailureClass.STATEMENT and exc.sqlstate is not None:
        if exc.sqlstate[:2] == "23":
            error = IntegrityError(_constraint_of(exc), message)
        elif exc.sqlstate == _MISSING_TABLE:
            named = _RELATION_NAME.search(exc.diag.message_primary or "")
            error = MissingRelationError(named.group(1) if named else "", message)
    setattr(error, _FAILURE_ATTRIBUTE, failure)
    return error


def _constraint_of(exc: psycopg.Error) -> Optional[str]:
    """`table.column` of a refused constraint, or its own name when it has no column."""
    diag = exc.diag
    if diag.column_name:
        return f"{diag.table_name}.{diag.column_name}"
    return _CONSTRAINT_COLUMNS.get(diag.constraint_name or "", diag.constraint_name)


def _failure_of(exc: BaseException) -> Optional[FailureClass]:
    """The class `_storage_error()` gave `exc`; None for an error of our own."""
    return getattr(exc, _FAILURE_ATTRIBUTE, None)


# STORY-008. The credential travels in the URL itself, so anything that quotes the
# URL in a message quotes the password unless it is stripped first.
# `app/config.py:_scheme_of()` solves the same problem by quoting the scheme alone;
# the guard needs one segment more, because a message that says "cannot reach the
# database at postgresql://" has not told the operator which database.
_REDACTED = "***"


def _safe_endpoint(url: str) -> str:
    """`scheme://host[:port]` -- no userinfo, no path, no query, no fragment.

    Everything a message is allowed to say about `DATABASE_URL`. The drop is
    positive rather than subtractive (build from the parts that are safe, never
    "remove the parts that are not"), so a URL shape nobody anticipated cannot
    smuggle a credential through: anything unparseable degrades to the scheme.
    """
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return "(unparseable DATABASE_URL)"

    if not parts.scheme:
        return "(unparseable DATABASE_URL)"

    # `hostname` and `port` are the parsed pieces; `netloc` would carry the
    # `user:password@` prefix straight into the message.
    host = parts.hostname or ""
    if not host:
        return f"{parts.scheme}://"
    return f"{parts.scheme}://{host}{f':{port}' if port else ''}"


def _redacted(message: str) -> str:
    """`message` without the database password, as configured or percent-decoded.

    Belt and braces: `_describe()` repeats only text that should not hold it. PRD-007
    Section 9 says the credential is "never logged, never echoed in error messages",
    which is too strong to leave to "should not".
    """
    try:
        parts = urlsplit(settings.DATABASE_URL)
        password = parts.password or parse_qs(parts.query).get("password", [""])[-1]
    except ValueError:
        return message
    for secret in {password, unquote(password)}:
        if secret:
            message = message.replace(secret, _REDACTED)
    return message


# What a server says when it answered and refused the login. The SQLSTATE class is 28,
# but psycopg has no SQLSTATE for a failed connection, only libpq's text, which quotes
# the server's (`FATAL:  password authentication failed for user "harness"`). A server
# configured for another language is missed; see `_classify_startup_failure` for why
# that is the harmless direction.
_AUTH_MARKERS = (
    "authentication failed",
    "no password supplied",
    "no pg_hba.conf entry",
    "is not permitted to log in",
    "permission denied",
)


def _classify_startup_failure(exc: Exception, endpoint: str) -> StorageError:
    """Which of the two boot-time failures this is, and what to tell an operator.

    **Unclassified failures fall to unreachable, never to auth.** The asymmetry
    is deliberate: telling an operator the endpoint is unreachable when the password
    was actually rejected costs them one wrong guess before they check it,
    while telling them the password was rejected during a real outage sends them to
    rotate a credential that was fine.
    """
    detail = _redacted(str(exc))
    haystack = detail.lower()

    if any(marker in haystack for marker in _AUTH_MARKERS):
        return DatabaseAuthError(
            endpoint,
            f"The user or password in DATABASE_URL was rejected by the database at "
            f"{endpoint}. The server answered; the credential did not authenticate. "
            "Check both, and that any special character in the password is "
            f"percent-encoded. Driver said: {detail}",
        )

    return DatabaseUnreachableError(
        endpoint,
        f"Cannot reach the database at {endpoint}. The application will not "
        "start: PRD-007 removed the local-file fallback deliberately, so there "
        "is nothing to degrade to. Check DATABASE_URL and that the endpoint is "
        f"reachable from this host. Driver said: {detail}",
    )


def check_database_reachable() -> None:
    """One round trip, at boot, so an unreachable database is not a runtime surprise.

    PRD-007 Section 7.7. `_shared_pool()` is lazy -- importing this module
    connects to nothing -- so without this the first contact with the database is
    whatever statement happens to run first, and for `insert_audit_log()` that is
    a write the query pipeline treats as fire-and-forget. An audit trail that
    silently stops recording is the failure this exists to prevent.

    *Every* boot-time failure comes out classified and legible, whatever raised it.
    """
    endpoint = _safe_endpoint(settings.DATABASE_URL)
    try:
        _select_one()
    except Exception as exc:  # noqa: BLE001 -- every failure is classified below
        raise _classify_startup_failure(exc, endpoint) from exc


def _select_one() -> None:
    with get_connection() as conn:
        conn.execute("SELECT 1")


# Closed vocabulary of `/ready` reasons (PRD-019 Section 7 F1). `check_ready()` never
# returns `draining`: the route adds it from the drain file (STORY-002).
READY_REASONS = ("breaker_open", "database_unreachable", "database_auth", "draining")


@dataclass(frozen=True)
class ReadyCheck:
    """What `check_ready()` found (PRD-019 D3, D5).

    `reason` is None when ready, else one of `READY_REASONS`. `breaker` is the
    state read, or "unknown" when it could not be read. `retry_after_seconds` is
    set only for `breaker_open`, and is at least 1.
    """

    reason: Optional[str]
    breaker: str
    retry_after_seconds: Optional[int] = None


# One probe at a time per process (PRD-019 F1.3). A probe stuck on a server that
# stopped answering is abandoned, not cancelled, and keeps the slot until its own
# timeout, so a stalled database never piles up statements behind `/ready`.
_ready_lock = threading.Lock()
_ready_executor: Optional[ThreadPoolExecutor] = None
_ready_future: Optional[Future] = None


def check_ready() -> ReadyCheck:
    """Runtime readiness: breaker in memory, then one bounded `SELECT 1` (PRD-019 D3, D5).

    **Zero driver calls while the breaker is not `closed`, and it never moves the
    breaker**: no `before()`, `record_success()` or `record_failure()`, no
    `_unit_of_work`, no retry. A load balancer polling this must not be able to
    open or close PRD-018's breaker. `open` and `half_open` both read as
    `breaker_open`.

    While closed, one statement runs on a single-slot executor under a deadline of
    `READY_DB_TIMEOUT_SECONDS`. A timed-out probe is left in flight (it still holds
    the slot) and later calls answer `database_unreachable` without submitting a
    second statement. Never raises; the detail goes to the log at WARNING, already
    redacted by `_classify_startup_failure`.
    """
    global _ready_executor, _ready_future
    breaker = "unknown"
    try:
        status = _storage_breaker.status()  # in-memory read; read at call time
        breaker = status.state
        if breaker != "closed":
            return ReadyCheck("breaker_open", breaker, max(1, int(status.retry_after_seconds or 1)))

        timeout = settings.READY_DB_TIMEOUT_SECONDS
        with _ready_lock:
            if _ready_future is not None and not _ready_future.done():
                logger.warning("readiness probe skipped: the previous SELECT 1 is still in flight")
                return ReadyCheck("database_unreachable", breaker)
            if _ready_executor is None:
                _ready_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ready-probe")
            future = _ready_executor.submit(_select_one)
            _ready_future = future

        try:
            future.result(timeout=timeout)
        except FutureTimeout:
            logger.warning("readiness probe exceeded %.2fs; abandoned in flight", timeout)
            return ReadyCheck("database_unreachable", breaker)
        except Exception as exc:  # noqa: BLE001 -- classified below
            classified = _classify_startup_failure(exc, _safe_endpoint(settings.DATABASE_URL))
            logger.warning("readiness probe failed: %s", classified)
            if isinstance(classified, DatabaseAuthError):
                return ReadyCheck("database_auth", breaker)
            return ReadyCheck("database_unreachable", breaker)
        return ReadyCheck(None, breaker)
    except Exception:  # noqa: BLE001 -- the contract is that this never raises
        logger.warning("readiness check failed unexpectedly")
        return ReadyCheck("database_unreachable", breaker)


def _reset_ready_probe_for_tests() -> None:
    """Drop the probe executor and any in-flight future (tests only)."""
    global _ready_executor, _ready_future
    with _ready_lock:
        if _ready_executor is not None:
            _ready_executor.shutdown(wait=False, cancel_futures=True)
        _ready_executor = None
        _ready_future = None


# PRD-018 D3, Section 6.3: which classes each kind may be retried on. In all but
# `OUTCOME_UNKNOWN` nothing was applied, so a replay cannot repeat an effect.
_NOTHING_APPLIED = frozenset(
    {FailureClass.NOT_SENT, FailureClass.DEAD_STREAM, FailureClass.ROLLED_BACK}
)
_RETRIED_ON: Mapping[StatementKind, frozenset[FailureClass]] = {
    StatementKind.READ: _NOTHING_APPLIED | {FailureClass.OUTCOME_UNKNOWN},
    StatementKind.IDEMPOTENT: _NOTHING_APPLIED | {FailureClass.OUTCOME_UNKNOWN},
    StatementKind.NON_IDEMPOTENT: _NOTHING_APPLIED,
}


def _retryable(kind: StatementKind, failure: FailureClass) -> bool:
    """Whether a unit of this kind may be run again after this failure (D3).

    Pure. `STATEMENT` is never retried (the server refused the statement; running
    it again refuses it again). `OUTCOME_UNKNOWN` is retried only when a replay is
    harmless.
    """
    return failure in _RETRIED_ON[kind]


def _retry_detail(exc: BaseException) -> str:
    """The failure text for a log line: credential-free, no SQL, no values, short."""
    return _redacted(str(exc))[:500]


_T = TypeVar("_T")


def _unit_of_work(
    name: str, kind: StatementKind, fn: Callable[[_Connection], _T]
) -> _T:
    """Run `fn(conn)` in one transaction, again if the failure proves that is safe.

    **The retry boundary of PRD-018 D1.** One attempt is one `get_connection()`
    block: one connection, one transaction, and `fn` run from its first statement.
    `_Connection` translates a failure and gives up a lost connection; it never
    retries, because from inside it a replay could repeat half a transaction. This
    is the only place a retry exists.

    **What is retried is decided by `_retryable(kind, class)` (D3).** `STATEMENT`
    failures, and `OUTCOME_UNKNOWN` on a `NON_IDEMPOTENT` unit, raise on the first
    attempt. Anything that is not a driver failure (our own `StorageError` such as
    `append_chat_message`'s ownership refusal, a `ValueError`, a `KeyError`) passes
    through untouched and unclassified.

    **Budget (D5).** At most `_RETRY_MAX_ATTEMPTS` runs, full-jitter waits, and no
    attempt *started* more than `_RETRY_START_DEADLINE_SECONDS` after the first.
    The deadline cannot cut a call that is already running; the connect and
    statement timeouts do that. The start check projects `now + delay`, so the loop
    never sleeps into a start it would then refuse. The last attempt's exception is
    what propagates, as the `__cause__` of a `StorageUnavailableError` carrying its
    message (see Breaker).

    **`fn` must be re-runnable.** Nothing it holds may survive an attempt: values
    that must be the same on every attempt (an id, a timestamp) are minted by the
    caller *before* the unit, and anything accumulated (ids, counts) is created
    inside `fn`. A deadlock or a serialization failure makes a second run ordinary,
    not only an outage.

    **Logs (AC 5).** One INFO line per retry. One WARNING when a retryable failure
    runs out of budget, and one when an infrastructure failure is refused a retry
    (`retry refused`: `NON_IDEMPOTENT` on `OUTCOME_UNKNOWN`). `STATEMENT`
    failures and our own `StorageError`s log nothing. The text goes through
    `_retry_detail()`: credential-free, no SQL, no parameters. Each retry and
    each final infrastructure failure also bumps a `storage_counters` count
    (PRD-018 D16): `retries` per retry, `exhausted` per operation (refused
    retries included).

    **Breaker (D6, D7).** `_storage_breaker.before()` runs first: open means a
    `StorageUnavailableError` with no connection touched. One `record_failure()` per
    *operation* whose final failure is an infrastructure class -- retry budget
    exhausted **or** a retry refused, counted once, never per attempt -- and one
    `record_success()` otherwise. `STATEMENT` failures and our own errors leave
    the count alone. Every infrastructure failure leaves as
    `StorageUnavailableError(str(exc)) from exc`, so it is a `StorageError`
    whose text is unchanged. `retry_after_seconds` is the breaker's remaining
    window once this failure has been recorded, or 1 while it is still closed.

    `init_db()` and `check_database_reachable()` never come here (D17): the boot
    guard keeps failing fast and loudly, with no retry or breaker in front of it.
    """
    breaker = _storage_breaker  # read once: a test may swap the instance
    try:
        breaker.before()
    except BreakerOpen as refused:
        raise StorageUnavailableError(
            f"Storage unavailable: the {refused.name} circuit breaker is open; "
            f"retry after {refused.retry_after_seconds} s.",
            retry_after_seconds=refused.retry_after_seconds,
        ) from refused
    first_started = _retry_clock()
    attempt = 1
    while True:
        try:
            with get_connection() as conn:
                result = fn(conn)
        except StorageError as exc:
            failure = _failure_of(exc)
            if failure is None:
                raise
            if failure is not FailureClass.STATEMENT:
                if _retryable(kind, failure):
                    delay: Optional[float] = None
                    reason: Optional[str] = None
                    if attempt >= _RETRY_MAX_ATTEMPTS:
                        reason = "max_attempts"
                    else:
                        delay = _retry_jitter(_RETRY_BACKOFF_CAPS_SECONDS[attempt - 1])
                        started_by = _retry_clock() + delay - first_started
                        if started_by > _RETRY_START_DEADLINE_SECONDS:
                            reason = "deadline"
                    if reason is None and delay is not None:
                        storage_counters.retry(name, failure.value)
                        logger.info(
                            "retry op=%s class=%s attempt=%d detail=%s",
                            name,
                            failure.value,
                            attempt,
                            _retry_detail(exc),
                        )
                        _retry_sleep(delay)
                        attempt += 1
                        continue
                    logger.warning(
                        "retry exhausted op=%s class=%s attempts=%d reason=%s detail=%s",
                        name,
                        failure.value,
                        attempt,
                        reason,
                        _retry_detail(exc),
                    )
                else:
                    logger.warning(
                        "retry refused op=%s class=%s kind=%s detail=%s",
                        name,
                        failure.value,
                        kind.value,
                        _retry_detail(exc),
                    )
                # One per operation ending in an infrastructure failure (budget spent
                # or retry refused), so it equals the `record_failure` calls (D16).
                storage_counters.exhausted(name, failure.value)
                breaker.record_failure(failure.value)
                retry_after = breaker.status().retry_after_seconds or 1
                raise StorageUnavailableError(
                    str(exc), retry_after_seconds=retry_after
                ) from exc
            raise
        breaker.record_success()
        return result


@dataclass(frozen=True)
class JournalView:
    """The journal as `storage_status()` reports it (PRD-018 Section 10).

    `open` is False when this process opened no journal (the zero shape).
    `headroom_bytes` is the admission reserve (workers x 64 KiB): admission is
    refused once `bytes > max_bytes - headroom_bytes`; it is not free bytes.
    `held_back_*` are entries/files kept on disk that this process will not retry.
    """

    open: bool
    entries: int
    bytes: int
    max_bytes: int
    headroom_bytes: int
    oldest_timestamp: Optional[str]
    draining: bool
    adopted_files: int
    held_back_entries: int
    held_back_files: int


@dataclass(frozen=True)
class StorageStatus:
    """What `GET /storage/status` and the admin Storage view serialize as is."""

    instance: str
    breaker: BreakerStatus
    journal: JournalView
    counters: CounterSnapshot


def storage_status() -> StorageStatus:
    """Breaker, journal and counters of this process (PRD-018 F8, D16).

    **Zero driver calls and never the pool**: it reads only in-memory state
    (the breaker's lock, the journal's mutex, the drainer's lock and the counter
    lock, none held across a driver call), so it answers while the database is
    stalled and while the breaker is open. Never raises.

    `draining` is true iff the drainer thread runs AND the breaker is closed AND
    some entry is not held back: while the breaker is open the drainer idles, and
    a held-back entry is never retried by this process.
    """
    from app.db import journal_drainer  # function-local: journal_drainer imports database

    breaker = _storage_breaker.status()  # one read: `breaker` and `draining` agree
    journal = audit_journal.current()
    if journal is None:
        view = JournalView(
            open=False,
            entries=0,
            bytes=0,
            max_bytes=settings.AUDIT_BUFFER_MAX_BYTES,
            headroom_bytes=settings.PIPELINE_MAX_WORKERS
            * audit_journal._JOURNAL_ENTRY_RESERVE_BYTES,
            oldest_timestamp=None,
            draining=False,
            adopted_files=0,
            held_back_entries=0,
            held_back_files=0,
        )
    else:
        snap = journal.status()
        held = journal_drainer.held_back()
        view = JournalView(
            open=True,
            entries=snap.entries,
            bytes=snap.bytes,
            max_bytes=snap.max_bytes,
            headroom_bytes=snap.headroom_bytes,
            oldest_timestamp=snap.oldest_timestamp,
            draining=journal_drainer.running()
            and breaker.state == "closed"
            and snap.entries - held > 0,
            adopted_files=snap.adopted_files,
            held_back_entries=held,
            held_back_files=snap.held_back_files,
        )
    return StorageStatus(
        instance=storage_counters.instance_id(),
        breaker=breaker,
        journal=view,
        counters=storage_counters.snapshot(),
    )


# The advisory lock `init_db()` holds: an arbitrary number, the same in every instance.
_SCHEMA_LOCK = 0x6861726E657373
_SCHEMA_TIMEOUT_SECONDS = 600.0

#: Table, its CREATE, the columns added since, and its indexes by name. In the order
#: `init_db()` runs them.
_SCHEMA: tuple[tuple[str, str, Mapping[str, str], Mapping[str, str]], ...] = (
    (
        "audit_logs",
        CREATE_AUDIT_LOGS_TABLE,
        AUDIT_LOGS_ADDED_COLUMNS,
        {
            "idx_audit_logs_dedup": CREATE_AUDIT_LOGS_DEDUP_INDEX,
            "idx_audit_logs_write_id": CREATE_AUDIT_LOGS_WRITE_ID_INDEX,
            "idx_audit_logs_stream_state": CREATE_AUDIT_LOGS_STREAM_STATE_INDEX,
        },
    ),
    (
        "users",
        CREATE_USERS_TABLE,
        USERS_ADDED_COLUMNS,
        {"idx_users_token_hash": CREATE_USERS_TOKEN_HASH_INDEX},
    ),
    (
        "chat_sessions",
        CREATE_CHAT_SESSIONS_TABLE,
        {},
        {"idx_chat_sessions_user_updated": CREATE_CHAT_SESSIONS_USER_INDEX},
    ),
    (
        "chat_messages",
        CREATE_CHAT_MESSAGES_TABLE,
        CHAT_MESSAGES_ADDED_COLUMNS,
        {"idx_chat_messages_session_id": CREATE_CHAT_MESSAGES_SESSION_INDEX},
    ),
    ("usage_daily", CREATE_USAGE_DAILY_TABLE, {}, {}),
    (
        "action_decisions",
        CREATE_ACTION_DECISIONS_TABLE,
        ACTION_DECISIONS_ADDED_COLUMNS,
        {
            "idx_action_decisions_user_ts": CREATE_ACTION_DECISIONS_USER_TS_INDEX,
            "idx_action_decisions_audit": CREATE_ACTION_DECISIONS_AUDIT_INDEX,
            "idx_action_decisions_write_id": CREATE_ACTION_DECISIONS_WRITE_ID_INDEX,
            "idx_action_decisions_link": CREATE_ACTION_DECISIONS_LINK_INDEX,
        },
    ),
    (
        "dedup_embeddings",
        CREATE_DEDUP_EMBEDDINGS_TABLE,
        {},
        {
            "idx_dedup_embeddings_scope": CREATE_DEDUP_EMBEDDINGS_SCOPE_INDEX,
            "idx_dedup_embeddings_ts": CREATE_DEDUP_EMBEDDINGS_TS_INDEX,
        },
    ),
    (
        "mcp_discovery",
        CREATE_MCP_DISCOVERY_TABLE,
        {},
        {
            "idx_mcp_discovery_write_id": CREATE_MCP_DISCOVERY_WRITE_ID_INDEX,
            "idx_mcp_discovery_user_ts": CREATE_MCP_DISCOVERY_USER_TS_INDEX,
        },
    ),
)


def init_db() -> None:
    """Create or migrate the schema -- and, first, prove the database answers.

    **The guard lives here rather than in each entry point on purpose.** Every
    boot path already calls this function and no other: `app/main.py`'s lifespan,
    `chat_ui/chat_ui/chat_ui.py` at import time (Reflex's api_transformer never
    runs the FastAPI lifespan), and `scripts/manage_users.py` in each command. A
    guard each caller had to remember to invoke would be forgotten by the fourth
    one, which is precisely the silent gap STORY-008 exists to close.

    `DB_BOOTSTRAP_ENABLED` is the one sanctioned way out, and it exists for the
    Docker builder stage alone: `reflex export` imports `chat_ui.chat_ui`, which
    lands here, and PRD Section 11 requires the build to succeed with no
    reachable database. See the setting's comment in `app/config.py` for why it
    gates the schema work too and not just the probe.

    **One transaction builds the whole schema.** DDL is transactional in PostgreSQL,
    so a boot lands the whole shape or none of it.

    **One instance at a time.** `CREATE TABLE IF NOT EXISTS` is not safe against
    itself: two instances booting together both find no table, both create it, and
    the loser dies on a duplicate key in `pg_type`. This function runs at import
    time, so that is a container that does not boot. The advisory lock makes the
    second instance wait for the first one's commit, after which it finds nothing to
    do. The lock ends with the transaction, so a killed instance cannot keep it.

    **In steady state it issues no DDL.** It runs on every start and every Reflex hot
    reload, while other instances serve traffic, and even a `CREATE INDEX IF NOT
    EXISTS` that has nothing to create locks its table against writes first. So the
    catalog is read once and only what is missing is issued. When something *is*
    missing on a large table, that statement may take long; the transaction gets
    `_SCHEMA_TIMEOUT_SECONDS` instead of the normal statement timeout.

    **Order.** Each table's CREATE, then its added columns, then its indexes: on a
    database from before a column existed, an index on that column fails until the
    column does. The added columns are the mappings in `app/db/models.py`, each
    nullable or with a default, so existing rows are not rewritten.

    PRD-024 STORY-005 ends the block with the `dedup_embeddings` retention
    (D5, F5, T6): with `DUPLICATE_SEMANTIC_MODE` off, `DELETE FROM
    dedup_embeddings` empties the table; otherwise a global sweep deletes rows
    older than `_DEDUP_EMBEDDING_RETENTION`. It rides the same transaction and the
    same `DB_BOOTSTRAP_ENABLED` gate, and the off path reads no clock.

    PRD-025 STORY-003 adds five nullable `audit_logs` columns through the same
    added-columns pass, and `idx_audit_logs_stream_state` after it: no
    backfill, and a second boot issues no `ALTER`.

    PRD-025 STORY-005 (F7, D13): with `AUDIT_STREAM_WRITE_AHEAD` on, the block
    then marks stale `open` rows `incomplete`, skipping any row another
    transaction holds, so a boot never waits on live traffic. Off issues no
    statement and reads no clock.
    """
    if not settings.DB_BOOTSTRAP_ENABLED:
        return

    check_database_reachable()
    swept = 0
    with get_connection() as conn:
        conn.allow(_SCHEMA_TIMEOUT_SECONDS)
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (_SCHEMA_LOCK,))
        existing = _existing_schema(conn)
        for table, create, added_columns, indexes in _SCHEMA:
            if table not in existing:
                conn.execute(create)
            _add_missing_columns(conn, table, added_columns)
            for index, create_index in indexes.items():
                if index not in existing:
                    conn.execute(create_index)
        # PRD-024 STORY-005 (D5, F5, T6): retention at boot. Off purges the
        # whole table, so a deployment that turns the feature off keeps no
        # embeddings of users' prompts; any other mode sweeps by age across
        # all users.
        if settings.DUPLICATE_SEMANTIC_MODE == "off":
            conn.execute("DELETE FROM dedup_embeddings")
        else:
            cutoff = (
                datetime.now(timezone.utc) - _DEDUP_EMBEDDING_RETENTION
            ).strftime(_TIMESTAMP_FORMAT)
            # SKIP LOCKED: a row another instance is pruning at this moment is going
            # away anyway, and waiting for it could deadlock with that prune, which
            # here would be a container that does not boot.
            conn.execute(
                "DELETE FROM dedup_embeddings WHERE audit_id IN ("
                "SELECT audit_id FROM dedup_embeddings WHERE timestamp < %s"
                " FOR UPDATE SKIP LOCKED)",
                (cutoff,),
            )
        # PRD-025 STORY-005 (F7, D13): the boot sweep. A row it skips is caught
        # by the drainer's next sweep.
        if settings.AUDIT_STREAM_WRITE_AHEAD:
            swept = _sweep_stale_stream_rows(
                conn, _stale_stream_cutoff(), STALE_STREAM_ERROR, skip_locked=True
            )
    _report_swept(swept)  # only after the commit


def _existing_schema(conn: _Connection) -> set[str]:
    """The names of this schema's tables and indexes. Both share one namespace."""
    rows = conn.execute(
        "SELECT relname FROM pg_class "
        "WHERE relnamespace = current_schema()::regnamespace AND relkind IN ('r', 'p', 'i')"
    )
    return {row["relname"] for row in rows}


def _add_missing_columns(
    conn: _Connection, table: str, columns: Mapping[str, str]
) -> None:
    """Brings a pre-existing `table` up to the current schema.

    Additive only: existing rows keep their data and take the column default. The
    read and the write are safe together because `init_db()` holds the schema lock.
    The pre-check is what makes a steady-state boot issue no `ALTER`, which would
    lock the table against everyone; `IF NOT EXISTS` is for a column someone added
    by hand in between.
    """
    if not columns:
        return
    existing = {
        row["attname"]
        for row in conn.execute(
            "SELECT attname FROM pg_attribute "
            "WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped",
            (table,),
        )
    }
    for name, ddl in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {ddl}")


# Appended to a keyed insert (PRD-018 D4, STORY-004). `DO NOTHING` makes a replay
# of a landed write a no-op rather than a second row; `RETURNING id` hands back
# the new row's id on the healthy path in the same round trip as the INSERT. On
# a conflict `RETURNING` yields no row, and the caller falls back to one
# `SELECT id ... WHERE write_id = %s` (orchestrator decision, STORY-004).
_ON_WRITE_ID_CONFLICT = " ON CONFLICT(write_id) DO NOTHING RETURNING id"

# Appended to an insert with no key to conflict on.
_RETURNING_ID = " RETURNING id"

# The columns an audit insert names, in order (PRD-025 D2): written once, so
# the statement and anything derived from it cannot name different columns.
# `_insert_audit_row`'s value tuple is in this order; `id` is the database's.
_AUDIT_LOG_INSERT_COLUMNS = (
    "timestamp", "user_id", "device", "prompt_hash", "prompt_preview",
    "response_hash", "response_preview", "model_used", "tokens_used",
    "was_duplicate_blocked", "suspicious_pattern", "success", "error_message",
    "pii_detected_input", "pii_detected_output", "pii_entities",
    "role", "denied_permission", "session_id", "dedup_key",
    "pattern_role", "pattern_action", "profile",
    "ingress", "message_count", "input_tokens", "output_tokens",
    "streamed", "has_tool_calls", "conversation_key", "limit_exceeded",
    "ignored_params", "write_id",
    "provider", "upstream_model", "provider_trust",
    "pii_input_relaxed", "usage_estimated",
    "streamed_realtime", "reasoning_shown",
    "stream_redaction_divergence", "completion_id",
    "request_id", "attempt", "route_model", "fallback_reason",
    "skipped_providers", "cache_read_tokens", "cache_write_tokens",
    "semantic_outcome", "semantic_match_id", "semantic_similarity",
    "stream_state", "released_at", "stream_owner", "reasoning_hash", "reasoning_chars",
)

_INSERT_AUDIT_LOG_SQL = (
    f"INSERT INTO audit_logs ({', '.join(_AUDIT_LOG_INSERT_COLUMNS)}) "
    f"VALUES ({', '.join(['%s'] * len(_AUDIT_LOG_INSERT_COLUMNS))})"
)

# What the close leaves as the write-ahead row had it (PRD-025 D2, 6.4): the
# key, the release instant and the process that released.
_CLOSE_KEPT_COLUMNS = frozenset({"write_id", "released_at", "stream_owner"})

# Appended to a keyed insert of a `closed` row, and of no other (PRD-025 D2,
# 6.4): the final values replace an `open` or `incomplete` row. The WHERE leaves
# a `closed` row and a row outside the stream states as they are, so a replay is
# still a no-op, and like a conflict under DO NOTHING it returns no row. Under
# READ COMMITTED the update waits for an uncommitted insert of the same key and
# re-reads the row it locks, so no order of the two writers loses the close.
_ON_WRITE_ID_CLOSE = (
    " ON CONFLICT(write_id) DO UPDATE SET "
    + ", ".join(
        f"{column} = excluded.{column}"
        for column in _AUDIT_LOG_INSERT_COLUMNS
        if column not in _CLOSE_KEPT_COLUMNS
    )
    + " WHERE excluded.stream_state = 'closed'"
    " AND audit_logs.stream_state IN ('open', 'incomplete')"
    " RETURNING id"
)


def _keyed_kind(write_ids: Sequence[Optional[str]]) -> StatementKind:
    """The kind of an audit insert, chosen per call (PRD-018 D4, STORY-004).

    `IDEMPOTENT` only when every row carries a `write_id`: then a replay meets
    `ON CONFLICT(write_id) DO NOTHING` and reads the first attempt's id back.
    One row without a key (a test, a script) makes the whole unit
    `NON_IDEMPOTENT`, because a replay after `OUTCOME_UNKNOWN` would land that
    row twice. Pure. Empty input is `NON_IDEMPOTENT` (no caller passes it:
    `insert_action_decisions([])` returns before the unit).
    """
    if write_ids and all(write_id is not None for write_id in write_ids):
        return StatementKind.IDEMPOTENT
    return StatementKind.NON_IDEMPOTENT


def _keyed_row_id(conn: _Connection, table: str, cursor: Any, write_id: str) -> int:
    """The id of the row a keyed INSERT ... RETURNING id left for `write_id`.

    PRD-018 D4, STORY-004. PRD 6.4 first said "SELECT rather than RETURNING";
    the orchestrator reversed it so the healthy path costs no extra round trip
    (PRD Section 11): `RETURNING id` answers a fresh insert, and only when it
    yields no row -- a conflict, i.e. a replay -- does one `SELECT id ... WHERE
    write_id = %s` run, on the same connection and so inside the same
    transaction. It is a second statement and not a CTE on purpose: a conflict with
    a row another transaction has just committed is only visible to a statement that
    starts after it.
    """
    row = cursor.fetchone()
    if row is None:
        row = conn.execute(
            f"SELECT id FROM {table} WHERE write_id = %s", (write_id,)
        ).fetchone()
    if row is None:
        # Cannot happen: either the insert or an earlier attempt left the row.
        # Failing closed beats handing back a guess. Not driver text, so
        # _unit_of_work does not classify or retry it.
        raise StorageError(f"{table}: no row for its write_id after the insert")
    return row["id"]


def _insert_audit_row(conn: _Connection, entry: AuditLog) -> int:
    """One audit row on `conn`; its id. Keyed by `entry.write_id` when present (D4).

    Keyed: `ON CONFLICT(write_id) DO NOTHING RETURNING id`, then, only when
    that returned no row (a replay), `SELECT id ... WHERE write_id = %s` on the
    same connection (see `_keyed_row_id`), so the id is the row's whichever
    attempt inserted it. Unkeyed:
    a plain INSERT (`write_id` NULL, no `ON CONFLICT`) and its `RETURNING id`.

    A keyed `closed` row (PRD-025 D2) takes `_ON_WRITE_ID_CLOSE` instead: it
    overwrites the `open` or `incomplete` row under its key, and reads the id
    back the same way when the row there is already final.
    """
    keyed = entry.write_id is not None
    if not keyed:
        suffix = _RETURNING_ID
    elif entry.stream_state == "closed":
        suffix = _ON_WRITE_ID_CLOSE
    else:
        suffix = _ON_WRITE_ID_CONFLICT
    cursor = conn.execute(
        _INSERT_AUDIT_LOG_SQL + suffix,
        (
            entry.timestamp,
            entry.user_id,
            entry.device,
            entry.prompt_hash,
            entry.prompt_preview,
            entry.response_hash,
            entry.response_preview,
            entry.model_used,
            entry.tokens_used,
            int(entry.was_duplicate_blocked),
            entry.suspicious_pattern,
            int(entry.success),
            entry.error_message,
            int(entry.pii_detected_input),
            int(entry.pii_detected_output),
            entry.pii_entities,
            entry.role,
            entry.denied_permission,
            entry.session_id,
            entry.dedup_key,
            entry.pattern_role,
            entry.pattern_action,
            entry.profile,
            entry.ingress,
            entry.message_count,
            entry.input_tokens,
            entry.output_tokens,
            int(entry.streamed),
            int(entry.has_tool_calls),
            entry.conversation_key,
            entry.limit_exceeded,
            entry.ignored_params,
            entry.write_id,
            entry.provider,
            entry.upstream_model,
            entry.provider_trust,
            int(entry.pii_input_relaxed),
            int(entry.usage_estimated),
            int(entry.streamed_realtime),
            int(entry.reasoning_shown),
            int(entry.stream_redaction_divergence),
            entry.completion_id,
            entry.request_id,
            entry.attempt,
            entry.route_model,
            entry.fallback_reason,
            entry.skipped_providers,
            entry.cache_read_tokens,
            entry.cache_write_tokens,
            entry.semantic_outcome,
            entry.semantic_match_id,
            entry.semantic_similarity,
            entry.stream_state,
            entry.released_at,
            entry.stream_owner,
            entry.reasoning_hash,
            entry.reasoning_chars,
        ),
    )
    if keyed:
        return _keyed_row_id(conn, "audit_logs", cursor, entry.write_id)
    return cursor.fetchone()["id"]


def insert_audit_log(entry: AuditLog) -> int:
    """Write one audit row and return its id.

    **Per-call kind (PRD-018 D4, STORY-004).** A row that carries a `write_id`
    is `IDEMPOTENT`: retried on every infrastructure failure class, and a replay
    of a landed commit meets `ON CONFLICT(write_id) DO NOTHING` and returns the
    same id as the first attempt (`RETURNING id`, or one `SELECT` on conflict;
    PRD 6.4's "SELECT rather than RETURNING" was reversed so the healthy path
    adds no round trip). A row without one is `NON_IDEMPOTENT`, exactly as
    before: an `OUTCOME_UNKNOWN` commit is never replayed, because a second
    INSERT would be a second audit row. `log_query` always keys.

    A `closed` row (PRD-025 D2) overwrites the `open` or `incomplete` row under
    its `write_id`; replayed, it meets its own `closed` row, writes nothing and
    returns the same id, so it stays `IDEMPOTENT`.
    """

    def _op(conn: _Connection) -> int:
        return _insert_audit_row(conn, entry)

    return _unit_of_work("insert_audit_log", _keyed_kind([entry.write_id]), _op)


# PRD-024 D3, Risk 6: the prior-query predicates, shared with the semantic tier.
# find_semantic_candidates interpolates this text; the five columns exist only
# on audit_logs, so it is unambiguous in that JOIN. find_duplicate_timestamp
# below keeps its own literal of the same predicates, in the same order, because
# two source-scanning tests read it verbatim (the overlay parity test in
# tests/test_db_resilience_overlay.py and the SQL snapshot in tests/test_db.py).
# tests/test_semantic_storage.py pins this text as contained in that literal and
# in the SQL the semantic lookup runs, so editing one place alone fails there.
# audit_journal._is_prior_query mirrors the exact tier only (PRD-018 D12).
_PRIOR_QUERY_PREDICATES = (
    "success = 1 "
    "AND was_duplicate_blocked = 0 "
    "AND denied_permission IS NULL "
    "AND (pattern_action IS NULL OR pattern_action <> 'flag') "
    "AND limit_exceeded IS NULL"
)

# PRD-024 D5, F5, T6: how long an embedding is kept, the 24 h duplicate window
# plus 1 h of slack. insert_dedup_embedding prunes the writer's own rows past it
# and init_db sweeps every user's rows past it.
_DEDUP_EMBEDDING_RETENTION = timedelta(hours=25)

_FIND_SEMANTIC_CANDIDATES_SQL = f"""
    SELECT e.audit_id, a.timestamp, e.embedding, e.veto_hash
    FROM dedup_embeddings e
    JOIN audit_logs a ON a.id = e.audit_id
    WHERE e.user_id = %s AND e.context_hash = %s AND e.model_version = %s
      AND e.timestamp >= %s
      AND a.user_id = e.user_id
      AND {_PRIOR_QUERY_PREDICATES}
    ORDER BY e.timestamp DESC, e.audit_id DESC
    LIMIT %s
"""


def find_duplicate_timestamp(user_id: str, dedup_key: str, since: str) -> Optional[str]:
    def _op(conn: _Connection) -> Optional[str]:
        # PRD-018 D12, Risk 6: audit_journal._is_prior_query is this WHERE
        # clause over the journal's pending rows (the duplicate overlay). Any
        # exclusion added here must be added there, in the same order; the
        # parity test in tests/test_db_resilience_overlay.py fails otherwise.
        # Only a row with a real verdict is a prior query: it reached the model,
        # or a content check blocked it (PRD-009 F4, D1). Failures (success = 0,
        # the output-redaction arm included, T6), policy denials (D1) and
        # duplicate blocks (D3: a blocked row must not chain the window) are
        # excluded. denied_permission is nullable, hence IS NULL, not = ''.
        # Scoped to the caller (PRD-009 F5): another user's row never counts, so
        # nobody can poison a colleague's window (T2); N accounts may each send
        # a prompt once per window, accepted and left to PRD-013 (T1).
        # Matches on dedup_key (PRD-009 STORY-007, Section 6.3), served by
        # idx_audit_logs_dedup. The evidence column is still written but no longer
        # read here: it is what /audit reports (D5). A pre-PRD row has a NULL key
        # and never matches, since NULL = %s is never true -- a one-off gap of at
        # most 24h after deploy, accepted (D6, T8, Risk 3).
        # A pattern *flag* row (PRD-011 D6) is excluded too: it is not a
        # verdict, because the request it records went on to redaction and
        # upstream. The prior query is that request's own success row, which
        # carries the same key. Counting the flag row would make a flagged
        # request that then failed upstream a "duplicate" of an attempt nobody
        # answered. NULL passes -- every row written before PRD-011 -- and a
        # block row passes, as a content verdict (PRD-009 F4).
        # A usage-limit refusal (PRD-013 D6) is excluded too. It is success = 1
        # because a verdict was reached, but the verdict is about the caller's
        # spend, not the prompt, and the prompt never reached the model.
        # Counting it would hold a prompt refused for budget today as a
        # duplicate when it is sent again tomorrow. NULL passes, so every row
        # written before PRD-013 behaves as before (PRD-013 Risk 5).
        row = conn.execute(
            """
            SELECT timestamp FROM audit_logs
            WHERE user_id = %s AND dedup_key = %s AND timestamp >= %s
              AND success = 1
              AND was_duplicate_blocked = 0
              AND denied_permission IS NULL
              AND (pattern_action IS NULL OR pattern_action <> 'flag')
              AND limit_exceeded IS NULL
            ORDER BY timestamp ASC
            LIMIT 1
            """,
            (user_id, dedup_key, since),
        ).fetchone()
        return row["timestamp"] if row is not None else None

    return _unit_of_work("find_duplicate_timestamp", StatementKind.READ, _op)


def find_semantic_candidates(
    user_id: str, context_hash: str, model_version: str, since: str, limit: int
) -> list[Candidate]:
    """The caller's prior embedded rows inside the window, newest first (PRD-024 6.3).

    Scope never widens (D3): the caller's own rows (`e.user_id` and the audit
    row's agree), the same `context_hash` and `model_version`, at or after
    `since`, and only rows that pass the exact tier's prior-query predicates
    (`_PRIOR_QUERY_PREDICATES`). The predicates are evaluated on the JOINed
    audit row, not on a copy, so a row `mark_audit_log_failed` flips to
    `success = 0` after its embedding was written leaves the result at once
    (D4), and an embedding whose audit row is gone matches nothing.

    No catch: a `StorageError` propagates and the caller fails closed as the
    exact tier does (D13). `embedding` and `veto_hash` are never logged.
    """

    def _op(conn: _Connection) -> list[Candidate]:
        rows = conn.execute(
            _FIND_SEMANTIC_CANDIDATES_SQL,
            (user_id, context_hash, model_version, since, limit),
        ).fetchall()
        return [
            Candidate(
                audit_id=row["audit_id"],
                timestamp=row["timestamp"],
                embedding=bytes(row["embedding"]),
                veto_hash=row["veto_hash"],
            )
            for row in rows
        ]

    return _unit_of_work("find_semantic_candidates", StatementKind.READ, _op)


def list_semantic_shadow_rows(
    since: Optional[str] = None, until: Optional[str] = None
) -> list[SemanticShadowRow]:
    """Requests the semantic tier recorded as `shadow` or `vetoed` (PRD-024 F7).

    One row per request: a fallback chain writes one audit row per attempt, all
    with the same `semantic_*` values, so only the highest `id` of a
    `request_id`'s flagged rows is kept (the window is not applied inside the
    subquery, so a chain straddling `since` is still counted once). Rows with no
    `request_id` are each their own request. `since` is inclusive and `until`
    exclusive, compared as text against the stored `...Z` timestamps. The
    matched row's preview comes from a LEFT JOIN: a matched row that is gone
    yields `match_preview=None`. Embeddings and `veto_hash` are never read.
    """
    clauses = ["a.semantic_outcome IN ('shadow', 'vetoed')"]
    params: list[str] = []
    if since is not None:
        clauses.append("a.timestamp >= %s")
        params.append(since)
    if until is not None:
        clauses.append("a.timestamp < %s")
        params.append(until)
    clauses.append(
        "(a.request_id IS NULL OR a.id = (SELECT MAX(x.id) FROM audit_logs x "
        "WHERE x.request_id = a.request_id "
        "AND x.semantic_outcome IN ('shadow', 'vetoed')))"
    )
    where = " AND ".join(clauses)

    def _op(conn: _Connection) -> list[SemanticShadowRow]:
        rows = conn.execute(
            "SELECT a.id, a.timestamp, a.user_id, a.profile, "
            "a.semantic_outcome, a.semantic_similarity, a.semantic_match_id, "
            "a.prompt_preview, m.prompt_preview AS match_preview "
            "FROM audit_logs a LEFT JOIN audit_logs m "
            "ON m.id = a.semantic_match_id "
            f"WHERE {where} ORDER BY a.timestamp, a.id",
            tuple(params),
        ).fetchall()
        return [
            SemanticShadowRow(
                audit_id=row["id"],
                timestamp=row["timestamp"],
                user_id=row["user_id"],
                profile=row["profile"],
                outcome=row["semantic_outcome"],
                similarity=row["semantic_similarity"],
                match_id=row["semantic_match_id"],
                prompt_preview=row["prompt_preview"],
                match_preview=row["match_preview"],
            )
            for row in rows
        ]

    return _unit_of_work("list_semantic_shadow_rows", StatementKind.READ, _op)


def insert_dedup_embedding(
    audit_id: int,
    user_id: str,
    context_hash: str,
    timestamp: str,
    model_version: str,
    veto_hash: str,
    embedding: bytes,
) -> None:
    """Store one embedding and prune the writer's expired ones (PRD-024 D5, F5).

    A plain INSERT: a second row for the same `audit_id` raises instead of
    replacing. The prune deletes only this `user_id`'s rows older than
    `_DEDUP_EMBEDDING_RETENTION` before the row's own `timestamp`; another
    user's rows are never touched. The cutoff derives from the argument, not
    from a clock, and is computed before the unit so a retry reuses it (a
    malformed `timestamp` raises `ValueError`: a caller bug). Both statements
    run in one transaction, so a failed prune rolls the INSERT back.

    No catch: a `StorageError` propagates and the caller fails open (D13).
    `embedding` and `veto_hash` are never logged.
    """
    cutoff = (
        datetime.strptime(timestamp, _TIMESTAMP_FORMAT) - _DEDUP_EMBEDDING_RETENTION
    ).strftime(_TIMESTAMP_FORMAT)

    def _op(conn: _Connection) -> None:
        conn.execute(
            """
            INSERT INTO dedup_embeddings
                (audit_id, user_id, context_hash, timestamp, model_version,
                 veto_hash, embedding)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (audit_id, user_id, context_hash, timestamp, model_version,
             veto_hash, embedding),
        )
        conn.execute(
            "DELETE FROM dedup_embeddings WHERE user_id = %s AND timestamp < %s",
            (user_id, cutoff),
        )

    return _unit_of_work(
        "insert_dedup_embedding", StatementKind.NON_IDEMPOTENT, _op
    )


def mark_audit_log_failed(audit_id: int, error_message: str) -> None:
    """Flip one audit row to `success = 0` with `error_message` (PRD-017 D8).

    The caller is `query_pipeline` after `action_audit.record()` failed: the
    success row was written first (`record()` needs its id), so a retry would
    be held as a duplicate. `find_duplicate_timestamp` counts only `success = 1`
    rows, so this restores the retry. It touches those two columns of that one
    row and nothing else; an unknown id updates nothing and raises nothing.
    Raises `StorageError` like every function here; the caller treats it as
    best effort.
    """

    def _op(conn: _Connection) -> None:
        conn.execute(
            "UPDATE audit_logs SET success = 0, error_message = %s WHERE id = %s",
            (error_message, audit_id),
        )

    return _unit_of_work("mark_audit_log_failed", StatementKind.IDEMPOTENT, _op)


# PRD-025 F7: what a swept row says about itself. Fixed text, never an exception's.
STALE_STREAM_ERROR = (
    "stream not closed: the process ended or stalled after release (write-ahead row)"
)


def _stale_stream_cutoff() -> str:
    """Now minus `AUDIT_STREAM_STALE_SECONDS` (PRD-025 D5), as `released_at` is written."""
    return (
        datetime.now(timezone.utc)
        - timedelta(seconds=settings.AUDIT_STREAM_STALE_SECONDS)
    ).strftime(_TIMESTAMP_FORMAT)


def _sweep_stale_stream_rows(
    conn: _Connection, cutoff: str, message: str, *, skip_locked: bool = False
) -> int:
    """Mark `open` rows released before `cutoff` as `incomplete`; return how many.

    PRD-025 F7, D5, Section 6.3. It writes `stream_state` and `error_message` and
    nothing else. `released_at` is compared as text, so it must be written in
    `_TIMESTAMP_FORMAT`; an `open` row without one is never matched.

    A plain UPDATE that waited for a row lock re-checks its WHERE on the committed
    row (READ COMMITTED), so a row closed meanwhile stays closed and two sweeps
    never both count one. `skip_locked` leaves a held row for a later sweep
    instead of waiting for it.
    """
    stale = "stream_state = 'open' AND released_at < %s"
    if skip_locked:
        stale = f"id IN (SELECT id FROM audit_logs WHERE {stale} FOR UPDATE SKIP LOCKED)"
    return conn.execute(
        f"UPDATE audit_logs SET stream_state = 'incomplete', error_message = %s WHERE {stale}",
        (message, cutoff),
    ).rowcount


def _report_swept(count: int) -> None:
    """Count and log a sweep that changed rows (PRD-025 D5); silent otherwise."""
    if count > 0:
        storage_counters.stream_rows_swept(count)
        logger.info("stale stream sweep marked incomplete rows=%d", count)


def sweep_stale_stream_rows(cutoff: str, message: str) -> int:
    """Run the stale-stream sweep and return the rows it changed (PRD-025 F7, D5).

    Not gated: callers hold `AUDIT_STREAM_WRITE_AHEAD`.

    `IDEMPOTENT`: a replay matches nothing already swept. The count is that of the
    attempt that committed, so a COMMIT that landed but whose answer was lost
    makes the retry return 0: the counter and the log under-report, and never
    count a row twice. The rows are right either way.
    """

    def _op(conn: _Connection) -> int:
        return _sweep_stale_stream_rows(conn, cutoff, message)

    swept = _unit_of_work("sweep_stale_stream_rows", StatementKind.IDEMPOTENT, _op)
    _report_swept(swept)
    return swept


def _row_to_audit_log(row: Mapping[str, Any]) -> AuditLog:
    """Map one audit row onto `AuditLog`, by column name.

    Annotated as a `Mapping`, not `_Row`, because it takes both: `_Row` for a
    row off the wire, and the plain `dict` `summary_snapshot()` decodes out of
    `json_agg(...)` (STORY-010). Every access below is `row["name"]` and
    nothing else, so one mapper serves both shapes -- which is the point. A
    second mapper for the batched path is exactly how the two would drift, and
    AC 5 is that they agree figure for figure.

    The `bool(...)` coercions are load-bearing on both paths: the flags are BIGINT
    columns and come back as 0 and 1.
    """
    return AuditLog(
        id=row["id"],
        timestamp=row["timestamp"],
        user_id=row["user_id"],
        device=row["device"],
        prompt_hash=row["prompt_hash"],
        prompt_preview=row["prompt_preview"],
        response_hash=row["response_hash"],
        response_preview=row["response_preview"],
        model_used=row["model_used"],
        tokens_used=row["tokens_used"],
        was_duplicate_blocked=bool(row["was_duplicate_blocked"]),
        suspicious_pattern=row["suspicious_pattern"],
        success=bool(row["success"]),
        error_message=row["error_message"],
        pii_detected_input=bool(row["pii_detected_input"]),
        pii_detected_output=bool(row["pii_detected_output"]),
        pii_entities=row["pii_entities"],
        role=row["role"],
        denied_permission=row["denied_permission"],
        session_id=row["session_id"],
        dedup_key=row["dedup_key"],
        pattern_role=row["pattern_role"],
        pattern_action=row["pattern_action"],
        profile=row["profile"],
        ingress=row["ingress"],
        message_count=row["message_count"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
        streamed=bool(row["streamed"]),
        has_tool_calls=bool(row["has_tool_calls"]),
        conversation_key=row["conversation_key"],
        limit_exceeded=row["limit_exceeded"],
        ignored_params=row["ignored_params"],
        write_id=row["write_id"],
        provider=row["provider"],
        upstream_model=row["upstream_model"],
        provider_trust=row["provider_trust"],
        pii_input_relaxed=bool(row["pii_input_relaxed"]),
        usage_estimated=bool(row["usage_estimated"]),
        streamed_realtime=bool(row["streamed_realtime"]),
        reasoning_shown=bool(row["reasoning_shown"]),
        stream_redaction_divergence=bool(row["stream_redaction_divergence"]),
        completion_id=row["completion_id"],
        request_id=row["request_id"],
        attempt=row["attempt"],
        route_model=row["route_model"],
        fallback_reason=row["fallback_reason"],
        skipped_providers=row["skipped_providers"],
        cache_read_tokens=row["cache_read_tokens"],
        cache_write_tokens=row["cache_write_tokens"],
        stream_state=row["stream_state"],
        released_at=row["released_at"],
        stream_owner=row["stream_owner"],
        reasoning_hash=row["reasoning_hash"],
        reasoning_chars=row["reasoning_chars"],
    )


def get_audit_log(audit_id: int) -> Optional[AuditLog]:
    def _op(conn: _Connection) -> Optional[AuditLog]:
        row = conn.execute(
            "SELECT * FROM audit_logs WHERE id = %s", (audit_id,)
        ).fetchone()
        if row is None:
            return None
        return _row_to_audit_log(row)

    return _unit_of_work("get_audit_log", StatementKind.READ, _op)


def _audit_filter(
    user_id: Optional[str],
    completion_id: Optional[str],
    request_id: Optional[str] = None,
    stream_state: Optional[str] = None,
) -> tuple[str, list[Any]]:
    """The WHERE clause and bound values of the audit readers.

    PRD-021 F7: `completion_id` is an exact match (no LIKE, no prefix), a bound
    value like `user_id`; the clause text is fixed and no caller text reaches
    the SQL. The two filters combine with AND. With neither, the clause is
    empty and the statements are today's.

    PRD-022 F8 / D10: `request_id` is the same kind of filter, an exact bound
    match ANDed with the others.

    PRD-025 F8: and so is `stream_state`; NULL rows match no value.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append("user_id = %s")
        params.append(user_id)
    if completion_id is not None:
        clauses.append("completion_id = %s")
        params.append(completion_id)
    if request_id is not None:
        clauses.append("request_id = %s")
        params.append(request_id)
    if stream_state is not None:
        clauses.append("stream_state = %s")
        params.append(stream_state)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    return where, params


def count_audit_logs(
    user_id: Optional[str] = None,
    completion_id: Optional[str] = None,
    request_id: Optional[str] = None,
    stream_state: Optional[str] = None,
) -> int:
    where, params = _audit_filter(user_id, completion_id, request_id, stream_state)

    def _op(conn: _Connection) -> int:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM audit_logs{where}", tuple(params)
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_audit_logs", StatementKind.READ, _op)


# `timestamp` has second resolution, so rows of one second tie, and PostgreSQL returns
# ties in no fixed order. The id settles it, in the order the rows were written.
_NEWEST_FIRST = "timestamp DESC, id ASC"


def list_audit_logs(
    limit: int = 100,
    user_id: Optional[str] = None,
    completion_id: Optional[str] = None,
    request_id: Optional[str] = None,
    stream_state: Optional[str] = None,
) -> list[AuditLog]:
    where, params = _audit_filter(user_id, completion_id, request_id, stream_state)

    def _op(conn: _Connection) -> list[AuditLog]:
        rows = conn.execute(
            f"SELECT * FROM audit_logs{where} ORDER BY {_NEWEST_FIRST} LIMIT %s",
            tuple(params) + (limit,),
        ).fetchall()
        return [_row_to_audit_log(row) for row in rows]

    return _unit_of_work("list_audit_logs", StatementKind.READ, _op)


def count_blocked_duplicates() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE was_duplicate_blocked = 1"
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_blocked_duplicates", StatementKind.READ, _op)


# PRD-011 D6: what "blocked as suspicious" means, written once and shared by
# `count_blocked_suspicious()` and `_SUMMARY_SQL`'s `blocked_suspicious`, so the
# two figures cannot drift apart. A flag row carries a pattern but was not
# blocked, so it is excluded. A NULL action is a row written before PRD-011,
# and every such row carrying a pattern *was* a block -- so NULL still counts,
# no historical row moves, and none is backfilled (PRD Risk 4). That is the
# whole reason this is not simply `pattern_action = 'block'`.
_BLOCKED_SUSPICIOUS_WHERE = (
    "suspicious_pattern IS NOT NULL"
    " AND (pattern_action IS NULL OR pattern_action = 'block')"
)


def count_blocked_suspicious() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM audit_logs WHERE {_BLOCKED_SUSPICIOUS_WHERE}"
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_blocked_suspicious", StatementKind.READ, _op)


def count_unique_users() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            "SELECT COUNT(DISTINCT user_id) AS n FROM audit_logs"
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_unique_users", StatementKind.READ, _op)


def count_successful_queries() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE success = 1"
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_successful_queries", StatementKind.READ, _op)


def top_models(limit: int = 5) -> list[str]:
    def _op(conn: _Connection) -> list[str]:
        rows = conn.execute(
            """
            SELECT model_used FROM audit_logs
            WHERE model_used IS NOT NULL
            GROUP BY model_used
            ORDER BY COUNT(*) DESC, model_used ASC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return [row["model_used"] for row in rows]

    return _unit_of_work("top_models", StatementKind.READ, _op)


def top_users(limit: int = 5) -> list[str]:
    def _op(conn: _Connection) -> list[str]:
        rows = conn.execute(
            """
            SELECT user_id FROM audit_logs
            GROUP BY user_id
            ORDER BY COUNT(*) DESC, user_id ASC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return [row["user_id"] for row in rows]

    return _unit_of_work("top_users", StatementKind.READ, _op)


def count_pii_detected_queries() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            """
            SELECT COUNT(*) AS n FROM audit_logs
            WHERE pii_detected_input = 1 OR pii_detected_output = 1
            """
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_pii_detected_queries", StatementKind.READ, _op)


def top_pii_entities(limit: int = 5) -> list[str]:
    """The most frequent PII entity types, most frequent first.

    `pii_entities` is comma-separated TEXT, not a normalized table, so ranking it
    means splitting it -- and the split belongs in the database. This used to
    read every PII-bearing row and count them in a Python dict, which is the whole
    PII history over the network (PRD-007 Section 6 Pattern 4). At most `limit` rows
    come back.

    **The tie-break is chosen here, not inherited.** The old `sorted(...,
    key=count, reverse=True)` was stable over dict insertion order, so equal
    counts resolved by whichever row the database happened to return first --
    incidental, and not a thing to reproduce across N instances. Equal counts now
    order by entity name (STORY-009).
    """

    def _op(conn: _Connection) -> list[str]:
        rows = conn.execute(
            """
            SELECT entity
              FROM audit_logs, string_to_table(pii_entities, ',') AS entity
            GROUP BY entity
            ORDER BY COUNT(*) DESC, entity ASC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return [row["entity"] for row in rows]

    return _unit_of_work("top_pii_entities", StatementKind.READ, _op)


# PRD-013 Section 6.10: the two token totals are sums over every row with NULL
# as 0. `SUM` alone returns NULL over an empty table or a column that is NULL
# on every row, so the COALESCE is what makes an empty table read 0 rather
# than None; the cast is because a sum of BIGINT is NUMERIC, a `Decimal` in Python. Written once and shared by the standalone functions and
# `_SUMMARY_SQL`, as `_BLOCKED_SUSPICIOUS_WHERE` is, so the batched and
# figure-by-figure reads cannot drift apart.
_SUM_INPUT_TOKENS = "COALESCE(SUM(input_tokens), 0)::bigint"
_SUM_OUTPUT_TOKENS = "COALESCE(SUM(output_tokens), 0)::bigint"

# PRD-013 Section 6.2: a usage-limit refusal is the only row that names a
# limit, so a non-NULL `limit_exceeded` is the whole definition. 0 until
# STORY-011 writes such rows.
_BLOCKED_USAGE_LIMITS_WHERE = "limit_exceeded IS NOT NULL"

# PRD-022 STORY-015 (Section 10, F9): the three `/stats` fallback figures.
# A fallback answer is a success row whose `attempt` is above 1; a failed
# attempt is any row that ran an attempt (`attempt` NOT NULL) and failed. A
# NULL `attempt` (pre-PRD-022 rows, the no-attempt exhaustion row) is in
# neither. Answers by provider count success rows only: failure, blocked and
# exhaustion rows carry `provider` too and are not answers. Shared with
# `_SUMMARY_SQL` so the batched and standalone reads cannot drift apart.
# An `open` row (PRD-025 STORY-003, Section 6.5) is a stream still in flight,
# `success = 0` until it is closed: not a failed attempt. `incomplete` is one.
_FALLBACK_ANSWERS_WHERE = "success = 1 AND attempt > 1"
_FAILED_ATTEMPTS_WHERE = (
    "attempt IS NOT NULL AND success = 0 "
    "AND (stream_state IS NULL OR stream_state <> 'open')"
)
_ANSWERS_BY_PROVIDER_WHERE = "success = 1 AND provider IS NOT NULL"


def _count_fallback_answers() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM audit_logs WHERE {_FALLBACK_ANSWERS_WHERE}"
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_fallback_answers", StatementKind.READ, _op)


def _count_failed_attempts() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM audit_logs WHERE {_FAILED_ATTEMPTS_WHERE}"
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_failed_attempts", StatementKind.READ, _op)


def _top_answering_providers(limit: int = 5) -> list[dict]:
    def _op(conn: _Connection) -> list[dict]:
        rows = conn.execute(
            "SELECT provider, COUNT(*) AS n FROM audit_logs "
            f"WHERE {_ANSWERS_BY_PROVIDER_WHERE} "
            "GROUP BY provider ORDER BY n DESC, provider ASC LIMIT %s",
            (limit,),
        ).fetchall()
        return [{"provider": r["provider"], "count": r["n"]} for r in rows]

    return _unit_of_work("top_answering_providers", StatementKind.READ, _op)


def sum_input_tokens() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            f"SELECT {_SUM_INPUT_TOKENS} AS n FROM audit_logs"
        ).fetchone()
        return row["n"]

    return _unit_of_work("sum_input_tokens", StatementKind.READ, _op)


def sum_output_tokens() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            f"SELECT {_SUM_OUTPUT_TOKENS} AS n FROM audit_logs"
        ).fetchone()
        return row["n"]

    return _unit_of_work("sum_output_tokens", StatementKind.READ, _op)


def count_blocked_usage_limits() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM audit_logs WHERE {_BLOCKED_USAGE_LIMITS_WHERE}"
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_blocked_usage_limits", StatementKind.READ, _op)


# --------------------------------------------------------------------------
# The batched summary read (STORY-010)
# --------------------------------------------------------------------------

#: The sixteen figures the summary is made of; the first thirteen are the
#: admin console's, in `_READS`' order.
#:
#: The names are `chat_ui/chat_ui/admin_state.py`'s `_READS` field names on
#: purpose, so its `READ_LABEL_*` entries map one-to-one onto them and
#: `len(_READS) == len(SUMMARY_FIGURES)` survives the batching (PRD-007 Risk 6).
#: The first ten are STORY-010's; PRD-013 appended the last three, after every
#: existing figure, so no column and no positional parameter moved.
#: PRD-022 STORY-015 appended the last three (`fallback_answers`,
#: `failed_attempts`, `answers_by_provider`): `/stats`-only, the console's
#: `_READS` stays at thirteen and does not read them. They ride in the one
#: statement (PRD-013 precedent) rather than costing `/stats` a second round trip.
SUMMARY_FIGURES = (
    "rows",
    "total_recorded",
    "blocked_duplicates",
    "blocked_suspicious",
    "unique_users",
    "successful_queries",
    "pii_detected_queries",
    "top_models",
    "top_users",
    "top_pii_entities",
    "input_tokens",
    "output_tokens",
    "blocked_usage_limits",
    "fallback_answers",
    "failed_attempts",
    "answers_by_provider",
)


@dataclass(frozen=True)
class SummarySnapshot:
    """All sixteen summary figures, with per-figure failure attribution.

    **This type exists because one statement is all-or-nothing and the admin
    console is not.** `_READS` gives each figure its own `READ_LABEL_*` so a
    partial failure names the read that broke; collapsing ten reads into one
    result that either arrives or does not would turn ten legible partial
    failures into one blank page, which is PRD-007 Risk 6 exactly.

    So the result is a partition, not a tuple: `figures` holds the figures that
    arrived, each with the type its standalone function returns (`int`,
    `list[str]`, `list[AuditLog]`), and `errors` holds the ones that did not,
    each against its own name. Every name in `SUMMARY_FIGURES` appears in
    exactly one of the two -- asserted below, because a figure silently in
    neither is the blank page arriving by another route.

    The named properties are for callers that want the value or nothing;
    they raise the recorded failure. Callers that want attribution -- STORY-012
    is the one -- read `errors` and never trigger them.
    """

    figures: dict = field(default_factory=dict)
    errors: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        covered = set(self.figures) | set(self.errors)
        if covered != set(SUMMARY_FIGURES) or (set(self.figures) & set(self.errors)):
            raise AssertionError(
                "figures and errors must partition SUMMARY_FIGURES exactly; "
                f"got figures={sorted(self.figures)} errors={sorted(self.errors)}"
            )

    def _figure(self, name: str) -> Any:
        if name in self.errors:
            raise self.errors[name]
        return self.figures[name]

    @property
    def rows(self) -> list:
        return self._figure("rows")

    @property
    def total_recorded(self) -> int:
        return self._figure("total_recorded")

    @property
    def blocked_duplicates(self) -> int:
        return self._figure("blocked_duplicates")

    @property
    def blocked_suspicious(self) -> int:
        return self._figure("blocked_suspicious")

    @property
    def unique_users(self) -> int:
        return self._figure("unique_users")

    @property
    def successful_queries(self) -> int:
        return self._figure("successful_queries")

    @property
    def pii_detected_queries(self) -> int:
        return self._figure("pii_detected_queries")

    @property
    def top_models(self) -> list:
        return self._figure("top_models")

    @property
    def top_users(self) -> list:
        return self._figure("top_users")

    @property
    def top_pii_entities(self) -> list:
        return self._figure("top_pii_entities")

    @property
    def input_tokens(self) -> int:
        return self._figure("input_tokens")

    @property
    def output_tokens(self) -> int:
        return self._figure("output_tokens")

    @property
    def blocked_usage_limits(self) -> int:
        return self._figure("blocked_usage_limits")

    @property
    def fallback_answers(self) -> int:
        return self._figure("fallback_answers")

    @property
    def failed_attempts(self) -> int:
        return self._figure("failed_attempts")

    @property
    def answers_by_provider(self) -> list:
        return self._figure("answers_by_provider")


# One statement, sixteen named columns, rather than sixteen statements: one round
# trip, one snapshot of the table, and `cursor.description` gives every figure its own
# column name -- which is what carries the attribution (PRD-007 Risk 6) that a single
# failing statement otherwise loses.
#
# Every figure uses its standalone function's predicates, shared or copied verbatim:
# AC 5 is that every figure agrees with the individual functions figure for figure.
# The eleven counts and sums come from one scan (`totals`), not one each.
# The lists travel as JSON text and are decoded per figure (`_SUMMARY_DECODERS`), so
# one that does not decode is one bad figure. Each `json_agg` states its own ORDER BY:
# an aggregate does not promise the order of the subquery under it.
#
# **The five parameters bind positionally, in column order**:
#     (row_limit, ranked_limit, ranked_limit, ranked_limit, ranked_limit)
# Reordering or inserting a column silently reorders them, so a future column that
# takes one goes last, and its value goes at the end of the tuple.
#
# `"rows"` is quoted: ROWS is a keyword (window frames) and an unquoted alias
# is a syntax error.
_SUMMARY_SQL = f"""
SELECT
  (SELECT COALESCE(json_agg(r ORDER BY {_NEWEST_FIRST}), '[]')::text
     FROM (SELECT * FROM audit_logs ORDER BY {_NEWEST_FIRST} LIMIT %s) AS r
  ) AS "rows",
  total_recorded,
  blocked_duplicates,
  blocked_suspicious,
  unique_users,
  successful_queries,
  pii_detected_queries,
  (SELECT COALESCE(json_agg(model_used ORDER BY n DESC, model_used), '[]')::text
     FROM (SELECT model_used, COUNT(*) AS n FROM audit_logs
            WHERE model_used IS NOT NULL
            GROUP BY model_used
            ORDER BY n DESC, model_used
            LIMIT %s) AS ranked) AS top_models,
  (SELECT COALESCE(json_agg(user_id ORDER BY n DESC, user_id), '[]')::text
     FROM (SELECT user_id, COUNT(*) AS n FROM audit_logs
            GROUP BY user_id
            ORDER BY n DESC, user_id
            LIMIT %s) AS ranked) AS top_users,
  (SELECT COALESCE(json_agg(entity ORDER BY n DESC, entity), '[]')::text
     FROM (SELECT entity, COUNT(*) AS n
             FROM audit_logs, string_to_table(pii_entities, ',') AS entity
            GROUP BY entity
            ORDER BY n DESC, entity
            LIMIT %s) AS ranked) AS top_pii_entities,
  input_tokens,
  output_tokens,
  blocked_usage_limits,
  fallback_answers,
  failed_attempts,
  (SELECT COALESCE(
            json_agg(json_build_object('provider', provider, 'count', n)
                     ORDER BY n DESC, provider), '[]')::text
     FROM (SELECT provider, COUNT(*) AS n FROM audit_logs
            WHERE {_ANSWERS_BY_PROVIDER_WHERE}
            GROUP BY provider
            ORDER BY n DESC, provider
            LIMIT %s) AS ranked) AS answers_by_provider
FROM (
  SELECT COUNT(*) AS total_recorded,
         COUNT(*) FILTER (WHERE was_duplicate_blocked = 1) AS blocked_duplicates,
         COUNT(*) FILTER (WHERE {_BLOCKED_SUSPICIOUS_WHERE}) AS blocked_suspicious,
         COUNT(DISTINCT user_id) AS unique_users,
         COUNT(*) FILTER (WHERE success = 1) AS successful_queries,
         COUNT(*) FILTER (WHERE pii_detected_input = 1 OR pii_detected_output = 1)
             AS pii_detected_queries,
         {_SUM_INPUT_TOKENS} AS input_tokens,
         {_SUM_OUTPUT_TOKENS} AS output_tokens,
         COUNT(*) FILTER (WHERE {_BLOCKED_USAGE_LIMITS_WHERE}) AS blocked_usage_limits,
         COUNT(*) FILTER (WHERE {_FALLBACK_ANSWERS_WHERE}) AS fallback_answers,
         COUNT(*) FILTER (WHERE {_FAILED_ATTEMPTS_WHERE}) AS failed_attempts
    FROM audit_logs
) AS totals
"""


def _decode_rows(value: Any) -> list[AuditLog]:
    return [_row_to_audit_log(entry) for entry in json.loads(value)]


def _decode_ranked(value: Any) -> list[str]:
    return list(json.loads(value))


def _decode_count(value: Any) -> int:
    return int(value)


def _decode_provider_counts(value: Any) -> list[dict]:
    return [
        {"provider": entry["provider"], "count": int(entry["count"])}
        for entry in json.loads(value)
    ]


#: One decoder per figure, turning its column into the type the standalone
#: function returns. A module-level dict so each figure's decode can be
#: isolated -- and so a test can break exactly one of them.
_SUMMARY_DECODERS = {
    "rows": _decode_rows,
    "total_recorded": _decode_count,
    "blocked_duplicates": _decode_count,
    "blocked_suspicious": _decode_count,
    "unique_users": _decode_count,
    "successful_queries": _decode_count,
    "pii_detected_queries": _decode_count,
    "top_models": _decode_ranked,
    "top_users": _decode_ranked,
    "top_pii_entities": _decode_ranked,
    "input_tokens": _decode_count,
    "output_tokens": _decode_count,
    "blocked_usage_limits": _decode_count,
    "fallback_answers": _decode_count,
    "failed_attempts": _decode_count,
    "answers_by_provider": _decode_provider_counts,
}


def _summary_figure_by_figure(
    row_limit: int, ranked_limit: int, cause: Exception
) -> SummarySnapshot:
    """The sixteen standalone reads, each guarded, when the one statement failed.

    A dead statement carries no attribution: every figure fails anonymously and
    the console has nothing to name. That is the blank page Risk 6 describes,
    so the failure path buys the attribution back the only way left -- by
    reading the figures individually and letting each one succeed or fail on
    its own. It costs up to thirteen round trips, and it is paid **only** when the
    batch is already broken; the success path stays at one.

    `cause` is the statement's own failure. A figure that then reads fine is a
    figure that arrived, so `cause` is not recorded against it. It is used only
    when nothing at all came back -- the database is unreachable, or the table
    is gone -- where every figure carries it, so an outage still reads as an
    outage rather than as thirteen unrelated coincidences.
    """
    reads = (
        ("rows", lambda: list_audit_logs(limit=row_limit)),
        ("total_recorded", count_audit_logs),
        ("blocked_duplicates", count_blocked_duplicates),
        ("blocked_suspicious", count_blocked_suspicious),
        ("unique_users", count_unique_users),
        ("successful_queries", count_successful_queries),
        ("pii_detected_queries", count_pii_detected_queries),
        ("top_models", lambda: top_models(limit=ranked_limit)),
        ("top_users", lambda: top_users(limit=ranked_limit)),
        ("top_pii_entities", lambda: top_pii_entities(limit=ranked_limit)),
        ("input_tokens", sum_input_tokens),
        ("output_tokens", sum_output_tokens),
        ("blocked_usage_limits", count_blocked_usage_limits),
        ("fallback_answers", _count_fallback_answers),
        ("failed_attempts", _count_failed_attempts),
        (
            "answers_by_provider",
            lambda: _top_answering_providers(limit=ranked_limit),
        ),
    )
    figures: dict = {}
    errors: dict = {}
    for name, read in reads:
        try:
            figures[name] = read()
        except Exception as exc:  # noqa: BLE001 -- attribution is the whole point
            errors[name] = exc
    if not figures:
        # Nothing came back individually either: the database is unreachable or
        # the table is gone. Report the statement's own failure rather than thirteen
        # copies of a downstream symptom.
        errors = {name: cause for name in SUMMARY_FIGURES}
    return SummarySnapshot(figures=figures, errors=errors)


def summary_snapshot(row_limit: int = 100, ranked_limit: int = 5) -> SummarySnapshot:
    """All sixteen summary figures, in one round trip.

    Two callers ran the same fan-out sequentially: `_READS` in
    `chat_ui/chat_ui/admin_state.py` with ten reads, and `GET /stats` with
    nine. Against a local file that cost nothing; against a remote endpoint it
    is ten round trips per page load (PRD-007 Section 6 Pattern 3).

    This is one statement; see `_SUMMARY_SQL`.

    **Attribution rides on column names, not on statements.** Each figure is a
    named column, so the `READ_LABEL_*` entries map one-to-one onto them
    and a figure that fails to decode fails alone. If the statement itself
    fails there are no columns to attribute anything to, and the read falls
    back to the thirteen standalone functions to buy the attribution back.

    `row_limit` and `ranked_limit` are parameters, not constants baked into the
    statement: the callers pass `REGISTER_ROW_LIMIT` and `RANKED_LIMIT`. They
    bind **positionally, in column order** -- see `_SUMMARY_SQL`.

    The one statement is one `READ` unit (PRD-018 D3). The fallback is outside it,
    so it runs once, after the statement's retry budget is spent; decoding is
    outside it too, so a decode `ValueError` is still one bad figure.
    """

    def _op(conn: _Connection) -> _Row:
        return conn.execute(
            _SUMMARY_SQL,
            (row_limit, ranked_limit, ranked_limit, ranked_limit, ranked_limit),
        ).fetchone()

    try:
        row = _unit_of_work("summary_snapshot", StatementKind.READ, _op)
    except StorageError as exc:
        return _summary_figure_by_figure(row_limit, ranked_limit, exc)

    figures: dict = {}
    errors: dict = {}
    for name in SUMMARY_FIGURES:
        try:
            figures[name] = _SUMMARY_DECODERS[name](row[name])
        except Exception as exc:  # noqa: BLE001 -- one bad column is one bad figure
            errors[name] = exc
    return SummarySnapshot(figures=figures, errors=errors)


def _row_to_user(row: _Row) -> User:
    return User(
        user_id=row["user_id"],
        role=row["role"],
        token_hash=row["token_hash"],
        active=bool(row["active"]),
        created_at=row["created_at"],
        token_budget_daily=row["token_budget_daily"],
        requests_per_minute=row["requests_per_minute"],
    )


def get_user(user_id: str) -> Optional[User]:
    """Returns the user regardless of active state -- administrative reads
    (CLI list/deactivate) must be able to see a revoked row."""

    def _op(conn: _Connection) -> Optional[User]:
        row = conn.execute(
            "SELECT * FROM users WHERE user_id = %s", (user_id,)
        ).fetchone()
        if row is None:
            return None
        return _row_to_user(row)

    return _unit_of_work("get_user", StatementKind.READ, _op)


def find_user_by_token_hash(token_hash: str) -> Optional[User]:
    """Active users only. A revoked credential is indistinguishable from an
    unknown one by design -- PRD-005 Section 9 maps both to 401, and separating
    them would be a credential-enumeration oracle.

    A `users` table that hasn't been created yet (init_db() never ran against
    this connection) is folded into the same "no match" outcome rather than
    raised -- callers resolving a credential need a closed door, not a 500.

    That arm catches MissingRelationError and nothing wider (PRD-007 STORY-004):
    a storage failure that is not a missing table surfaces as a 500 rather than
    a silent 401, because a real outage must not read as a bad credential."""

    def _op(conn: _Connection) -> Optional[User]:
        row = conn.execute(
            "SELECT * FROM users WHERE token_hash = %s AND active = 1",
            (token_hash,),
        ).fetchone()
        if row is None:
            return None
        return _row_to_user(row)

    try:
        return _unit_of_work("find_user_by_token_hash", StatementKind.READ, _op)
    except MissingRelationError:
        return None


def list_users(limit: int = 100) -> list[User]:
    def _op(conn: _Connection) -> list[User]:
        rows = conn.execute(
            "SELECT * FROM users ORDER BY created_at DESC, user_id ASC LIMIT %s",
            (limit,),
        ).fetchall()
        return [_row_to_user(row) for row in rows]

    return _unit_of_work("list_users", StatementKind.READ, _op)


def count_active_users() -> int:
    def _op(conn: _Connection) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE active = 1"
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_active_users", StatementKind.READ, _op)


def insert_user(entry: User) -> str:
    """Raises app.db.errors.IntegrityError on a duplicate user_id or token_hash --
    deliberately not caught here; the translation happens at this module's
    boundary but the handling stays with the caller, which needs to tell those two
    cases apart. IntegrityError.constraint carries which constraint failed."""
    created_at = entry.created_at or datetime.now(timezone.utc).strftime(
        _TIMESTAMP_FORMAT
    )

    def _op(conn: _Connection) -> None:
        conn.execute(
            """
            INSERT INTO users (user_id, role, token_hash, active, created_at)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (
                entry.user_id,
                entry.role,
                entry.token_hash,
                int(entry.active),
                created_at,
            ),
        )

    _unit_of_work("insert_user", StatementKind.NON_IDEMPOTENT, _op)
    return entry.user_id


def deactivate_user(user_id: str) -> bool:
    """Revocation is not deletion: audit_logs rows carry a bare user_id with no
    foreign key, so removing the row would orphan the audit trail. Returns False
    when no such user exists, so the CLI can report a typo."""

    def _op(conn: _Connection) -> bool:
        cursor = conn.execute(
            "UPDATE users SET active = 0 WHERE user_id = %s", (user_id,)
        )
        return cursor.rowcount == 1

    return _unit_of_work("deactivate_user", StatementKind.IDEMPOTENT, _op)


def set_user_token_hash(user_id: str, token_hash: str) -> bool:
    """Credential rotation (STORY-004 `issue-token`). The old hash stops
    resolving the moment this returns."""

    def _op(conn: _Connection) -> bool:
        cursor = conn.execute(
            "UPDATE users SET token_hash = %s WHERE user_id = %s",
            (token_hash, user_id),
        )
        return cursor.rowcount == 1

    return _unit_of_work("set_user_token_hash", StatementKind.IDEMPOTENT, _op)


# "Leave this column alone" for set_user_limits(). None cannot mean that,
# because None is a real value there: it writes NULL, "use the role's limit".
_UNCHANGED: Any = object()


def set_user_limits(
    user_id: str,
    *,
    token_budget_daily: Optional[int] = _UNCHANGED,
    requests_per_minute: Optional[int] = _UNCHANGED,
) -> bool:
    """Per-user limit overrides (PRD-013 STORY-008, `manage_users.py
    set-limits`). Only the columns passed are written: an omitted argument
    leaves its column as it is, and `None` clears it to NULL.

    Values are not validated here -- the CLI owns parsing (`default`, `>= 1`).
    Column names come from the fixed pairs below, never from the caller.

    Returns False when no such user exists, so the CLI can report a typo. The
    next resolve() of that user's token sees the change: it already reads the
    row on every request (PRD Section 6.6)."""
    assignments = [
        (column, value)
        for column, value in (
            ("token_budget_daily", token_budget_daily),
            ("requests_per_minute", requests_per_minute),
        )
        if value is not _UNCHANGED
    ]
    if not assignments:
        raise ValueError("set_user_limits() needs at least one limit to set")

    set_clause = ", ".join(f"{column} = %s" for column, _ in assignments)

    def _op(conn: _Connection) -> bool:
        cursor = conn.execute(
            f"UPDATE users SET {set_clause} WHERE user_id = %s",
            (*(value for _, value in assignments), user_id),
        )
        return cursor.rowcount == 1

    return _unit_of_work("set_user_limits", StatementKind.IDEMPOTENT, _op)


# Usage counters (PRD-013 Section 6.5). One statement each, both on the
# (user_id, day) primary key.
#
# `day` and the window are the database's clock, never Python's: instances
# with skewed clocks share one day and one minute. `statement_timestamp()` and not
# `now()`, which is when the transaction began. `window_start` is the integer unix
# minute.
_TODAY = "to_char(statement_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD')"
_TOMORROW = (
    "to_char(statement_timestamp() AT TIME ZONE 'UTC' + interval '1 day', 'YYYY-MM-DD')"
)
_THIS_MINUTE = "floor(extract(epoch FROM statement_timestamp()) / 60)::bigint"

# Two admits of one user run one after the other: the second waits on the row and then
# reads what the first wrote, so each gets its own count.
#
# **The window never moves back.** The minute is read when the statement starts, before
# that wait, so of two admits around a minute boundary the earlier one can be applied
# last. Taking its minute as the current window would reset the count to 1 and hand the
# user a second allowance; it is counted in the later window instead.
_ADMIT_USAGE_SQL = f"""
INSERT INTO usage_daily (user_id, day, requests, window_start, window_requests)
VALUES (%s, {_TODAY}, 1, {_THIS_MINUTE}, 1)
ON CONFLICT(user_id, day) DO UPDATE SET
    requests = usage_daily.requests + 1,
    window_requests = CASE WHEN usage_daily.window_start >= excluded.window_start
                           THEN usage_daily.window_requests + 1 ELSE 1 END,
    window_start = GREATEST(usage_daily.window_start, excluded.window_start)
RETURNING day, window_start, window_requests,
          input_tokens + output_tokens + unsplit_tokens AS tokens_today
"""

# Binds (input_tokens, output_tokens, unsplit_tokens, user_id, day).
_CHARGE_USAGE_SQL = """
UPDATE usage_daily
   SET input_tokens = input_tokens + %s, output_tokens = output_tokens + %s,
       unsplit_tokens = unsplit_tokens + %s
 WHERE user_id = %s AND day = %s
"""


def admit_usage(user_id: str) -> UsageAdmission:
    """Counts one authorized attempt and returns what both limit checks need.

    Atomic: the increment and the read are one statement on the server, so two
    instances admitting the same user at the same moment get two different
    `window_requests` values. One round trip. A new minute resets
    `window_requests` to 1 while `requests` keeps counting the day.

    Compares no limit -- STORY-010's usage_limits does that -- and decides
    nothing on failure: a storage error propagates as `StorageError`, and
    failing closed is the caller's rule (D9)."""

    def _op(conn: _Connection) -> UsageAdmission:
        row = conn.execute(_ADMIT_USAGE_SQL, (user_id,)).fetchone()
        return UsageAdmission(
            day=row["day"],
            window_start=row["window_start"],
            window_requests=row["window_requests"],
            tokens_today=row["tokens_today"],
        )

    return _unit_of_work("admit_usage", StatementKind.NON_IDEMPOTENT, _op)


def charge_usage(
    user_id: str,
    day: str,
    input_tokens: int,
    output_tokens: int,
    unsplit_tokens: int,
) -> bool:
    """Adds one call's reported tokens to the day admit_usage() returned.

    Charging the admitted `day` rather than today means a request that
    straddles midnight is charged to the day it was admitted (PRD Section 6.5).
    `unsplit_tokens` is total_tokens for a call that reported no split.

    Returns False when there is no row for (user_id, day), which a successful
    admit rules out. What to do with it is STORY-012's call (D9: the charge
    fails open)."""

    def _op(conn: _Connection) -> bool:
        cursor = conn.execute(
            _CHARGE_USAGE_SQL,
            (input_tokens, output_tokens, unsplit_tokens, user_id, day),
        )
        return cursor.rowcount == 1

    return _unit_of_work("charge_usage", StatementKind.NON_IDEMPOTENT, _op)


# The admin console's usage table (PRD-013 STORY-016, Section 6.10): one
# statement, and no parameters at all.
#
# `usage_daily` drives the query. A user denied today necessarily has a counted
# attempt today, because admit_usage() increments before the limit is compared
# (Section 6.5), so the LEFT JOIN of denials loses nothing -- except a request
# admitted just before 00:00 UTC whose audit row lands just after, which is the
# same midnight straddle Section 6.5 accepts for the charge.
#
# `users` is LEFT JOINed so the break-glass `admin`, which has no users row, is
# kept; its role is resolved in Python (admin_formatting.to_usage_rows), never
# as a SQL COALESCE that would also label any orphan row "admin".
#
# Every "today" is the database's clock, as usage_daily.day is, read once per
# statement, so the three uses agree. audit_logs
# stores `timestamp` as _TIMESTAMP_FORMAT ('YYYY-MM-DDTHH:MM:SSZ'), so the
# lexical range [today, tomorrow) is exactly that UTC day.
# The audit timestamp is the writing instance's clock, so skew can move a
# denial written within seconds of midnight across the boundary.
#
# The denial predicate is _BLOCKED_USAGE_LIMITS_WHERE interpolated, not
# retyped: /stats, the Register's verdict and this table count the same rows.
_USAGE_SNAPSHOT_SQL = f"""
SELECT d.user_id, u.role, u.token_budget_daily, u.requests_per_minute,
       d.requests, d.input_tokens, d.output_tokens, d.unsplit_tokens,
       COALESCE(r.denied, 0) AS denied
  FROM usage_daily AS d
  LEFT JOIN users AS u ON u.user_id = d.user_id
  LEFT JOIN (SELECT user_id, COUNT(*) AS denied
               FROM audit_logs
              WHERE {_BLOCKED_USAGE_LIMITS_WHERE}
                AND timestamp >= {_TODAY}
                AND timestamp < {_TOMORROW}
              GROUP BY user_id) AS r ON r.user_id = d.user_id
 WHERE d.day = {_TODAY}
 ORDER BY d.user_id
"""


def usage_snapshot() -> list[UsageDay]:
    """Every user's counters for the database's current UTC day, in one statement.

    Read-only, and resolves no limit: the caller does that with
    `usage_limits.limits_for`, so the table and the gate share one rule. Ordered
    by user_id so the caller's sort has a deterministic tie order. A storage
    failure propagates as StorageError; naming it is the caller's job (the
    console's READ_LABEL_USAGE)."""

    def _op(conn: _Connection) -> list[UsageDay]:
        return [
            UsageDay(
                user_id=row["user_id"],
                role=row["role"],
                token_budget_daily=row["token_budget_daily"],
                requests_per_minute=row["requests_per_minute"],
                requests=row["requests"],
                input_tokens=row["input_tokens"],
                output_tokens=row["output_tokens"],
                unsplit_tokens=row["unsplit_tokens"],
                denied=row["denied"],
            )
            for row in conn.execute(_USAGE_SNAPSHOT_SQL).fetchall()
        ]

    return _unit_of_work("usage_snapshot", StatementKind.READ, _op)


def _row_to_chat_session(row: _Row) -> ChatSession:
    """One `chat_sessions` row as the dataclass STORY-002 declared.

    No coercion, unlike `_row_to_user` above: all five columns are TEXT NOT NULL
    in the DDL, so there is no integer-as-boolean to translate back.
    """
    return ChatSession(
        session_id=row["session_id"],
        user_id=row["user_id"],
        title=row["title"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def create_chat_session(user_id: str, title: str) -> str:
    """Writes one owned session and returns its new id.

    **The id is minted here, and the signature has no `session_id` parameter at
    all.** A caller-supplied id is a caller-chosen id, and the caller furthest
    up this path is `ChatState.active_session_id` -- a Reflex state var, which
    PRD-008 Risk 3 records is serialized to the client and mutable by
    client-originated events. Accepting one would let a client pick primary
    keys. `uuid.uuid4()` is what PRD Section 4 spells in the schema.

    `created_at` and `updated_at` are written from **one** `now`. Two calls to
    `datetime.now()` can straddle a second boundary, and a brand-new session
    whose two columns disagree would sort below itself in the rail's
    `updated_at DESC` read for a reason no reader could ever reconstruct.

    `user_id` is first and undefaulted, as on all six of these -- PRD Risk 2:
    the rule lives in the signature, so an omission is a `TypeError` here rather
    than a leak at runtime.

    **`IDEMPOTENT` through one rule (PRD-018 Section 6.3 row 11).** If an attempt
    after the first meets this very `session_id` already in the table, the earlier
    attempt landed and its response was lost, so the call returns the id instead of
    raising. Every attempt writes the same id and timestamps, minted above.
    """
    session_id = str(uuid.uuid4())
    now = datetime.now(timezone.utc).strftime(_TIMESTAMP_FORMAT)
    attempts = 0

    def _op(conn: _Connection) -> None:
        nonlocal attempts
        attempts += 1
        conn.execute(
            """
            INSERT INTO chat_sessions
                (session_id, user_id, title, created_at, updated_at)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (session_id, user_id, title, now, now),
        )

    try:
        _unit_of_work("create_chat_session", StatementKind.IDEMPOTENT, _op)
    except IntegrityError as exc:
        # PRD-018 Section 6.3 row 11, D3. The id and both timestamps were minted
        # above, so every attempt writes the same row. A duplicate `session_id`
        # on an attempt after the first therefore means an earlier attempt landed
        # (its response was lost) and the row is ours: that is success. On the
        # first attempt the same error is a real collision and is raised as ever.
        if attempts > 1 and exc.constraint == "chat_sessions.session_id":
            return session_id
        raise
    return session_id


def get_chat_session(session_id: str, user_id: str) -> Optional[ChatSession]:
    """The owner's session, or None.

    **A session that exists but belongs to someone else returns `None`, exactly
    as a session that does not exist does.** Not an exception, and not an
    exception that tells the two apart: a caller able to distinguish "yours but
    missing" from "someone else's" has a membership oracle over other people's
    session ids. `find_user_by_token_hash` above refuses to be one for
    credentials for the same reason.

    It deliberately does *not* carry that function's `MissingRelationError` arm.
    That arm exists because credential resolution needs a closed door rather
    than a 500; a missing `chat_sessions` table is a broken boot, and folding it
    into "no such session" would render an empty rail on a database that never
    ran `init_db()`.
    """

    def _op(conn: _Connection) -> Optional[ChatSession]:
        row = conn.execute(
            "SELECT * FROM chat_sessions WHERE session_id = %s AND user_id = %s",
            (session_id, user_id),
        ).fetchone()
        if row is None:
            return None
        return _row_to_chat_session(row)

    return _unit_of_work("get_chat_session", StatementKind.READ, _op)


def list_chat_sessions(user_id: str, limit: int = 50) -> list[ChatSession]:
    """One user's sessions, newest activity first.

    `WHERE user_id = %s ORDER BY updated_at DESC` is `idx_chat_sessions_user_updated`
    read exactly (`app/db/models.py`), which is why the index was declared with
    that column order.

    The limit is a literal default rather than `settings.CHAT_SESSION_LIMIT`.
    No function in this module reads a setting for a limit -- `list_users` and
    `list_audit_logs` both default and let the caller pass one, which
    `app/routers/admin.py` does -- and the flag-and-limit policy belongs to
    `app/services/chat_sessions.py`, where PRD Section 6 also puts the
    `CHAT_HISTORY_ENABLED` short-circuit.

    **Known tie.** `updated_at` is a second-resolution TEXT timestamp, so two
    sessions touched within the same second order by id, which is fixed but means
    nothing. For the rail a tie is cosmetic. For a transcript it would not be, which is why `chat_messages` is
    read by `id` and never by time.
    """

    def _op(conn: _Connection) -> list[ChatSession]:
        rows = conn.execute(
            """
            SELECT * FROM chat_sessions
             WHERE user_id = %s
             ORDER BY updated_at DESC, session_id ASC
             LIMIT %s
            """,
            (user_id, limit),
        ).fetchall()
        return [_row_to_chat_session(row) for row in rows]

    return _unit_of_work("list_chat_sessions", StatementKind.READ, _op)


def rename_chat_session(session_id: str, user_id: str, title: str) -> bool:
    """Retitles an owned session. False when there was no such owned row.

    **`updated_at` is deliberately not touched.** Renaming is not activity: a
    rename that bumped the timestamp would reorder the rail and move the row the
    user was looking at while they were looking at it. The omission is a
    decision, not an oversight.

    The `False` arm covers "no such session" and "someone else's session"
    without distinguishing them -- the zero-row case PRD-007 STORY-006 flagged
    as the one that regresses silently. Note that `rowcount` counts matched rows
    and not changed ones, so renaming to the identical title still returns True:
    the same property `test_deactivate_user_is_idempotent` pins for
    `deactivate_user`.
    """

    def _op(conn: _Connection) -> bool:
        cursor = conn.execute(
            "UPDATE chat_sessions SET title = %s WHERE session_id = %s AND user_id = %s",
            (title, session_id, user_id),
        )
        return cursor.rowcount == 1

    return _unit_of_work("rename_chat_session", StatementKind.IDEMPOTENT, _op)


def touch_chat_session(session_id: str, user_id: str) -> bool:
    """Moves an owned session's `updated_at` to now. False when not owned.

    The send path's reorder, called after the transcript write in PRD Section
    6's diagram, and the only function that writes `updated_at` after creation
    -- `rename_chat_session` above pointedly does not.
    """
    now = datetime.now(timezone.utc).strftime(_TIMESTAMP_FORMAT)

    def _op(conn: _Connection) -> bool:
        cursor = conn.execute(
            "UPDATE chat_sessions SET updated_at = %s WHERE session_id = %s AND user_id = %s",
            (now, session_id, user_id),
        )
        return cursor.rowcount == 1

    return _unit_of_work("touch_chat_session", StatementKind.IDEMPOTENT, _op)


def delete_chat_session(session_id: str, user_id: str) -> bool:
    """Removes an owned session and its messages in one transaction.

    **Session first, messages second, and only if the first matched.** The
    session's DELETE carries the ownership predicate, so a foreign or unknown id
    matches nothing and the messages are not touched: `chat_messages` has no
    `user_id` column, and deleting by `session_id` alone would destroy a foreign
    owner's transcript.

    **The order is also what closes the race with `append_chat_message()`.** The
    DELETE waits for the row lock an append in progress holds, and the message
    delete, which starts after it, then sees that append's row. An append that comes
    later waits for this transaction and finds no session. The other order would miss
    a message committed between the two statements and leave it behind for good.

    **`audit_logs` is not touched, by any statement, ever.** PRD Section 9: the
    orphaned `session_id` on those rows is expected, and it is what preserves
    the evidence when a user tidies their list. Deleting a conversation deletes
    a conversation; it does not edit the record of what was asked.

    **`IDEMPOTENT`, with one accepted residual (PRD-018 Section 6.3).** If the
    commit lands and its response is lost (`OUTCOME_UNKNOWN`), the retry finds the
    rows already gone, matches none, and returns `False` for a delete that did
    happen. The stored state is right; the boolean is not. Fixing that needs a
    read-back design, not a retry rule; STORY-014 documents it.
    """

    def _op(conn: _Connection) -> bool:
        cursor = conn.execute(
            "DELETE FROM chat_sessions WHERE session_id = %s AND user_id = %s",
            (session_id, user_id),
        )
        if cursor.rowcount != 1:
            return False
        conn.execute("DELETE FROM chat_messages WHERE session_id = %s", (session_id,))
        return True

    return _unit_of_work("delete_chat_session", StatementKind.IDEMPOTENT, _op)


def _row_to_stored_message(row: _Row) -> StoredMessage:
    """One `chat_messages` row as the dataclass STORY-002 declared.

    **`pii_redacted` is the only coercion, and it is the only one that belongs
    here.** It is `BIGINT NOT NULL DEFAULT 0` in the DDL against a `bool` field,
    the same shape `users.active` has -- so it gets the same `bool()` that
    `_row_to_user` gives that column, and for the same reason.

    `tokens_used`, `audit_id` and `history_trimmed` are pointedly *not* coerced.
    All three are `BIGINT` columns against `Optional[int]` fields, and an
    `int()` around them would turn a genuine `NULL` into `0` -- a lie on a bubble
    that never called a model, and indistinguishable from a real zero-token
    response. On `history_trimmed` (PRD-010) the lie is worse, because both
    values are meaningful and the column is how a reload reproduces the footer:
    `0` says "this send dropped nothing" and `NULL` says "this row was written
    before the feature existed". The driver returns Python integers for BIGINT
    columns already; there is nothing to convert and everything to lose by
    converting.
    """
    return StoredMessage(
        session_id=row["session_id"],
        kind=row["kind"],
        content=row["content"],
        prompt=row["prompt"],
        model_used=row["model_used"],
        tokens_used=row["tokens_used"],
        audit_id=row["audit_id"],
        pii_redacted=bool(row["pii_redacted"]),
        pii_entities=row["pii_entities"],
        pattern=row["pattern"],
        required_permission=row["required_permission"],
        first_query_at=row["first_query_at"],
        detail=row["detail"],
        history_trimmed=row["history_trimmed"],
        created_at=row["created_at"],
        id=row["id"],
    )


def append_chat_message(message: StoredMessage, session_id: str, user_id: str) -> int:
    """Writes one message into an owned session and returns its new `id`.

    **One statement, not two.** The database decides "does this session exist and
    belong to this caller" and "write the row" in a single evaluation, over a table
    whose id comes from `ChatState.active_session_id` -- a Reflex state var,
    serialized to the client and mutable by client-originated events (PRD-008 Risk 3).

    **`FOR KEY SHARE` holds the session until this row is committed.** Without it the
    session could be deleted between the check and the commit, by a transaction that
    cannot see this row yet, and the message would outlive it. It blocks a delete and
    nothing else: `touch_chat_session()`, `rename_chat_session()` and other appends
    go on.

    **`session_id` and `user_id` are the parameters, and `message.session_id` is
    never read.** `StoredMessage` carries a `session_id` field of its own, so
    there are two candidate values and only one may win. The parameter wins in
    *both* places -- the column written and the ownership predicate -- because
    reading one value twice is what makes it impossible to check ownership
    against one session and file the row under another. A caller that hands in a
    `StoredMessage` built for someone else's session gets it written to the
    session they were authorized for, or gets an exception; never a row smuggled
    sideways.

    **A foreign session and an unknown session raise the same exception with the
    same message.** `get_chat_session` returns `None` for both cases so that no
    caller can tell "yours but missing" from "someone else's" -- a distinction
    that is a membership oracle over other people's session ids. AC 6 requires a
    *visible* failure here rather than a `None`, since the return type is the new
    row id and a silent no-op would read as a successful write in STORY-014's
    degraded arm. Visible is not the same as informative: it raises, and it says
    the same thing either way.

    `StorageError` and not a new exception type, and not a builtin: it is the
    class every consumer of `app/db/` already catches, so STORY-014's degraded
    arm reports "the turn was not saved" instead of taking the request down with
    an unhandled `PermissionError`.

    No returned row means nothing was written. Raising inside the unit also rolls
    the transaction back, so "no row is written" holds twice over.

    `created_at` is stamped here when the caller leaves it `None`, the way
    `insert_user` stamps its own; `id` is always the column's, never the
    dataclass's, because the identity column is what makes it the transcript's order.

    **`history_trimmed` gets no `or None` and no `int()`** (PRD-010). It is the
    one optional field here where `0` and `NULL` say different things -- "this
    send dropped nothing" against "written before the feature existed" -- so the
    normalization the next paragraph describes for `pii_entities`, where `""`
    and `NULL` mean the same thing, would destroy information here rather than
    tidy it.

    `pii_entities` is normalized: `""` is stored as `NULL`, exactly as
    `app/services/audit_logger.py:45` already stores an empty entity list. The
    difference matters one layer up -- `"".split(",")` is `[""]`, a phantom
    entity on a message that had none, which is what STORY-015 would render.
    Normalizing at the layer that owns the column means no future caller has to
    remember the rule.
    """
    created_at = message.created_at or datetime.now(timezone.utc).strftime(
        _TIMESTAMP_FORMAT
    )

    def _op(conn: _Connection) -> int:
        cursor = conn.execute(
            """
            WITH owned AS (
                SELECT session_id FROM chat_sessions
                 WHERE session_id = %s AND user_id = %s
                   FOR KEY SHARE
            )
            INSERT INTO chat_messages (
                session_id, kind, content, created_at, prompt, model_used,
                tokens_used, audit_id, pii_redacted, pii_entities, pattern,
                required_permission, first_query_at, detail, history_trimmed
            )
            SELECT session_id, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
              FROM owned
            RETURNING id
            """,
            (
                session_id,
                user_id,
                message.kind,
                message.content,
                created_at,
                message.prompt,
                message.model_used,
                message.tokens_used,
                message.audit_id,
                int(message.pii_redacted),
                message.pii_entities or None,
                message.pattern,
                message.required_permission,
                message.first_query_at,
                message.detail,
                message.history_trimmed,
            ),
        )
        row = cursor.fetchone()
        if row is None:
            raise StorageError("chat session not available for this owner")
        return row["id"]

    return _unit_of_work("append_chat_message", StatementKind.NON_IDEMPOTENT, _op)


def list_chat_messages(session_id: str, user_id: str) -> list[StoredMessage]:
    """One owned session's whole transcript, in the order it was written.

    **`ORDER BY id ASC`, never by a timestamp.** `created_at` is a
    second-resolution TEXT column, so two messages written inside one second tie
    and order arbitrarily -- the defect PRD-006 Section 13 recorded for
    `audit_logs`, and the one `list_chat_sessions` above accepts as cosmetic for
    the rail. It is not cosmetic here: a transcript that reorders itself on
    reload is the same conversation read wrong, which is precisely the bug this
    PRD exists to remove. The identity column is the order; `created_at` is
    displayed. `(session_id, id)` is `idx_chat_messages_session_id` read exactly,
    which is why the index was declared with that column order.

    **Ownership is a subselect, because `chat_messages` has no `user_id`
    column.** The obvious `WHERE session_id = %s` would hand a foreign owner's
    transcript to anyone who guessed an id.

    A foreign or unknown session yields `[]` -- not an exception, and not a
    special-cased branch. The empty list falls out of the predicate, which is why
    there is no `if` here to forget. `append_chat_message` raises instead, and the
    asymmetry is intended: a read that finds nothing is an ordinary outcome, a
    write that silently lands nowhere is not.

    **No `limit`, deliberately.** PRD Section 4 caps sessions, not messages
    within one, and a partial transcript is a wrong transcript -- worse than a
    slow one, because nothing on screen says it is partial. If message volume
    ever forces the issue it is a paging design with a visible control, not a
    default argument added here.
    """

    def _op(conn: _Connection) -> list[StoredMessage]:
        rows = conn.execute(
            """
            SELECT * FROM chat_messages
             WHERE session_id = %s
               AND session_id IN (
                   SELECT session_id FROM chat_sessions
                    WHERE session_id = %s AND user_id = %s
               )
             ORDER BY id ASC
            """,
            (session_id, session_id, user_id),
        ).fetchall()
        return [_row_to_stored_message(row) for row in rows]

    return _unit_of_work("list_chat_messages", StatementKind.READ, _op)


def count_chat_sessions(user_id: str) -> int:
    """How many sessions this user has, in total.

    Exists so the rail can state its cap against a true total, the way PRD-006's
    register reports "100 most recent of 3,180". A count is the only honest way
    to say that: `len(list_chat_sessions(...))` can never exceed the limit it was
    called with, so a capped list can report "50 of 50" on an account with two
    hundred sessions and be indistinguishable from one with exactly fifty.

    It therefore ignores `CHAT_SESSION_LIMIT` entirely -- a count that respected
    the display cap could not produce the one number worth printing.

    Sessions, not messages. Nothing caps a transcript (`list_chat_messages`
    above), so there is no second number to report.
    """

    def _op(conn: _Connection) -> int:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM chat_sessions WHERE user_id = %s",
            (user_id,),
        ).fetchone()
        return row["n"]

    return _unit_of_work("count_chat_sessions", StatementKind.READ, _op)


# --- Action decisions (PRD-016 STORY-015) ---


def _insert_action_decision_rows(
    conn: _Connection, rows: Sequence[ActionDecisionRow]
) -> list[int]:
    """The batch's rows on `conn`; their ids in input order (PRD-018 D4).

    Per row, keyed by `row.write_id` when present: `ON CONFLICT(write_id) DO
    NOTHING RETURNING id`, then only when that returned no row (a replay) a
    `SELECT id ... WHERE write_id = %s` on the same connection (see
    `_keyed_row_id`). An unkeyed row is a plain INSERT and its `RETURNING id`.
    `ids` is created inside: a retry
    starts the batch over, and a replay must not append a second set of ids.
    Per-row statements keep input order without depending on multi-row
    `RETURNING` ordering, which PostgreSQL does not guarantee.
    """
    ids: list[int] = []
    for row in rows:
        keyed = row.write_id is not None
        cursor = conn.execute(
            """
            INSERT INTO action_decisions (
                timestamp, audit_id, session_id, user_id, role,
                tool_call_id, tool_name, operation_kind, target_preview,
                arguments_hash, arguments_preview, decision, rule, reason,
                granted_by, classifications, policy_digest, write_id,
                surface, mcp_server, skills, arguments_canonical_hash,
                linked_decision_id, outcome, duration_ms, result_bytes,
                result_hash, result_flags, mcp_config_digest
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                      %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
            + (_ON_WRITE_ID_CONFLICT if keyed else _RETURNING_ID),
            (
                row.timestamp,
                row.audit_id,
                row.session_id,
                row.user_id,
                row.role,
                row.tool_call_id,
                row.tool_name,
                row.operation_kind,
                row.target_preview,
                row.arguments_hash,
                row.arguments_preview,
                row.decision,
                row.rule,
                row.reason,
                row.granted_by,
                row.classifications,
                row.policy_digest,
                row.write_id,
                row.surface,
                row.mcp_server,
                row.skills,
                row.arguments_canonical_hash,
                row.linked_decision_id,
                row.outcome,
                row.duration_ms,
                row.result_bytes,
                row.result_hash,
                row.result_flags,
                row.mcp_config_digest,
            ),
        )
        if keyed:
            ids.append(_keyed_row_id(conn, "action_decisions", cursor, row.write_id))
        else:
            ids.append(cursor.fetchone()["id"])
    return ids


def insert_action_decisions(rows: Sequence[ActionDecisionRow]) -> list[int]:
    """Write one batch of action decision rows (PRD-016 Section 6.10, F10, D8).

    **One unit, so one transaction.** Each row is its own
    `INSERT`, and `_Connection.__exit__` rolls back on any exception, so a
    failure on row *k* leaves no row of the batch: all land or none do. One
    statement per row rather than `executemany` (which reports no per-row id)
    or a multi-row `INSERT ... RETURNING id` (whose row order PostgreSQL does not
    guarantee): one statement per row gives the ids in input order.

    An empty `rows` returns `[]` without opening a session: a response with no
    tool calls costs no round trip.

    **Per-call kind (PRD-018 D4, STORY-004).** When every row carries a
    `write_id` the unit is `IDEMPOTENT`: it is retried on every infrastructure
    failure class, always **from row 1** (the whole block is the unit), and a
    row that already landed meets `ON CONFLICT(write_id) DO NOTHING` and reads
    its original id back (`RETURNING id`, or one `SELECT` on conflict; PRD 6.4's
    "SELECT rather than RETURNING" was reversed so the healthy path adds no
    round trip). One unkeyed row makes the unit `NON_IDEMPOTENT`, exactly as
    before: an `OUTCOME_UNKNOWN` commit is never replayed.
    """
    if not rows:
        return []

    def _op(conn: _Connection) -> list[int]:
        return _insert_action_decision_rows(conn, rows)

    return _unit_of_work(
        "insert_action_decisions", _keyed_kind([row.write_id for row in rows]), _op
    )


def drain_journal_entry(
    audit: Optional[AuditLog],
    decisions: Sequence[ActionDecisionRow],
    *,
    audit_id: Optional[int] = None,
) -> int:
    """Replay one journal entry into the database; return the audit row id
    (PRD-018 F6 drain half, D11, STORY-009).

    **One transaction per entry (D11).** The audit row (when there is one) is
    inserted keyed (`ON CONFLICT(write_id) DO NOTHING RETURNING id`, then one
    `SELECT id` on conflict, see `_keyed_row_id`), and every decision is
    rebuilt with `audit_id` set to THAT id and inserted keyed in the same unit.
    The id is always resolved here by `write_id`, never taken from a cache: the
    journal cannot know the id the database will assign. A decisions-only entry
    (`audit is None`) carries the `audit_id` its audit row already has and
    inserts the decisions alone. The audit row keeps its original `timestamp`
    (`_insert_audit_row` writes `entry.timestamp`). A `closed` entry overwrites
    an `open` or `incomplete` row under its key, and an `open` entry never
    overwrites anything (PRD-025 D2), so the two drain in either order.

    A replay is a no-op: every row meets its own key and writes nothing
    (`DO NOTHING`, or the close's WHERE on a `closed` row), so a crash
    between this commit and the journal's checkpoint costs nothing at the next
    boot. The kind is a literal `IDEMPOTENT`, not `_keyed_kind(...)`: the
    journal refuses an unkeyed row at append (`audit_journal._validate`), and a
    hand-built unkeyed call is refused here with `ValueError` before any
    session opens. The rows are rebuilt inside `_op`, so a retried unit starts
    over from the immutable inputs.
    """
    decisions = tuple(decisions)
    if (audit is None) == (audit_id is None):
        raise ValueError("drain_journal_entry needs exactly one of audit or audit_id")
    if audit is not None and not audit.write_id:
        raise ValueError("drain_journal_entry: the audit row needs a write_id")
    if audit is None and not decisions:
        raise ValueError("drain_journal_entry: a decisions-only entry needs decisions")
    if any(not d.write_id for d in decisions):
        raise ValueError("drain_journal_entry: every decision needs a write_id")

    def _op(conn: _Connection) -> int:
        row_id = _insert_audit_row(conn, audit) if audit is not None else audit_id
        if decisions:
            _insert_action_decision_rows(
                conn, [replace(d, audit_id=row_id) for d in decisions]
            )
        return row_id

    return _unit_of_work("drain_journal_entry", StatementKind.IDEMPOTENT, _op)


def _row_to_action_decision_row(row: Mapping[str, Any]) -> ActionDecisionRow:
    """Map one action_decisions row onto `ActionDecisionRow`, by column name."""
    return ActionDecisionRow(
        id=row["id"],
        timestamp=row["timestamp"],
        audit_id=row["audit_id"],
        session_id=row["session_id"],
        user_id=row["user_id"],
        role=row["role"],
        tool_call_id=row["tool_call_id"],
        tool_name=row["tool_name"],
        operation_kind=row["operation_kind"],
        target_preview=row["target_preview"],
        arguments_hash=row["arguments_hash"],
        arguments_preview=row["arguments_preview"],
        decision=row["decision"],
        rule=row["rule"],
        reason=row["reason"],
        granted_by=row["granted_by"],
        classifications=row["classifications"],
        policy_digest=row["policy_digest"],
        write_id=row["write_id"],
        surface=row["surface"],
        mcp_server=row["mcp_server"],
        skills=row["skills"],
        arguments_canonical_hash=row["arguments_canonical_hash"],
        linked_decision_id=row["linked_decision_id"],
        outcome=row["outcome"],
        duration_ms=row["duration_ms"],
        result_bytes=row["result_bytes"],
        result_hash=row["result_hash"],
        result_flags=row["result_flags"],
        mcp_config_digest=row["mcp_config_digest"],
    )


def list_action_decisions(
    limit: int = 100,
    user_id: Optional[str] = None,
    decision: Optional[str] = None,
    audit_id: Optional[int] = None,
    surface: Optional[str] = None,
    mcp_server: Optional[str] = None,
    outcome: Optional[str] = None,
    linked: Optional[bool] = None,
) -> list[ActionDecisionRow]:
    """The most recent action decisions, newest first (PRD-016 F10).

    **`ORDER BY id DESC`, never by the timestamp.** `timestamp` is a
    second-resolution TEXT column, and every row of one `record()` call shares
    one, so ordering by it ties arbitrarily (PRD-006 Section 13, as
    `list_chat_messages` documents). The identity column is the order.

    `user_id`, `decision` and `audit_id` filter when given and combine with
    AND. The clauses are fixed strings and only the values are bound, so no
    caller text reaches the SQL. `decision` is not validated here: STORY-016's
    router rejects an unknown value with 422, and here one simply matches no
    row. `audit_id` (PRD-017 Section 10) is one request's decisions, by its
    `audit_logs.id`; `idx_action_decisions_audit` serves it, and the router
    rejects a non-integer, zero or negative value with 422.

    PRD-023 D21 / STORY-017 add `surface`, `mcp_server` and `outcome` (each an
    equality, unknown value = no row) and `linked`, all ANDed with the rest:
    `linked=True` is rows carrying a `linked_decision_id`; `linked=False` is
    gateway rows with none (PRD 6.8: an unlinked gateway call is a first-class
    filter), so `/v1` rows are excluded from it by design. `None` means no
    filter, tested with `is`, never by truthiness.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if user_id is not None:
        clauses.append("user_id = %s")
        params.append(user_id)
    if decision is not None:
        clauses.append("decision = %s")
        params.append(decision)
    if audit_id is not None:
        clauses.append("audit_id = %s")
        params.append(audit_id)
    if surface is not None:
        clauses.append("surface = %s")
        params.append(surface)
    if mcp_server is not None:
        clauses.append("mcp_server = %s")
        params.append(mcp_server)
    if outcome is not None:
        clauses.append("outcome = %s")
        params.append(outcome)
    if linked is True:
        clauses.append("linked_decision_id IS NOT NULL")
    elif linked is False:
        clauses.append("(surface = 'mcp' AND linked_decision_id IS NULL)")
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.append(limit)

    def _op(conn: _Connection) -> list[ActionDecisionRow]:
        rows = conn.execute(
            f"SELECT * FROM action_decisions {where}ORDER BY id DESC LIMIT %s",
            tuple(params),
        ).fetchall()
        return [_row_to_action_decision_row(row) for row in rows]

    return _unit_of_work("list_action_decisions", StatementKind.READ, _op)


def update_action_outcome(
    row_id: int,
    outcome: str,
    duration_ms: Optional[int],
    result_bytes: Optional[int],
    result_hash: Optional[str],
    result_flags_json: Optional[str],
) -> None:
    """Record what a forwarded gateway call came to, on its decision row (PRD-023 D21).

    One UPDATE of the five outcome columns, `WHERE id = %s`. IDEMPOTENT: the same
    values written twice are the same row, so an infra retry is safe. An unknown
    `row_id` updates nothing and is not an error. The caller
    (`action_audit.record_outcome`) validates `outcome` and never lets a failure
    reach the response path; this layer stays a plain write.
    """

    def _op(conn: _Connection) -> None:
        conn.execute(
            "UPDATE action_decisions SET outcome = %s, duration_ms = %s, "
            "result_bytes = %s, result_hash = %s, result_flags = %s WHERE id = %s",
            (outcome, duration_ms, result_bytes, result_hash, result_flags_json, row_id),
        )

    _unit_of_work("update_action_outcome", StatementKind.IDEMPOTENT, _op)


#: The link rule of PRD-023 M7, shared by the read (`find_linkable_v1_decision`)
#: and the claim (`insert_mcp_decision_linked`) so the two cannot drift. Rows
#: are aliased `v`; `{placeholders}` is the candidate-name list. Parameters, in
#: order: user_id, server, names..., arguments_canonical_hash, since.
_LINKABLE_V1_CONDITION = """v.user_id = %s AND v.surface = 'v1' AND v.mcp_server = %s
              AND v.tool_name IN ({placeholders})
              AND v.arguments_canonical_hash = %s
              AND v.decision IN ('allow', 'flag')
              AND v.timestamp >= %s
              AND NOT EXISTS (
                  SELECT 1 FROM action_decisions l
                  WHERE l.linked_decision_id = v.id
              )"""


def _link_since(window_seconds: int, now: Optional[datetime]) -> str:
    """The oldest `timestamp` a `/v1` row may carry and still be linked, as TEXT."""
    current = now if now is not None else datetime.now(timezone.utc)
    return (current - timedelta(seconds=window_seconds)).strftime(_TIMESTAMP_FORMAT)


def insert_mcp_discovery(row: McpDiscoveryRow) -> int:
    """Insert one MCP discovery row and return its id (PRD-025 6.8, D11).

    `row.write_id` is required, so the unit is `IDEMPOTENT`: a replay, or a second
    thread with the same key, meets `ON CONFLICT(write_id) DO NOTHING` and reads
    the first row's id back (`_keyed_row_id`). Never journaled: on a failure the
    caller refuses the request.
    """
    if row.write_id is None:
        raise ValueError("insert_mcp_discovery requires a keyed row (write_id)")

    def _op(conn: _Connection) -> int:
        cursor = conn.execute(
            """
            INSERT INTO mcp_discovery (
                timestamp, user_id, role, method, skills, servers, tool_count,
                withheld_count, catalogue_digest, prompt_name, mcp_config_digest,
                write_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """
            + _ON_WRITE_ID_CONFLICT,
            (
                row.timestamp,
                row.user_id,
                row.role,
                row.method,
                row.skills,
                row.servers,
                row.tool_count,
                row.withheld_count,
                row.catalogue_digest,
                row.prompt_name,
                row.mcp_config_digest,
                row.write_id,
            ),
        )
        return _keyed_row_id(conn, "mcp_discovery", cursor, row.write_id)

    return _unit_of_work("insert_mcp_discovery", StatementKind.IDEMPOTENT, _op)


def _row_to_mcp_discovery(row: Mapping[str, Any]) -> McpDiscoveryRow:
    """Map one mcp_discovery row onto `McpDiscoveryRow`, by column name."""
    return McpDiscoveryRow(
        id=row["id"],
        timestamp=row["timestamp"],
        user_id=row["user_id"],
        role=row["role"],
        method=row["method"],
        skills=row["skills"],
        servers=row["servers"],
        tool_count=row["tool_count"],
        withheld_count=row["withheld_count"],
        catalogue_digest=row["catalogue_digest"],
        prompt_name=row["prompt_name"],
        mcp_config_digest=row["mcp_config_digest"],
        write_id=row["write_id"],
    )


def list_mcp_discovery(
    limit: int = 100,
    scope_user_id: Optional[str] = None,
    user_id: Optional[str] = None,
    method: Optional[str] = None,
    since: Optional[str] = None,
) -> tuple[int, list[McpDiscoveryRow]]:
    """The newest discovery rows and how many match in all (PRD-025 F8, D11).

    `scope_user_id` is the caller's read scope and `user_id` the requested
    filter: two clauses, ANDed, so the filter can never replace the scope.
    `since` is inclusive and compared as TEXT, so it must already be in the
    stored `...Z` form. `None` means no filter, tested with `is`.

    The total is `COUNT(*) OVER()` in the rows' own statement: same filters,
    same snapshot, not capped by `limit`. `limit` must be at least 1, or no
    row carries it. `ORDER BY id DESC`, as `list_action_decisions`.
    """
    clauses: list[str] = []
    params: list[Any] = []
    if scope_user_id is not None:
        clauses.append("user_id = %s")
        params.append(scope_user_id)
    if user_id is not None:
        clauses.append("user_id = %s")
        params.append(user_id)
    if method is not None:
        clauses.append("method = %s")
        params.append(method)
    if since is not None:
        clauses.append("timestamp >= %s")
        params.append(since)
    where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
    params.append(limit)

    def _op(conn: _Connection) -> tuple[int, list[McpDiscoveryRow]]:
        rows = conn.execute(
            f"SELECT *, COUNT(*) OVER() AS total FROM mcp_discovery {where}"
            "ORDER BY id DESC LIMIT %s",
            tuple(params),
        ).fetchall()
        total = rows[0]["total"] if rows else 0
        return total, [_row_to_mcp_discovery(row) for row in rows]

    return _unit_of_work("list_mcp_discovery", StatementKind.READ, _op)


def insert_mcp_decision_linked(
    row: ActionDecisionRow,
    candidate_names: Sequence[str],
    window_seconds: int,
    *,
    now: Optional[datetime] = None,
) -> int:
    """Insert one gateway row, claiming the `/v1` alias row it continues (PRD-023 M7, D21).

    `INSERT ... SELECT` reads the newest row meeting `_LINKABLE_V1_CONDITION` (the
    caller's, for `row.mcp_server`, a name in `candidate_names`,
    `row.arguments_canonical_hash`, within `window_seconds`, not already some row's
    `linked_decision_id`) and writes `linked_decision_id = its id` and
    `audit_id = its audit_id` on the new row. The `LEFT JOIN` keeps the insert when
    nothing matches (both fields stay as `row` carries them).

    **One claim at a time.** "Not already linked" is a look at other rows, and two
    transactions that look before either commits both see the `/v1` row as free. So
    calls that could match the same row (same user, server and arguments) take the
    same advisory lock first, held until commit: the second one looks only after the
    first one's row is visible, and one alias row is linked at most once. The lock is
    its own statement because a statement sees the rows committed when it *starts*.

    A
    replay of a landed `write_id` meets the conflict and reads its original
    id back (`_keyed_row_id`). `row.write_id` is required; the unit is
    `IDEMPOTENT`. No candidate names (an unconfigured server) is a plain
    keyed insert: no claim is attempted.
    """
    if row.write_id is None:
        raise ValueError("insert_mcp_decision_linked requires a keyed row (write_id)")
    names = list(candidate_names)
    if not names or row.mcp_server is None or row.arguments_canonical_hash is None:
        return insert_action_decisions([row])[0]
    since = _link_since(window_seconds, now)
    placeholders = ", ".join("%s" for _ in names)

    def _op(conn: _Connection) -> int:
        conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
            (f"mcp-link:{row.user_id}:{row.mcp_server}:{row.arguments_canonical_hash}",),
        )
        cursor = conn.execute(
            f"""
            INSERT INTO action_decisions (
                timestamp, audit_id, session_id, user_id, role,
                tool_call_id, tool_name, operation_kind, target_preview,
                arguments_hash, arguments_preview, decision, rule, reason,
                granted_by, classifications, policy_digest, write_id,
                surface, mcp_server, skills, arguments_canonical_hash,
                linked_decision_id, outcome, duration_ms, result_bytes,
                result_hash, result_flags, mcp_config_digest
            )
            SELECT %s, COALESCE(c.audit_id, %s), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                   %s, %s, %s, %s, %s, %s, %s, %s, c.id, %s, %s, %s, %s, %s, %s
            FROM (SELECT 1) one
            LEFT JOIN (
                SELECT v.id, v.audit_id FROM action_decisions v
                WHERE {_LINKABLE_V1_CONDITION.format(placeholders=placeholders)}
                ORDER BY v.id DESC
                LIMIT 1
            ) c ON true
            """
            + _ON_WRITE_ID_CONFLICT,
            (
                row.timestamp,
                row.audit_id,
                row.session_id,
                row.user_id,
                row.role,
                row.tool_call_id,
                row.tool_name,
                row.operation_kind,
                row.target_preview,
                row.arguments_hash,
                row.arguments_preview,
                row.decision,
                row.rule,
                row.reason,
                row.granted_by,
                row.classifications,
                row.policy_digest,
                row.write_id,
                row.surface,
                row.mcp_server,
                row.skills,
                row.arguments_canonical_hash,
                row.outcome,
                row.duration_ms,
                row.result_bytes,
                row.result_hash,
                row.result_flags,
                row.mcp_config_digest,
                row.user_id,
                row.mcp_server,
                *names,
                row.arguments_canonical_hash,
                since,
            ),
        )
        return _keyed_row_id(conn, "action_decisions", cursor, row.write_id)

    return _unit_of_work("insert_mcp_decision_linked", StatementKind.IDEMPOTENT, _op)


def find_linkable_v1_decision(
    user_id: str,
    server: str,
    tool_names: Sequence[str],
    arguments_canonical_hash: str,
    window_seconds: int,
    *,
    now: Optional[datetime] = None,
) -> Optional[ActionDecisionRow]:
    """The newest unclaimed `/v1` alias decision a gateway call may link to (PRD-023 M7).

    A row qualifies when it is the caller's, `surface = 'v1'`, for `server`,
    with a `tool_name` in `tool_names` (the exact candidate names, alias prefix
    included: alias rows keep the raw `/v1` name the model emitted) and the same
    `arguments_canonical_hash`, was allowed or flagged (a deny never ran), is no
    older than `window_seconds`, and is not already some row's
    `linked_decision_id`. Newest first by `id`, never by the second-resolution
    timestamp. An empty `tool_names` returns None without a query.

    The window is computed here and compared as TEXT, as `find_duplicate_timestamp`
    does; `now` is injectable so tests need no sleeps. Read-only: claiming the
    row (two calls matching one) is the caller's to close (STORY-016).
    """
    names = list(tool_names)
    if not names:
        return None
    since = _link_since(window_seconds, now)
    placeholders = ", ".join("%s" for _ in names)

    def _op(conn: _Connection) -> Optional[ActionDecisionRow]:
        row = conn.execute(
            f"""
            SELECT * FROM action_decisions v
            WHERE {_LINKABLE_V1_CONDITION.format(placeholders=placeholders)}
            ORDER BY v.id DESC
            LIMIT 1
            """,
            (user_id, server, *names, arguments_canonical_hash, since),
        ).fetchone()
        return _row_to_action_decision_row(row) if row is not None else None

    return _unit_of_work("find_linkable_v1_decision", StatementKind.READ, _op)


def count_action_decisions() -> dict[str, int]:
    """How many action decisions of each kind, over the whole table (PRD-016 F10).

    Every decision in `ACTION_DECISION_VALUES` is a key, 0 when it has no
    rows, so an empty table reads `{"allow": 0, "flag": 0, "deny": 0}` --
    what STORY-016's `/stats` reports.
    """
    counts = {value: 0 for value in ACTION_DECISION_VALUES}

    def _op(conn: _Connection) -> list[_Row]:
        return conn.execute(
            "SELECT decision, COUNT(*) AS n FROM action_decisions GROUP BY decision"
        ).fetchall()

    rows = _unit_of_work("count_action_decisions", StatementKind.READ, _op)
    for row in rows:
        counts[row["decision"]] = row["n"]
    return counts
