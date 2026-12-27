"""libSQL against PostgreSQL as this app's storage: what a commit costs and what it freezes.

A spike in the shape of `scripts/measure_usage_latency.py`: it *records* numbers and
asserts none. It exists to decide, and later to re-check, the move from the libSQL
driver to PostgreSQL (`.agents/spikes/postgres-evaluation.md` holds the results).

**Raw drivers, not the app.** `libsql` runs the way the app used it, one client shared
by every thread; `postgres` runs psycopg with one connection per thread. The statements
and the row shape are the app's. The app-level numbers come from `--mode app`, which
imports `app.db.database` from the tree `--before` names and then from this one, so the
same script measures the application before the change and after it. Its `e2e` part
runs each tree's API as a process and posts `/query` against the stub provider.

**Interleaved.** Each write measure runs in short time-boxed blocks that alternate
between the backends, so drift on the host (other containers, thermal, Docker Desktop's
VM) lands on both. The first block of each backend is a discarded warm-up.

**The pause runs in another process.** The libSQL driver holds the GIL for the whole
call, so a process stalled in it cannot unpause its own server. `--pauser` is that
process: it pauses, sleeps, and unpauses in a `finally`; a second one, the watchdog,
unpauses once more later in case the first was killed.

It drops and creates tables, so it refuses any host that is not this machine.

    docker run -d --name harness-libsql-bench -p 8130:8080 -e SQLD_NODE=primary \\
      -v harness-libsql-bench-data:/var/lib/sqld ghcr.io/tursodatabase/libsql-server@sha256:6dd3...3a67
    docker run -d --name harness-pg-bench -p 5433:5432 -e POSTGRES_PASSWORD=bench \\
      -v harness-pg-bench-data:/var/lib/postgresql/data postgres:17.11@sha256:ff87138949ad9a46f32ff23bd6852b52ce024a13dffe9b4087be98292cdd3b4f

    python scripts/bench_storage.py --mode raw --out raw.json
    git archive 9d5f4dd | tar -x -C <dir>   # the last libSQL version
    python scripts/bench_storage.py --mode app --before <dir> --out app.json
"""

import argparse
import json
import os
import platform
import re
import socket
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import httpx

LIBSQL_URL = "http://127.0.0.1:8130"
LIBSQL_CONTAINER = "harness-libsql-bench"
POSTGRES_URL = "postgresql://postgres:bench@127.0.0.1:5433/postgres"
POSTGRES_CONTAINER = "harness-pg-bench"

_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

TEXT, INT, FLAG = "TEXT", "INT", "FLAG"
#: `audit_logs`' columns (app/db/models.py) and the kind of value each holds.
AUDIT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("timestamp", TEXT), ("user_id", TEXT), ("device", TEXT), ("prompt_hash", TEXT),
    ("prompt_preview", TEXT), ("response_hash", TEXT), ("response_preview", TEXT),
    ("model_used", TEXT), ("tokens_used", INT), ("was_duplicate_blocked", FLAG),
    ("suspicious_pattern", TEXT), ("success", FLAG), ("error_message", TEXT),
    ("pii_detected_input", FLAG), ("pii_detected_output", FLAG), ("pii_entities", TEXT),
    ("role", TEXT), ("denied_permission", TEXT), ("session_id", TEXT), ("dedup_key", TEXT),
    ("pattern_action", TEXT), ("ingress", TEXT), ("input_tokens", INT),
    ("output_tokens", INT), ("limit_exceeded", TEXT), ("write_id", TEXT),
    ("provider", TEXT), ("attempt", INT), ("request_id", TEXT),
)


def audit_values(n: int, user: str = "bench-user", key: Optional[str] = None) -> tuple:
    """One plausible answered request. `n` spreads users, keys and days for the reads."""
    values = {
        "timestamp": f"2026-12-{1 + n % 25:02d}T{n % 24:02d}:{n % 60:02d}:{(n // 60) % 60:02d}Z",
        "user_id": user, "device": "bench", "prompt_hash": uuid.uuid4().hex * 2,
        "prompt_preview": "summarise the quarterly report for the board " * 4,
        "response_hash": uuid.uuid4().hex * 2, "response_preview": "the report says " * 12,
        "model_used": f"openai/gpt-{n % 7}", "tokens_used": 500 + n % 900,
        "was_duplicate_blocked": int(n % 50 == 0), "suspicious_pattern": None,
        "success": int(n % 20 != 0), "error_message": None, "pii_detected_input": int(n % 9 == 0),
        "pii_detected_output": 0, "pii_entities": "PERSON,EMAIL_ADDRESS" if n % 9 == 0 else None,
        "role": "user", "denied_permission": None, "session_id": None,
        "dedup_key": f"key-{n}", "pattern_action": None, "ingress": "query",
        "input_tokens": 300, "output_tokens": 200, "limit_exceeded": None,
        "write_id": key or uuid.uuid4().hex, "provider": "openrouter", "attempt": 1,
        "request_id": uuid.uuid4().hex,
    }
    return tuple(values[name] for name, _ in AUDIT_COLUMNS)


