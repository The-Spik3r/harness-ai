"""One-time copy of every table from the old libSQL / Turso database into PostgreSQL.

    # The old database, as a libSQL endpoint. The token comes from TURSO_AUTH_TOKEN
    # (the environment or .env), never from the command line, where every user of the
    # machine could read it.
    python scripts/migrate_to_postgres.py --source libsql://<db>-<org>.turso.io --dry-run
    python scripts/migrate_to_postgres.py --source libsql://<db>-<org>.turso.io

    # Or as a file: a copy of the database, or the `data` file of a libSQL server's volume.
    python scripts/migrate_to_postgres.py --source harness.db

The destination is `DATABASE_URL`. **Stop the application first**: a row written to the
source after its table was copied is not in the copy. The verification re-reads the
source and would report it, but it cannot see a write that comes later still.

**The source is only read.** Every statement sent to it is a SELECT, and a file is
opened read-only. Keep it until the new deployment has proved itself: going back is
pointing the previous version of the application at it again (docs/deployment.md).

**All or nothing.** Copy, sequences and verification run in one PostgreSQL transaction.
Any failure, a mismatch included, rolls it back and the destination is as it was, so the
script can simply be run again. It refuses a destination with rows in any table instead
of merging into it: ids are preserved, and two histories would collide on them.

**What is verified**, before the commit: every row of every table, column by column,
against a second read of the source. A column the source does not have yet must hold
the destination's default.

**One value changes.** PostgreSQL text cannot hold a NUL character, so `\\0` becomes
U+FFFD, as the application itself does on every write (`app/db/database.py`). The
report counts how many values that touched.
"""

import argparse
import base64
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Iterator, Optional, Protocol, Sequence
from urllib.parse import urlsplit

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config import settings  # noqa: E402
from app.db.database import (  # noqa: E402
    _SCHEMA,
    _SCHEMA_TIMEOUT_SECONDS,
    _safe_endpoint,
    check_database_reachable,
    get_connection,
    init_db,
)
from app.db.errors import StorageError  # noqa: E402

#: Every table the application has, and the key each is read and compared by.
_KEYS = {
    "audit_logs": ("id",),
    "users": ("user_id",),
    "chat_sessions": ("session_id",),
    "chat_messages": ("id",),
    "usage_daily": ("user_id", "day"),
    "action_decisions": ("id",),
    "dedup_embeddings": ("audit_id",),
    "mcp_discovery": ("id",),
}
_TABLES = tuple(table for table, *_ in _SCHEMA)
assert set(_TABLES) == set(_KEYS), "a table was added without its migration key"

#: Tables whose `id` the database assigns: its sequence must continue after the copy.
_IDENTITY_TABLES = ("audit_logs", "chat_messages", "action_decisions", "mcp_discovery")

#: Tables of the source that are the engine's own, not data.
_ENGINE_TABLE_PREFIXES = ("sqlite_", "libsql_", "_litestream_")

_DEFAULT_BATCH_SIZE = 500
_MAX_PARAMETERS = 60_000  # the protocol's limit is 65535 per statement
_MAX_REPORTED_MISMATCHES = 20
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class MigrationError(Exception):
    """An operator-legible refusal: bad source, bad schema, populated destination.

    Distinct from `StorageError`, which means the destination failed. The message says
    why in a sentence the operator can act on, and never quotes a row's content.
    """


# --- the source, read only -------------------------------------------------------


class Source(Protocol):
    name: str

    def select(
        self, sql: str, parameters: Sequence[Any] = ()
    ) -> tuple[list[str], list[tuple]]: ...

    def close(self) -> None: ...


class FileSource:
    """A SQLite / libSQL database file, opened so that it cannot be written."""

    def __init__(self, path: Path) -> None:
        if not path.is_file():
            raise MigrationError(f"no such source database: {path}")
        # A journal left by a killed writer means the file alone is not the last
        # committed state, and recovering it is a write.
        journal = path.with_name(path.name + "-journal")
        if journal.exists() and journal.stat().st_size:
            raise MigrationError(
                f"{journal} exists: the source was not closed cleanly. Open it once with the "
                "application or tool that owns it, then run this again."
            )
        self.name = str(path)
        self._db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)

    def select(self, sql: str, parameters: Sequence[Any] = ()) -> tuple[list[str], list[tuple]]:
        try:
            cursor = self._db.execute(sql, tuple(parameters))
            return [column[0] for column in cursor.description], cursor.fetchall()
        except sqlite3.Error as exc:
            raise MigrationError(f"cannot read the source: {exc}") from None

    def close(self) -> None:
        self._db.close()


