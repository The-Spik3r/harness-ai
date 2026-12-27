"""A scripted fault injector for the storage layer (PRD-018 STORY-003, D18).

`FaultScript` wraps `database._open_connection` so every connection the pool opens is a
`_FaultyConnection`: a proxy over the real one that raises a scripted psycopg exception
from `connect`, `execute`, `commit` or `rollback`, and otherwise forwards. Request it
through the `faulty_db` fixture in `tests/conftest.py`.

**A new exception is raised on every fire, of psycopg's own type.** The proxy stands
*under* `_Connection`, which classifies by type and SQLSTATE, so the application cannot
tell a fired fault from the driver (the `_RecordedConnection` rule, `tests/conftest.py`).

**What each fault models.**

| op / when | what the proxy does | models |
|---|---|---|
| `connect` | raises, opens nothing | `NOT_SENT`: the server refused, or is not there |
| `execute` / `before` | raises, does not forward | a connection lost before the statement ran, or a statement the server gave up on |
| `execute` / `after` | forwards, then raises | a response lost **inside an open transaction**: the server rolls back when the client is gone, so nothing lands |
| `commit` / `before` | `real.rollback()`, then raises | a connection lost before the server saw the COMMIT |
| `commit` / `after` | `real.commit()`, then raises | **the effect landed and the response was lost**: the only honest landed `OUTCOME_UNKNOWN` |
| `rollback` / either | `real.rollback()`, then raises | a connection that died under the body's own error |

**Matching.** `execute` faults match by the whitespace-normalised, upper-cased
prefix `sql`; the others match by occurrence only, except that a
`commit` fault with `follows` set matches only when the last `execute` on that connection
started with it (STORY-013: "the commit of `admit_usage`" without counting commits;
every unit commits, so the n-th commit moves whenever a read is added). `nth` is
1-based among the calls a fault matches, counted across every connection the script
opened, and `times` consecutive matches fail from there. The idle probe's
`SELECT 1` goes through the proxy too, so give an `execute` fault a specific `sql`
prefix rather than the empty one.

**Layering.** `install()` wraps whatever `database._open_connection` is at that moment,
which in a `db` test is PRD-014's recorder, so every forwarded call is still recorded and
a failing test still gets its `storage diagnostics` section.
"""

import threading
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Callable, Literal

import psycopg
from psycopg import errors

from app.db import database

# --- What can go wrong. Each makes a new exception; its class is in brackets. ---


def CONNECT_REFUSED() -> psycopg.Error:  # noqa: N802 -- used as a constant, like the rest
    """Nobody is listening. For `op="connect"`. [NOT_SENT]"""
    return psycopg.OperationalError(
        'connection failed: connection to server at "127.0.0.1", port 5432 failed: Connection refused'
    )


def CONNECTION_LOST() -> psycopg.Error:  # noqa: N802
    """The socket closed. libpq has no SQLSTATE for it. [DEAD_STREAM; OUTCOME_UNKNOWN on `commit`]"""
    return psycopg.OperationalError(
        "consuming input failed: server closed the connection unexpectedly"
    )


def ADMIN_SHUTDOWN() -> psycopg.Error:  # noqa: N802
    """57P01, a server being restarted. [DEAD_STREAM; OUTCOME_UNKNOWN on `commit`]"""
    return errors.AdminShutdown("terminating connection due to administrator command")


def NO_ANSWER() -> psycopg.Error:  # noqa: N802
    """The client's own deadline. [DEAD_STREAM; OUTCOME_UNKNOWN on `commit`]"""
    return errors._WaitTimeout("wait timeout expired")


def DEADLOCK() -> psycopg.Error:  # noqa: N802
    """40P01. [ROLLED_BACK]"""
    return errors.DeadlockDetected("deadlock detected")


def STATEMENT_TIMEOUT() -> psycopg.Error:  # noqa: N802
    """57014. [ROLLED_BACK; OUTCOME_UNKNOWN on `commit`]"""
    return errors.QueryCanceled("canceling statement due to statement timeout")


class _UniqueSessionId(errors.UniqueViolation):
    diag = SimpleNamespace(
        column_name=None,
        table_name="chat_sessions",
        constraint_name="chat_sessions_pkey",
        message_primary='duplicate key value violates unique constraint "chat_sessions_pkey"',
    )


def UNIQUE_SESSION_ID() -> psycopg.Error:  # noqa: N802
    """The primary-key violation `create_chat_session` can meet on a replay. [STATEMENT]"""
    return _UniqueSessionId("duplicate key value violates unique constraint")


