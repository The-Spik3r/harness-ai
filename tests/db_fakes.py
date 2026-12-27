"""Fake connections under the real pool, wrapper and retry loop: no database, no Docker.

`World` stands in for the server in the non-`db` storage tests. It replaces
`database._open_connection`, the one place that opens a socket, and the clock and sleep
of the retry loop. Everything above that -- `_Pool`, `_Connection`, `_classify`,
`_unit_of_work` -- is the code under test.
"""

from types import SimpleNamespace

from psycopg import errors
from psycopg.pq import TransactionStatus

from app.db import database
from app.db.database import _unit_of_work


def refusal(base, message, **diag):
    """A maker of `base` with the `diag` fields a server would send, which cannot be set."""
    fields = {"column_name": None, "table_name": None, "constraint_name": None, **diag}
    made = type(
        base.__name__,
        (base,),
        {"diag": SimpleNamespace(message_primary=message, **fields)},
    )
    detail = "\nDETAIL:  Key (token_hash)=(s3cret-row-value) already exists."
    return lambda: made(message + detail)


UNIQUE_TOKEN_HASH = refusal(
    errors.UniqueViolation,
    'duplicate key value violates unique constraint "idx_users_token_hash"',
    table_name="users",
    constraint_name="idx_users_token_hash",
)
NOT_NULL_ROLE = refusal(
    errors.NotNullViolation,
    'null value in column "role" of relation "users" violates not-null constraint',
    table_name="users",
    column_name="role",
)
NO_TABLE = refusal(errors.UndefinedTable, 'relation "users" does not exist')


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)
        self.rowcount = len(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows

    def __iter__(self):
        return iter(self._rows)


class FakeConnection:
    """What the pool and the wrapper use of a psycopg connection.

    `fail` maps `execute` / `commit` / `rollback` to an exception maker.
    """

    def __init__(self, fail=None, rows=((1,),)):
        self.fail = fail if callable(fail) else lambda: dict(fail or {})
        self.rows = rows
        self.executes = []  # (sql, parameters)
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self.deadline = None
        self.generation = 0
        self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)

    def _maybe(self, op):
        make = self.fail().get(op)
        if make is not None:
            raise make()

    def execute(self, sql, parameters=None):
        self.executes.append((sql, parameters))
        self.info.transaction_status = TransactionStatus.INTRANS
        self._maybe("execute")
        return _Cursor(self.rows)

    def commit(self):
        self.commits += 1
        self._maybe("commit")
        self.info.transaction_status = TransactionStatus.IDLE

    def rollback(self):
        self.rollbacks += 1
        self._maybe("rollback")
        self.info.transaction_status = TransactionStatus.IDLE

    def close(self):
        self.closed = True


class World:
    """One failure script per attempt, a fake clock, and the retry seams patched.

    `scripts[i]` maps `connect` / `execute` / `commit` / `rollback` to an exception
    maker for attempt `i + 1`; attempts after the last script are healthy. An attempt is
    one borrowing from the pool, so a connection that survives a failure is asked again,
    as a real one is. `jitter` is handed the cap.
    """

    def __init__(self, monkeypatch, *scripts, jitter=lambda cap: cap):
        self.scripts = list(scripts)
        self.opened = []  # every connection opened
        self.lent = []  # the connection of each attempt; None when connecting failed
        self.sleeps = []
        self.caps = []
        self.now = 0.0
        self.runs = 0
        self._jitter = jitter
        self.pool = _LendingPool(self)
        monkeypatch.setattr(database, "_shared_pool", lambda: self.pool)
        monkeypatch.setattr(database, "_open_connection", self._open)
        monkeypatch.setattr(database, "_retry_sleep", self._sleep)
        monkeypatch.setattr(database, "_retry_clock", lambda: self.now)
        monkeypatch.setattr(database, "_retry_jitter", self._jitter_of)

    def script(self):
        attempt = len(self.lent)
        return self.scripts[attempt - 1] if 0 < attempt <= len(self.scripts) else {}

    def _open(self):
        make = self.script().get("connect")
        if make is not None:
            raise make()
        connection = FakeConnection(self.script)
        self.opened.append(connection)
        return connection

    def _sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def _jitter_of(self, cap):
        self.caps.append(cap)
        return self._jitter(cap)

    def fn(self, advance=0.0):
        """A re-runnable unit body: one execute, one fetchone. `advance` moves the clock."""

        def body(conn):
            self.runs += 1
            self.now += advance
            conn.execute("SELECT 1").fetchone()
            return "ok"

        return body

    def run(self, kind, fn=None, name="op"):
        return _unit_of_work(name, kind, fn or self.fn())


class _LendingPool(database._Pool):
    def __init__(self, world):
        super().__init__(4)
        self._world = world

    def acquire(self):
        self._world.lent.append(None)
        self._world.lent[-1] = super().acquire()
        return self._world.lent[-1]