class HttpSource:
    """A libSQL server or Turso database, over its HTTP pipeline API.

    HTTP rather than the `libsql` driver, so the application does not go on depending on
    it. Each request is a stream of its own, closed with the request.
    """

    def __init__(self, url: str, token: str) -> None:
        parts = urlsplit(url)
        scheme = "https" if parts.scheme == "libsql" else parts.scheme
        if not parts.hostname:
            raise MigrationError("--source names no host")
        if scheme == "http" and token and parts.hostname not in _LOOPBACK:
            raise MigrationError(
                "refusing to send TURSO_AUTH_TOKEN over plain http:// to another host; use https://"
            )
        port = f":{parts.port}" if parts.port else ""
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        self.name = f"{scheme}://{host}{port}"
        self._http = httpx.Client(
            base_url=self.name,
            headers={"Authorization": f"Bearer {token}"} if token else {},
            timeout=60.0,
            transport=httpx.HTTPTransport(retries=3),  # of the connect only
        )

    def select(self, sql: str, parameters: Sequence[Any] = ()) -> tuple[list[str], list[tuple]]:
        statement = {"sql": sql, "args": [_to_hrana(value) for value in parameters]}
        body = {"requests": [{"type": "execute", "stmt": statement}, {"type": "close"}]}
        try:
            response = self._http.post("/v2/pipeline", json=body)
        except httpx.HTTPError as exc:
            raise MigrationError(f"cannot reach the source: {type(exc).__name__}") from None
        if response.status_code in (401, 403):
            raise MigrationError("the source refused the credential; set TURSO_AUTH_TOKEN")
        if response.status_code != 200:
            raise MigrationError(f"the source answered HTTP {response.status_code}")
        try:
            outcome = response.json()["results"][0]
            if outcome["type"] != "ok":
                raise MigrationError(f"cannot read the source: {outcome['error']['message']}")
            result = outcome["response"]["result"]
            return (
                [column["name"] for column in result["cols"]],
                [tuple(_from_hrana(value) for value in row) for row in result["rows"]],
            )
        except (KeyError, IndexError, TypeError, ValueError):
            raise MigrationError(
                "the source did not answer like a libSQL server (POST /v2/pipeline)"
            ) from None

    def close(self) -> None:
        self._http.close()


def _to_hrana(value: Any) -> dict:
    if isinstance(value, int):
        return {"type": "integer", "value": str(value)}
    return {"type": "text", "value": value}


def _from_hrana(value: dict) -> Any:
    kind = value["type"]
    if kind == "null":
        return None
    if kind == "integer":
        return int(value["value"])  # a string on the wire, so no precision is lost
    if kind == "blob":
        encoded = value["base64"]
        return base64.b64decode(encoded + "=" * (-len(encoded) % 4))
    return value["value"]


def _open_source(source: str) -> Source:
    if source.startswith(("libsql://", "https://", "http://")):
        return HttpSource(source, settings.TURSO_AUTH_TOKEN.strip())
    return FileSource(Path(source))


# --- what will be copied ----------------------------------------------------------


class _Plan:
    """One table: the columns both sides have, and the defaults of the others."""

    def __init__(self, table: str, columns: list[str], defaults: dict[str, Any], rows: int):
        self.table = table
        self.columns = columns
        self.defaults = defaults
        self.rows = rows
        self.replaced = 0


def _plans(source: Source, conn) -> tuple[list[_Plan], list[str]]:
    """How each table maps onto the destination, and the source tables nobody will copy.

    A source older than a table or a column is fine: that is zero rows, or the
    destination's default. A column the destination lacks is a refusal, never a silent
    drop.
    """
    _, found = source.select("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")
    present = {name for (name,) in found}
    if not present & set(_TABLES):
        raise MigrationError("the source has none of this application's tables")
    plans = []
    for table in _TABLES:
        if table not in present:
            plans.append(_Plan(table, [], {}, 0))
            continue
        columns, _ = source.select(f"SELECT * FROM {table} LIMIT 0")
        defaults = {
            row["column_name"]: row["column_default"]
            for row in conn.execute(
                "SELECT column_name, column_default FROM information_schema.columns"
                " WHERE table_schema = current_schema() AND table_name = %s",
                (table,),
            )
        }
        unknown = [name for name in columns if name not in defaults]
        if unknown:
            raise MigrationError(
                f"{table} has column(s) this version does not know: {', '.join(unknown)}. "
                "Copying would drop them."
            )
        missing = {}
        for name in defaults.keys() - set(columns):
            default = defaults[name]
            missing[name] = (
                None if default is None else conn.execute(f"SELECT {default}").fetchone()[0]
            )
        ((rows,),) = source.select(f"SELECT COUNT(*) FROM {table}")[1]
        plans.append(_Plan(table, columns, missing, rows))
    extra = [
        name
        for name in sorted(present - set(_TABLES))
        if not name.startswith(_ENGINE_TABLE_PREFIXES)
    ]
    return plans, extra