_NAMES = ", ".join(name for name, _ in AUDIT_COLUMNS)
_PRIOR = (
    "success = 1 AND was_duplicate_blocked = 0 AND denied_permission IS NULL "
    "AND (pattern_action IS NULL OR pattern_action <> 'flag') AND limit_exceeded IS NULL"
)


def _summary_sql(mark: str, rows: str, ranked: Callable[[str], str], split: str) -> str:
    """The admin summary: one statement of scalar subqueries, as `_SUMMARY_SQL` is."""
    top = lambda column: (  # noqa: E731
        f"SELECT {column} AS v FROM audit_logs WHERE {column} IS NOT NULL "
        f"GROUP BY {column} ORDER BY COUNT(*) DESC, {column} LIMIT 5"
    )
    counts = ", ".join(
        f"(SELECT COUNT(*) FROM audit_logs WHERE {where})"
        for where in (
            "was_duplicate_blocked = 1", "suspicious_pattern IS NOT NULL", "success = 1",
            "pii_detected_input = 1 OR pii_detected_output = 1", "limit_exceeded IS NOT NULL",
            "success = 1 AND attempt > 1", "attempt IS NOT NULL AND success = 0",
        )
    )
    return f"""{split} SELECT {rows}, (SELECT COUNT(*) FROM audit_logs),
        (SELECT COUNT(DISTINCT user_id) FROM audit_logs), {counts},
        (SELECT COALESCE(SUM(input_tokens), 0) FROM audit_logs),
        (SELECT COALESCE(SUM(output_tokens), 0) FROM audit_logs),
        {ranked(top('model_used'))}, {ranked(top('user_id'))}, {ranked(top('provider'))},
        {ranked("SELECT entity AS v FROM split WHERE entity IS NOT NULL GROUP BY entity ORDER BY COUNT(*) DESC, entity LIMIT 5")}"""


class Libsql:
    """The app's old arrangement: one client, one transaction, every thread."""

    name, mark, container, url = "libsql", "?", LIBSQL_CONTAINER, LIBSQL_URL

    def __init__(self) -> None:
        import libsql

        self._driver = libsql
        self._client = libsql.connect(self.url)

    def connect(self) -> Any:
        return self._client

    fresh = property(lambda self: self._driver.connect(self.url))

    def ddl(self) -> list[str]:
        kinds = {TEXT: "TEXT", INT: "INTEGER", FLAG: "INTEGER NOT NULL DEFAULT 0"}
        columns = ", ".join(f"{name} {kinds[kind]}" for name, kind in AUDIT_COLUMNS)
        return [
            f"CREATE TABLE audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, {columns})",
            "CREATE TABLE users (user_id TEXT PRIMARY KEY NOT NULL, role TEXT NOT NULL, "
            "token_hash TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)",
        ]

    summary = _summary_sql(
        "?",
        "(SELECT json_group_array(json_object('id', id, 'timestamp', timestamp, 'user_id', user_id, "
        "'prompt_preview', prompt_preview, 'response_preview', response_preview, 'model_used', model_used)) "
        "FROM (SELECT * FROM audit_logs ORDER BY timestamp DESC LIMIT 100))",
        lambda sql: f"(SELECT json_group_array(v) FROM ({sql}))",
        "WITH RECURSIVE split(entity, rest) AS (SELECT NULL, pii_entities || ',' FROM audit_logs "
        "WHERE pii_entities IS NOT NULL UNION ALL SELECT substr(rest, 1, instr(rest, ',') - 1), "
        "substr(rest, instr(rest, ',') + 1) FROM split WHERE rest <> '')",
    )