def _normalised(sql: str) -> str:
    return " ".join(str(sql).split()).upper()


@dataclass(frozen=True)
class Fault:
    """One scripted failure. See the module docstring for the semantics table."""

    error: Callable[[], psycopg.Error]  # called for a new exception each time
    op: Literal["connect", "execute", "commit", "rollback"] = "execute"
    sql: str = ""  # execute only: prefix of the normalised SQL
    nth: int = 1  # 1-based, among the calls this fault matches
    times: int = 1  # consecutive matching calls that fail, from `nth`
    when: Literal["before", "after"] = "before"
    follows: str = ""  # commit only: prefix of the last execute on the same connection

    def matches(self, op: str, sql: str, last_sql: str = "") -> bool:
        if op != self.op:
            return False
        if op == "commit":
            return _normalised(last_sql).startswith(self.follows.upper())
        return op != "execute" or _normalised(sql).startswith(self.sql.upper())


class FaultScript:
    """The faults to fire and a record of what reached the driver."""

    def __init__(self, *faults: Fault) -> None:
        self._lock = threading.Lock()
        self._faults: list[Fault] = list(faults)
        self._seen: dict[int, int] = {}  # id(fault) -> matches so far
        self.calls: list[tuple[str, str]] = []  # (op, first 60 chars of normalised SQL)
        self.fired: list[Fault] = []
        self.connects = 0
        self._forwarded: list[str] = []  # normalised SQL of executes the real connection saw
        self._active = False

    def add(self, *faults: Fault) -> None:
        """Append faults mid-test (after seeding, say)."""
        with self._lock:
            self._faults.extend(faults)

    def clear(self) -> None:
        """Drop every fault and its match counts: the outage is over (STORY-013)."""
        with self._lock:
            self._faults.clear()
            self._seen.clear()

    def forwarded(self, sql_prefix: str) -> int:
        """How many executes starting with `sql_prefix` reached the real connection."""
        prefix = sql_prefix.upper()
        with self._lock:
            return sum(1 for sql in self._forwarded if sql.startswith(prefix))

    def _decide(self, op: str, sql: str = "", last_sql: str = "") -> "Fault | None":
        """Record the call and return the fault that fires on it, if any."""
        with self._lock:
            self.calls.append((op, _normalised(sql)[:60]))
            for fault in self._faults:
                if not fault.matches(op, sql, last_sql):
                    continue
                seen = self._seen.get(id(fault), 0) + 1
                self._seen[id(fault)] = seen
                if fault.nth <= seen < fault.nth + fault.times:
                    self.fired.append(fault)
                    return fault
        return None

    def _note_forwarded(self, sql: str) -> None:
        with self._lock:
            self._forwarded.append(_normalised(sql))

    def install(self, monkeypatch) -> None:
        """Wrap the current `database._open_connection` and drop the pooled connections."""
        previous = database._open_connection
        self._active = True

        def connect():
            if self._active:
                fault = self._decide("connect")
                if fault is not None:
                    raise fault.error()
            real = previous()
            if not self._active:
                return real
            with self._lock:
                self.connects += 1
            return _FaultyConnection(real, self)

        monkeypatch.setattr(database, "_open_connection", connect)
        database._renew_pool()

    def uninstall(self) -> None:
        """Stop proxying and drop the pooled connections, so the next test starts clean."""
        self._active = False
        database._renew_pool()


class _FaultyConnection:
    """Forwards to the real connection, raising the script's faults (module docstring)."""

    _OWN = ("_real", "_script", "_last_sql")

    def __init__(self, real, script: FaultScript) -> None:
        self._real = real
        self._script = script
        self._last_sql = ""  # the last execute on this connection, for `Fault.follows`

    def __setattr__(self, name, value) -> None:
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._real, name, value)

    def execute(self, sql, *parameters):
        self._last_sql = sql
        fault = self._script._decide("execute", sql)
        if fault is not None and fault.when == "before":
            raise fault.error()
        self._script._note_forwarded(sql)
        cursor = self._real.execute(sql, *parameters)
        if fault is not None:
            raise fault.error()
        return cursor

    def commit(self):
        fault = self._script._decide("commit", last_sql=self._last_sql)
        if fault is None:
            return self._real.commit()
        if fault.when == "after":
            self._real.commit()  # the effect landed; the response is what was lost
        else:
            self._real.rollback()  # the lost connection took its transaction with it
        raise fault.error()

    def rollback(self):
        fault = self._script._decide("rollback")
        if fault is None:
            return self._real.rollback()
        self._real.rollback()
        raise fault.error()

    def __getattr__(self, name):
        return getattr(self._real, name)