def _pages(source: Source, plan: _Plan, size: int) -> Iterator[list[tuple]]:
    """The table's rows in key order, `size` at a time.

    By key and not by OFFSET, which re-reads every earlier row for each page. Text keys
    order the same on both sides: SQLite's default collation and the destination's
    `COLLATE "C"` both compare bytes.
    """
    key = _KEYS[plan.table]
    columns = ", ".join(f'"{name}"' for name in plan.columns)
    order = ", ".join(key)
    positions = [plan.columns.index(name) for name in key]
    last: Optional[tuple] = None
    while True:
        where = "" if last is None else f" WHERE ({order}) > ({', '.join('?' * len(key))})"
        _, rows = source.select(
            f"SELECT {columns} FROM {plan.table}{where} ORDER BY {order} LIMIT {size}", last or ()
        )
        if rows:
            yield rows
        if len(rows) < size:
            return
        last = tuple(rows[-1][position] for position in positions)


# --- the copy ----------------------------------------------------------------------


def _refuse_a_populated_destination(conn) -> None:
    populated = [
        table
        for table in _TABLES
        if conn.execute(f"SELECT EXISTS (SELECT 1 FROM {table})").fetchone()[0]
    ]
    if populated:
        raise MigrationError(
            f"the destination already has rows in: {', '.join(populated)}. Nothing was "
            "written. Use an empty database, or drop these tables if they are not needed."
        )


def _copy_table(conn, source: Source, plan: _Plan, size: int) -> None:
    columns = ", ".join(f'"{name}"' for name in plan.columns)
    row = "(" + ", ".join(["%s"] * len(plan.columns)) + ")"
    copied = 0
    for rows in _pages(source, plan, size):
        plan.replaced += sum(
            1 for values in rows for value in values if isinstance(value, str) and "\0" in value
        )
        try:
            conn.execute(
                f"INSERT INTO {plan.table} ({columns}) VALUES " + ", ".join([row] * len(rows)),
                [value for values in rows for value in values],
            )
        except StorageError as exc:
            raise MigrationError(f"{plan.table}: row(s) after the first {copied}: {exc}") from exc
        copied += len(rows)
    if copied != plan.rows:
        raise MigrationError(
            f"{plan.table}: the source had {plan.rows} rows and then gave {copied}; it is being "
            "written to. Stop the application and run this again."
        )


def _restore_sequences(conn, source: Source) -> dict[str, int]:
    """Continue each `id` where the source stood, so no id is ever given twice.

    From the source's own counter, which is higher than the highest id when the newest
    rows were deleted: an id that once named a row must not name another.
    """
    counters: dict[str, int] = {}
    _, found = source.select("SELECT name FROM sqlite_master WHERE name = 'sqlite_sequence'")
    if found:
        counters = dict(source.select("SELECT name, seq FROM sqlite_sequence")[1])
    restored = {}
    for table in _IDENTITY_TABLES:
        highest = conn.execute(f"SELECT COALESCE(max(id), 0) FROM {table}").fetchone()[0]
        last = max(highest, counters.get(table) or 0)
        if last:
            conn.execute("SELECT setval(pg_get_serial_sequence(%s, 'id'), %s)", (table, last))
        restored[table] = last
    return restored


# --- verification --------------------------------------------------------------------


def _expected(value: Any) -> Any:
    return value.replace("\0", "\ufffd") if isinstance(value, str) else value


def _verify_table(conn, source: Source, plan: _Plan, size: int) -> list[str]:
    """Every cell of every row against a second read of the source.

    Messages name the row and the column, never the values: they are prompts, hashes
    and tokens.
    """
    actual = conn.execute(f"SELECT COUNT(*) FROM {plan.table}").fetchone()[0]
    if actual != plan.rows:
        return [f"{plan.table}: {plan.rows} source rows, {actual} destination rows"]
    if not plan.rows:
        return []
    key = _KEYS[plan.table]
    names = [*plan.columns, *plan.defaults]
    columns = ", ".join(f'"{name}"' for name in names)
    order = ", ".join(key)
    failures: list[str] = []
    last: tuple = ()
    for rows in _pages(source, plan, size):
        where = f" WHERE ({order}) > ({', '.join(['%s'] * len(key))})" if last else ""
        copied = conn.execute(
            f"SELECT {columns} FROM {plan.table}{where} ORDER BY {order} LIMIT %s",
            (*last, len(rows)),
        ).fetchall()
        for original, copy in zip(rows, copied, strict=True):
            wanted = [*map(_expected, original), *plan.defaults.values()]
            for name, want, have in zip(names, wanted, copy, strict=True):
                if want != have:
                    failures.append(
                        f"{plan.table}: {'/'.join(key)}={'/'.join(str(copy[k]) for k in key)} "
                        f"differs in {name}"
                    )
        last = tuple(copied[-1][k] for k in key)
    return failures