class Postgres:
    """psycopg 3, one connection per thread, server defaults (fsync, synchronous_commit on)."""

    name, mark, container, url = "postgres", "%s", POSTGRES_CONTAINER, POSTGRES_URL

    def __init__(self) -> None:
        import psycopg

        self._driver = psycopg
        self._local = threading.local()

    def connect(self) -> Any:
        if getattr(self._local, "conn", None) is None:
            self._local.conn = self.fresh
        return self._local.conn

    fresh = property(lambda self: self._driver.connect(self.url))

    def ddl(self) -> list[str]:
        kinds = {TEXT: "TEXT", INT: "BIGINT", FLAG: "BIGINT NOT NULL DEFAULT 0"}
        columns = ", ".join(f"{name} {kinds[kind]}" for name, kind in AUDIT_COLUMNS)
        return [
            f"CREATE TABLE audit_logs (id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, {columns})",
            "CREATE TABLE users (user_id TEXT PRIMARY KEY, role TEXT NOT NULL, "
            "token_hash TEXT NOT NULL, active BIGINT NOT NULL DEFAULT 1, created_at TEXT NOT NULL)",
        ]

    summary = _summary_sql(
        "%s",
        "(SELECT json_agg(r)::text FROM (SELECT id, timestamp, user_id, prompt_preview, response_preview, "
        "model_used FROM audit_logs ORDER BY timestamp DESC LIMIT 100) r)",
        lambda sql: f"(SELECT json_agg(v)::text FROM ({sql}) t)",
        "WITH split AS (SELECT string_to_table(pii_entities, ',') AS entity FROM audit_logs "
        "WHERE pii_entities IS NOT NULL)",
    )