# --- the run ----------------------------------------------------------------------------


def _dry_run(source: Source) -> int:
    """Reads both sides, writes to neither: the destination's schema is not created."""
    check_database_reachable()
    with get_connection() as conn:
        existing = {
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = current_schema()"
            )
        }
        populated = [
            table
            for table in _TABLES
            if table in existing
            and conn.execute(f"SELECT EXISTS (SELECT 1 FROM {table})").fetchone()[0]
        ]
    _, found = source.select("SELECT name FROM sqlite_master WHERE type = 'table'")
    present = {name for (name,) in found}
    for table in _TABLES:
        rows = source.select(f"SELECT COUNT(*) FROM {table}")[1][0][0] if table in present else 0
        print(f"  {table}: {rows} row(s)")
    print("Dry run -- nothing was written.")
    if populated:
        print(f"The copy would be refused: rows already in {', '.join(populated)}.", file=sys.stderr)
        return 1
    return 0


def _migrate(source: Source, batch_size: int) -> int:
    init_db()
    started = time.monotonic()
    with get_connection() as conn:
        conn.allow(_SCHEMA_TIMEOUT_SECONDS)
        # Nobody else writes these tables until the commit. Readers are not blocked.
        conn.execute(f"LOCK TABLE {', '.join(_TABLES)} IN EXCLUSIVE MODE")
        _refuse_a_populated_destination(conn)
        plans, extra = _plans(source, conn)
        for name in extra:
            print(f"  not copied: table {name} is not this application's", file=sys.stderr)
        sizes = {
            plan.table: min(batch_size, _MAX_PARAMETERS // max(1, len(plan.columns)))
            for plan in plans
        }
        for plan in plans:
            if plan.rows:
                _copy_table(conn, source, plan, sizes[plan.table])
        sequences = _restore_sequences(conn, source)
        failures = [
            failure
            for plan in plans
            for failure in _verify_table(conn, source, plan, sizes[plan.table])
        ]
        if failures:
            for line in failures[:_MAX_REPORTED_MISMATCHES]:
                print(f"  {line}", file=sys.stderr)
            if len(failures) > _MAX_REPORTED_MISMATCHES:
                print(f"  ... and {len(failures) - _MAX_REPORTED_MISMATCHES} more", file=sys.stderr)
            raise MigrationError("verification failed; everything was rolled back")

    for plan in plans:
        next_id = f", next id {sequences[plan.table] + 1}" if plan.table in sequences else ""
        print(f"  {plan.table}: {plan.rows} row(s) copied and verified{next_id}")
    replaced = sum(plan.replaced for plan in plans)
    if replaced:
        print(f"  {replaced} value(s) held a NUL character, stored as U+FFFD")
    print(f"Done in {time.monotonic() - started:.1f} s. The source was not changed; keep it.")
    return 0


def _batch_size(value: str) -> int:
    size = int(value)
    if not 1 <= size <= 5000:
        raise argparse.ArgumentTypeError("must be between 1 and 5000")
    return size


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="migrate_to_postgres.py",
        description="Copy every table from a libSQL / Turso database, or a file of one, "
        "into the PostgreSQL that DATABASE_URL names. Reads the source, never writes it.",
    )
    parser.add_argument(
        "--source", required=True, metavar="URL|FILE",
        help="libsql://, https:// or http:// endpoint (token from TURSO_AUTH_TOKEN), or a "
        "database file",
    )
    parser.add_argument("--dry-run", action="store_true", help="count the rows, write nothing")
    parser.add_argument(
        "--batch-size", type=_batch_size, default=_DEFAULT_BATCH_SIZE, metavar="N",
        help=f"rows per request and per INSERT (default {_DEFAULT_BATCH_SIZE})",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    source: Optional[Source] = None
    try:
        source = _open_source(args.source)
        print(f"{source.name} -> {_safe_endpoint(settings.DATABASE_URL)}")
        return _dry_run(source) if args.dry_run else _migrate(source, args.batch_size)
    except (MigrationError, StorageError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        if source is not None:
            source.close()


if __name__ == "__main__":
    sys.exit(main())