def setup(backend: Any) -> None:
    conn = backend.connect()
    for table in ("audit_logs", "users"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    for statement in backend.ddl():
        conn.execute(statement)
    conn.execute("CREATE INDEX idx_audit_logs_dedup ON audit_logs(user_id, dedup_key, timestamp)")
    conn.execute("CREATE UNIQUE INDEX idx_audit_logs_write_id ON audit_logs(write_id)")
    conn.execute("CREATE UNIQUE INDEX idx_users_token_hash ON users(token_hash)")
    conn.commit()


def insert_sql(backend: Any, rows: int = 1) -> str:
    one = "(" + ", ".join([backend.mark] * len(AUDIT_COLUMNS)) + ")"
    return f"INSERT INTO audit_logs ({_NAMES}) VALUES {', '.join([one] * rows)}"


def keyed_insert(backend: Any, conn: Any, n: int, key: Optional[str] = None) -> int:
    sql = insert_sql(backend) + " ON CONFLICT(write_id) DO NOTHING RETURNING id"
    return conn.execute(sql, audit_values(n, key=key)).fetchone()[0]


# --- measuring ---------------------------------------------------------------


class Heartbeat:
    """A thread that ticks every 5 ms and keeps the longest silence it saw."""

    def __enter__(self) -> "Heartbeat":
        self.max_gap, self._stop = 0.0, threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        time.sleep(0.05)
        self.max_gap = 0.0
        return self

    def _run(self) -> None:
        last = time.perf_counter()
        while not self._stop.is_set():
            time.sleep(0.005)
            now = time.perf_counter()
            self.max_gap = max(self.max_gap, now - last)
            last = now

    def __exit__(self, *exc: Any) -> None:
        time.sleep(0.02)  # let the tick that spans the last call land
        self._stop.set()
        self._thread.join()


def percentile(samples: list[float], q: float) -> float:
    ordered = sorted(samples)
    return ordered[min(len(ordered) - 1, max(0, round(q * len(ordered) + 0.5) - 1))]


def summarise(samples: list[float]) -> dict:
    """Milliseconds."""
    if not samples:
        return {"n": 0}
    return {
        "n": len(samples), "p50": round(percentile(samples, 0.5) * 1000, 2),
        "p95": round(percentile(samples, 0.95) * 1000, 2),
        "max": round(max(samples) * 1000, 2),
        "stdev": round(statistics.pstdev(samples) * 1000, 2),
    }


def write_block(write: Callable[[int], Any], threads: int, seconds: float) -> dict:
    """`threads` callers of `write` for `seconds`: latencies, throughput, freeze, errors."""
    samples: list[float] = []
    errors: list[str] = []
    lock, start = threading.Lock(), threading.Barrier(threads + 1)

    def worker(index: int) -> None:
        mine, failed, n = [], [], index * 1_000_000
        start.wait()
        while time.perf_counter() < deadline[0]:
            n += 1
            began = time.perf_counter()
            try:
                write(n)
            except Exception as exc:  # noqa: BLE001 -- counted by type, never quoted
                failed.append(type(exc).__name__)
            else:
                mine.append(time.perf_counter() - began)
        with lock:
            samples.extend(mine)
            errors.extend(failed)

    deadline = [float("inf")]
    pool = [threading.Thread(target=worker, args=(i,)) for i in range(threads)]
    for thread in pool:
        thread.start()
    with Heartbeat() as heart:
        began = time.perf_counter()
        deadline[0] = began + seconds
        start.wait()
        for thread in pool:
            thread.join()
        elapsed = time.perf_counter() - began
    return {"samples": samples, "elapsed": elapsed, "errors": len(errors), "freeze": heart.max_gap}


def merge(blocks: list[dict]) -> dict:
    samples = [s for block in blocks for s in block["samples"]]
    rates = [round(len(b["samples"]) / b["elapsed"], 1) for b in blocks]
    return {
        **summarise(samples), "per_second": round(len(samples) / sum(b["elapsed"] for b in blocks), 1),
        "per_second_by_round": rates, "errors": sum(b["errors"] for b in blocks),
        "heartbeat_max_gap_ms": round(max(b["freeze"] for b in blocks) * 1000, 1),
    }


# --- the pause, always from another process ------------------------------------


def pauser(container: str, delay: float, seconds: float) -> None:
    time.sleep(delay)
    try:
        if seconds:
            subprocess.run(["docker", "pause", container], capture_output=True)
            time.sleep(seconds)
    finally:
        subprocess.run(["docker", "unpause", container], capture_output=True)


def spawn_pause(container: str, delay: float, seconds: float) -> list[subprocess.Popen]:
    """The pauser and its watchdog, which unpauses again well after it should have."""
    me = [sys.executable, os.path.abspath(__file__), "--pauser", container]
    return [
        subprocess.Popen(me + [str(delay), str(seconds)]),
        subprocess.Popen(me + [str(delay + seconds + 15), "0"]),
    ]


def is_paused(container: str) -> bool:
    out = subprocess.run(
        ["docker", "inspect", "-f", "{{.State.Paused}}", container], capture_output=True, text=True
    )
    return out.stdout.strip() == "true"


def wait_for_pause(container: str, paused: bool, limit: float = 60) -> None:
    ends = time.monotonic() + limit
    while is_paused(container) is not paused and time.monotonic() < ends:
        time.sleep(0.05)


def under_pause(container: str, call: Callable[[], Any], seconds: float = 6.0) -> dict:
    """`call` started while the server is paused: how long it took and what it froze."""
    helpers = spawn_pause(container, 0.0, seconds)
    wait_for_pause(container, True)
    with Heartbeat() as heart:
        began = time.perf_counter()
        try:
            call()
            outcome = "ok"
        except Exception as exc:  # noqa: BLE001 -- the outcome is the measurement
            outcome = type(exc).__name__
        took = time.perf_counter() - began
    helpers[0].wait()
    helpers[1].kill()
    wait_for_pause(container, False)
    return {
        "call_seconds": round(took, 2), "outcome": outcome,
        "heartbeat_max_gap_seconds": round(heart.max_gap, 2), "paused_seconds": seconds,
    }


# --- raw mode -------------------------------------------------------------------


def raw_lost_row(backend: Any) -> dict:
    """A inserts and waits, B rolls back, A commits: is A's row there?"""
    key, inserted, rolled_back, result = uuid.uuid4().hex, threading.Event(), threading.Event(), {}

    def a() -> None:
        conn = backend.connect()
        result["id_returned"] = keyed_insert(backend, conn, 1, key) is not None
        inserted.set()
        rolled_back.wait(20)
        try:
            conn.commit()
            result["commit"] = "ok"
        except Exception as exc:  # noqa: BLE001
            result["commit"] = type(exc).__name__

    def b() -> None:
        inserted.wait(20)
        conn = backend.connect()
        conn.execute("SELECT 1").fetchone()
        conn.rollback()
        rolled_back.set()

    threads = [threading.Thread(target=f) for f in (a, b)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    row = backend.fresh.execute(
        f"SELECT COUNT(*) FROM audit_logs WHERE write_id = {backend.mark}", (key,)
    ).fetchone()
    result["row_present"] = row[0] == 1
    return result


def raw_seed(backend: Any, rows: int, users: int = 200) -> None:
    conn, batch = backend.connect(), 100
    sql = insert_sql(backend, batch)
    for first in range(0, rows, batch):
        flat = [v for n in range(first, first + batch) for v in audit_values(n, user=f"user-{n % users}")]
        conn.execute(sql, tuple(flat))
        if first % 5000 == 0:
            conn.commit()
    conn.commit()
    m = backend.mark
    for n in range(users):
        conn.execute(
            f"INSERT INTO users (user_id, role, token_hash, created_at) VALUES ({m}, {m}, {m}, {m})",
            (f"user-{n}", "user", f"hash-{n}", "2026-12-01T00:00:00Z"),
        )
    conn.commit()
    if backend.name == "postgres":
        conn.execute("ANALYZE")  # autovacuum would within a minute; libSQL refuses the statement
        conn.commit()


def raw_reads(backend: Any) -> dict[str, Callable[[int], Any]]:
    conn, m = backend.connect(), backend.mark

    def run(sql: str, parameters: tuple = ()) -> Any:
        found = conn.execute(sql, parameters).fetchall()
        conn.commit()
        return found

    return {
        "user_by_token_hash": lambda n: run(
            f"SELECT * FROM users WHERE token_hash = {m} AND active = 1", (f"hash-{n % 200}",)),
        "duplicate_lookup": lambda n: run(
            f"SELECT timestamp FROM audit_logs WHERE user_id = {m} AND dedup_key = {m} AND timestamp >= {m} "
            f"AND {_PRIOR} ORDER BY timestamp ASC LIMIT 1", (f"user-{n % 200}", f"key-{n}", "2026-12-01T00:00:00Z")),
        "admin_summary": lambda n: run(backend.summary),
    }


def timed_reads(reads: dict[str, dict], counts: dict[str, int]) -> dict:
    """`reads[backend][name]`, interleaved in three rounds after five warm-up calls."""
    out: dict = {backend: {} for backend in reads}
    for name, count in counts.items():
        samples: dict = {backend: [] for backend in reads}
        for backend in reads:
            for n in range(5):
                reads[backend][name](n)
        for round_ in range(3):
            for backend in reads:
                for n in range(count // 3):
                    began = time.perf_counter()
                    reads[backend][name](round_ * count + n)
                    samples[backend].append(time.perf_counter() - began)
        for backend in reads:
            out[backend][name] = summarise(samples[backend])
    return out


def raw_timeouts() -> list[dict]:
    """Which setting gives control back while the server is paused (measure f)."""
    import libsql
    import psycopg

    class Deadline(psycopg.Connection):
        """Every wait on the socket bounded by the client's own clock."""

        def wait(self, gen: Any, *args: Any, **kwargs: Any) -> Any:
            return super().wait(gen, timeout=2.0)

    results = []

    def case(label: str, container: str, prepare: Callable[[], Callable[[], Any]]) -> None:
        call = prepare()
        results.append({"case": label, **under_pause(container, call)})
        print("  ", results[-1], flush=True)

    def pg(cls: Any = psycopg.Connection, **options: Any) -> Callable[[], Callable[[], Any]]:
        def prepare() -> Callable[[], Any]:
            conn = cls.connect(POSTGRES_URL, **options)
            conn.execute("SELECT 1").fetchone()
            return lambda: conn.execute("SELECT 1").fetchone()

        return prepare

    def pg_commit() -> Callable[[], Any]:
        conn = Deadline.connect(POSTGRES_URL)
        keyed_insert(Postgres, conn, 1)
        return conn.commit

    def libsql_execute() -> Callable[[], Any]:
        client = libsql.connect(LIBSQL_URL, timeout=1.0)
        client.execute("SELECT 1").fetchone()
        return lambda: client.execute("SELECT 1").fetchone()

    case("libsql: connect(timeout=1.0), execute", LIBSQL_CONTAINER, libsql_execute)
    case("postgres: no setting, execute", POSTGRES_CONTAINER, pg())
    case("postgres: statement_timeout=2s", POSTGRES_CONTAINER, pg(options="-c statement_timeout=2000"))
    case("postgres: tcp_user_timeout=2s + keepalives", POSTGRES_CONTAINER,
         pg(tcp_user_timeout=2000, keepalives_idle=1, keepalives_interval=1, keepalives_count=2))
    case("postgres: client deadline 2s, execute", POSTGRES_CONTAINER, pg(Deadline))
    case("postgres: client deadline 2s, commit", POSTGRES_CONTAINER, pg_commit)
    case("postgres: connect_timeout=2, new connection", POSTGRES_CONTAINER,
         lambda: lambda: psycopg.connect(POSTGRES_URL, connect_timeout=2))
    return results


def run_raw(seconds: float, rounds: int, rows: int, parts: set[str]) -> dict:
    backends = [Libsql(), Postgres()]
    report: dict = {}
    for backend in backends:
        setup(backend)

    if "writes" in parts:
        for threads in (1, 8, 32):
            blocks: dict = {b.name: [] for b in backends}
            for round_ in range(rounds + 1):
                for backend in backends:
                    def write(n: int, backend: Any = backend) -> None:
                        conn = backend.connect()
                        keyed_insert(backend, conn, n)
                        conn.commit()

                    block = write_block(write, threads, seconds if round_ else 3)
                    if round_:  # round 0 is the warm-up
                        blocks[backend.name].append(block)
            for name, done in blocks.items():
                report[f"writes_{threads}_threads:{name}"] = merge(done)
                print(threads, name, report[f"writes_{threads}_threads:{name}"], flush=True)

    if "pause" in parts:
        for backend in backends:
            def one(backend: Any = backend) -> None:
                conn = backend.connect()
                keyed_insert(backend, conn, 1)
                conn.commit()

            one()
            report[f"pause:{backend.name}"] = [under_pause(backend.container, one) for _ in range(3)]
            print("pause", backend.name, report[f"pause:{backend.name}"], flush=True)

    if "lost" in parts:
        for backend in backends:
            report[f"lost_row:{backend.name}"] = [raw_lost_row(backend) for _ in range(5)]
            print("lost", backend.name, report[f"lost_row:{backend.name}"], flush=True)

    if "timeouts" in parts:
        report["timeouts"] = raw_timeouts()

    if "reads" in parts:
        for backend in backends:
            setup(backend)
            raw_seed(backend, rows)
        found = timed_reads(
            {b.name: raw_reads(b) for b in backends},
            {"user_by_token_hash": 1500, "duplicate_lookup": 1500, "admin_summary": 60},
        )
        report["reads"] = found
        print("reads", json.dumps(found), flush=True)
    return report


# --- app mode: the same measures through the functions the application calls -------


APP_TABLES = ("audit_logs", "users", "chat_sessions", "chat_messages", "usage_daily",
              "action_decisions", "dedup_embeddings", "mcp_discovery")


def app_worker(part: str, container: str, seconds: float, rows: int) -> dict:
    """One part, in a process of its own that imports the tree in the working directory."""
    sys.path.insert(0, os.getcwd())
    from app.db import database
    from app.db.models import AuditLog

    def entry(n: int, user: str = "bench-user") -> Any:
        values = dict(zip((name for name, _ in AUDIT_COLUMNS), audit_values(n, user)))
        for name, kind in AUDIT_COLUMNS:
            if kind == FLAG:
                values[name] = bool(values[name])
        return AuditLog(**values)

    def reset() -> None:
        with database.get_connection() as conn:
            for table in APP_TABLES:
                conn.execute(f"DROP TABLE IF EXISTS {table}")
        database.init_db()

    unit, kinds = database._unit_of_work, database.StatementKind
    if part.startswith("writes"):
        write = lambda n: database.insert_audit_log(entry(n))  # noqa: E731
        reset()
        write_block(write, int(part[6:]), 2)  # warm-up
        return write_block(write, int(part[6:]), seconds)

    if part == "pause":
        reset()
        database.insert_audit_log(entry(0))
        return under_pause(container, lambda: database.insert_audit_log(entry(1)), seconds)

    if part == "lost":
        reset()
        inserted, rolled_back, result, row = threading.Event(), threading.Event(), {}, entry(1)

        def a() -> None:
            def op(conn: Any) -> int:
                audit_id = database._insert_audit_row(conn, row)
                inserted.set()
                rolled_back.wait(20)
                return audit_id

            result["reported_saved"] = unit("bench_a", kinds.IDEMPOTENT, op) > 0

        def b() -> None:
            def op(conn: Any) -> None:
                conn.execute("SELECT 1").fetchone()
                raise KeyError("a bug in some other request")

            inserted.wait(20)
            try:
                unit("bench_b", kinds.READ, op)
            except KeyError:
                rolled_back.set()

        threads = [threading.Thread(target=f) for f in (a, b)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        result["row_present"] = database.count_audit_logs() == 1
        return result

    if part == "seed":
        reset()
        # Seeding is not measured, so it goes through the raw driver.
        raw_seed(Postgres() if "postgresql" in os.environ["DATABASE_URL"] else Libsql(), rows)
        return {"rows": database.count_audit_logs()}

    reads = {
        "user_by_token_hash": (500, lambda n: database.find_user_by_token_hash(f"hash-{n % 200}")),
        "duplicate_lookup": (500, lambda n: database.find_duplicate_timestamp(
            f"user-{n % 200}", f"key-{n}", "2026-12-01T00:00:00Z")),
        "admin_summary": (20, lambda n: database.summary_snapshot(100, 5).rows),
    }
    found = {}
    for name, (count, read) in reads.items():
        for n in range(5):
            read(n)
        found[name] = []
        for n in range(count):
            began = time.perf_counter()
            read(n)
            found[name].append(time.perf_counter() - began)
    return found


E2E_CLIENTS = 16


class Served:
    """One tree's API as a process, its upstream the stub, and one user per client."""

    def __init__(self, tree: str, env: dict) -> None:
        self.dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        stub_port, port = _free_port(), _free_port()
        script = Path(__file__).resolve().parents[1] / "tests" / "e2e" / "scripts" / "example.json"
        env = {
            **env, "OPENROUTER_BASE_URL": f"http://127.0.0.1:{stub_port}/v1",
            "USAGE_REQUESTS_PER_MINUTE": "*=100000", "USAGE_DAILY_TOKEN_BUDGET": "*=1000000000",
            "AUDIT_BUFFER_DIR": self.dir.name + "/buffer",
            "LOG_LEVEL": "WARNING",
        }
        self.tokens = []
        for n in range(E2E_CLIENTS):
            made = subprocess.run(
                [sys.executable, "scripts/manage_users.py", "create-user", "--user-id",
                 f"e2e-{n}-{uuid.uuid4().hex[:8]}", "--role", "user"],
                cwd=tree, env=env, capture_output=True, text=True, check=True, encoding="utf-8",
            )
            self.tokens.append(re.search(r"Token \(save this now[^)]*\): (\S+)", made.stdout)[1])
        self.log = open(self.dir.name + "/server.log", "w", encoding="utf-8")
        self.processes = [
            subprocess.Popen(command, cwd=self.dir.name, env=env, stdout=self.log, stderr=self.log)
            for command in (
                [sys.executable, str(Path(tree) / "scripts" / "stub_openrouter.py"), "--port", str(stub_port),
                 "--script", str(script)],
                [sys.executable, "-m", "uvicorn", "app.main:app", "--app-dir", tree,
                 "--host", "127.0.0.1", "--port", str(port), "--no-access-log"],
            )
        ]
        self.base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 180  # the PII model loads at startup
        while True:
            try:
                if httpx.get(f"{self.base}/health", timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            if time.monotonic() > deadline or self.processes[1].poll() is not None:
                self.stop()
                raise SystemExit(f"{tree} did not start")
            time.sleep(0.5)

    def stop(self) -> None:
        for process in self.processes:
            process.terminate()
            process.wait(15)
        self.log.close()
        self.dir.cleanup()

    def block(self, clients: int, seconds: float) -> dict:
        """`clients` users posting `/query`, each one request after another.

        `freeze` is the slowest `/health` meanwhile. It reads no database, so whatever
        it waits for is the whole process standing still.
        """
        health: list[float] = []
        done = threading.Event()
        opened = [
            httpx.Client(base_url=self.base, timeout=120, headers={"Authorization": f"Bearer {token}"})
            for token in self.tokens[:clients]
        ]

        def probe() -> None:
            with httpx.Client(base_url=self.base, timeout=120) as client:
                while not done.wait(0.05):
                    began = time.perf_counter()
                    client.get("/health")
                    health.append(time.perf_counter() - began)

        def post(n: int) -> None:
            body = {"prompt": f"benchmark question {uuid.uuid4().hex}", "model": "openai/gpt-4o"}
            opened[n // 1_000_000].post("/query", json=body).raise_for_status()

        prober = threading.Thread(target=probe)
        prober.start()
        try:
            found = write_block(post, clients, seconds)
        finally:
            done.set()
            prober.join()
            for client in opened:
                client.close()
        return {**found, "freeze": max(health)}


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def run_app(before: str, after: str, seconds: float, rounds: int, rows: int, parts: set[str]) -> dict:
    """`before` on libSQL against `after` on PostgreSQL, alternating process by process."""
    sides = {
        "before": (before, LIBSQL_URL, LIBSQL_CONTAINER),
        "after": (after, POSTGRES_URL, POSTGRES_CONTAINER),
    }

    def environment(url: str) -> dict:
        return {**os.environ, "DATABASE_URL": url, "TURSO_AUTH_TOKEN": "", "OPENROUTER_API_KEY": "bench",
                "ADMIN_TOKEN": "bench", "PYTHONUTF8": "1", "PYTHONPATH": ""}

    def worker(side: str, part: str, length: float = seconds) -> dict:
        tree, url, container = sides[side]
        env = environment(url)
        done = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--app-part", part, "--app-container", container,
             "--seconds", str(length), "--rows", str(rows)],
            cwd=tree, env=env, capture_output=True, text=True, encoding="utf-8",
        )
        if done.returncode:
            raise SystemExit(f"{side} {part} failed:\n{done.stderr[-3000:]}")
        return json.loads(done.stdout.splitlines()[-1])

    report: dict = {}

    def keep(name: str, value: Any) -> None:
        report[name] = value
        print(name, json.dumps(value), flush=True)

    if "writes" in parts:
        for threads in (1, 8, 32):
            blocks: dict = {side: [] for side in sides}
            for _ in range(rounds):
                for side in sides:
                    blocks[side].append(worker(side, f"writes{threads}"))
            for side in sides:
                keep(f"writes_{threads}_threads:{side}", merge(blocks[side]))
    if "pause" in parts:
        for side in sides:
            keep(f"pause:{side}", [worker(side, "pause", 12) for _ in range(3)])
    if "lost" in parts:
        for side in sides:
            keep(f"lost_row:{side}", [worker(side, "lost") for _ in range(5)])
    if parts & {"reads", "e2e"}:
        for side in sides:
            keep(f"seeded:{side}", worker(side, "seed"))
    if "reads" in parts:
        samples: dict = {side: {} for side in sides}
        for _ in range(3):
            for side in sides:
                for name, found in worker(side, "reads").items():
                    samples[side].setdefault(name, []).extend(found)
        for side in sides:
            keep(f"reads:{side}", {name: summarise(found) for name, found in samples[side].items()})
    if "e2e" in parts:
        answers: dict = {(side, clients): [] for side in sides for clients in (1, E2E_CLIENTS)}
        for _ in range(rounds):
            for side, (tree, url, _container) in sides.items():
                served = Served(tree, environment(url))
                try:
                    served.block(E2E_CLIENTS, 3)  # warm-up
                    for clients in (1, E2E_CLIENTS):
                        answers[side, clients].append(served.block(clients, seconds))
                finally:
                    served.stop()
        for (side, clients), blocks in answers.items():
            keep(f"query_{clients}_clients:{side}", merge(blocks))
    return report


def guard_local(url: str) -> None:
    host = urlsplit(url).hostname
    if host not in _LOCAL_HOSTS:
        raise SystemExit(f"Refusing: this script drops tables and {host!r} is not this machine.")


def main() -> int:
    if sys.argv[1:2] == ["--pauser"]:
        pauser(sys.argv[2], float(sys.argv[3]), float(sys.argv[4]))
        return 0
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("raw", "app"), default="raw")
    parser.add_argument("--before", help="app mode: a checkout of the libSQL version")
    parser.add_argument("--after", default=str(Path(__file__).resolve().parents[1]))
    parser.add_argument("--parts", default="writes,pause,lost,timeouts,reads,e2e")
    parser.add_argument("--seconds", type=float, default=10.0, help="length of one block")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--rows", type=int, default=50_000)
    parser.add_argument("--out")
    parser.add_argument("--app-part", help=argparse.SUPPRESS)
    parser.add_argument("--app-container", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.app_part:
        guard_local(os.environ["DATABASE_URL"])
        print(json.dumps(app_worker(args.app_part, args.app_container, args.seconds, args.rows)))
        return 0
    for url in (LIBSQL_URL, POSTGRES_URL):
        guard_local(url)
    parts = set(args.parts.split(","))
    report = {"host": f"{platform.system()} {platform.release()}, Python {platform.python_version()}"}
    if args.mode == "raw":
        report.update(run_raw(args.seconds, args.rounds, args.rows, parts))
    elif args.before:
        report.update(run_app(args.before, args.after, args.seconds, args.rounds, args.rows, parts))
    else:
        parser.error("--mode app needs --before, a checkout of the libSQL version")
    if args.out:
        Path(args.out).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
