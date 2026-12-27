"""The one place a test database is provisioned, and the one place a URL is spelled.

**This file is the seam.** PRD-007 replaced the local SQLite file with a remote
endpoint and PostgreSQL replaced that; both times this file's private helpers changed
and its consumers did not. Before it existed the idiom
`monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path}/test.db")`
was copy-pasted across 29 sites in 19 files.

**Why every fixture returns a `str` URL and never a `Path`.** A `Path` return
would have baked "the database is a file" into every consumer. The two tests that
genuinely need a connection rather than a URL (the pre-migration schema builders in
`test_db.py`) get one from `db_connect`, so the URL-to-connection translation
also stays here rather than spreading.

**Where isolation comes from.** One database per pytest process, and a **reset**
before each test that needs storage (PRD-014):

- **The `db` marker.** `pytest_collection_modifyitems` marks a test `db` when its
  fixture closure meets `_STORAGE_FIXTURES` or its nodeid is in `_DB_NODEIDS`,
  so no test file has to declare it (`@pytest.mark.db` also works).
- **The reset.** The autouse `_storage_policy` runs `_reset_database()`, which
  drops every table, before each `db` test, so each one starts empty.
- **The guard.** Every other test has `database._shared_pool` and psycopg's
  `connect` replaced by `_refuse()`. Reaching storage fails the test with
  a message that names the fix, and an access something swallowed fails it at
  teardown. A test that cannot reach storage can neither see rows nor leave
  them.
- **The lazy endpoint.** `_database_endpoint` is probed only when a `db` test or a
  storage fixture asks for it, so `pytest -m "not db"` runs without the server.
- **The faulty driver.** `faulty_db` (PRD-018 STORY-003) is `temp_db` with its
  connections wrapped by a `tests/db_faults.py` `FaultScript`, for tests that need a
  storage call to fail on cue. It is a `db` test by fixture closure.

- **The breaker.** The autouse `_fresh_storage_breaker` gives every test, `db` or
  not, a closed storage circuit breaker of its own (PRD-018 STORY-005), so a test
  that exhausts a retry budget can never open it for the next one. The autouse
  `_fresh_storage_counters` zeroes the storage counters the same way (STORY-012).

- **The audit journal.** The autouse `_isolated_audit_buffer` (PRD-018 STORY-009)
  points `AUDIT_BUFFER_DIR` at a per-test path under pytest's base temp (created
  only when a journal opens) and fails any test that leaves a journal open or the
  drainer thread running, or a non-`db` test that meets that thread.

A failing `db` test also gets a `storage diagnostics` section ending in
`storage verdict: ...` (see `pytest_runtest_makereport`).

Running the `db` tests needs a throwaway PostgreSQL (`-m "not db"` needs nothing). It
is offline and cannot reach production; `fsync=off` because losing this data in a power
cut costs nothing, and it halves the time of the `db` tests:

    docker run -d --name harness-pg-test -p 5433:5432 -e POSTGRES_PASSWORD=harness \\
      -e POSTGRES_DB=harness_test \\
      postgres:17.11@sha256:ff87138949ad9a46f32ff23bd6852b52ce024a13dffe9b4087be98292cdd3b4f \\
      -c fsync=off

Point the suite somewhere else with `HARNESS_TEST_DATABASE_URL`. **Every table in that
database is dropped**, so the suite refuses one whose name does not contain `test`. Two
pytest processes need two databases.
"""

import itertools
import os
import threading
import time
import traceback
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, NoReturn, Optional
from urllib.parse import urlsplit

import pytest

#: The database every test runs against.
_ENDPOINT = os.environ.get(
    "HARNESS_TEST_DATABASE_URL", "postgresql://postgres:harness@127.0.0.1:5433/harness_test"
)

# STORY-005 removed DATABASE_URL's default, and `app/config.py` constructs
# Settings() at import -- so a value has to exist before the `from app.config`
# line below, or collection fails for every test module. CI supplies no `.env`;
# these three `setdefault`s are the only reason the suite has an environment at
# all. (The two secrets were copy-pasted into 21 test-module prologues for the
# same reason; those still work, and this makes the requirement legible in one
# place.)
#
# Unlike the placeholder this used to be, the value is now the endpoint the
# tests genuinely use -- which is what let STORY-006 delete the second
# environment variable the subprocess probes needed to carry the real URL in.
os.environ.setdefault("DATABASE_URL", _ENDPOINT)
os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import psycopg  # noqa: E402  -- after the bootstrap, for symmetry with the rest

from app.config import settings  # noqa: E402  -- must follow the bootstrap above
from app.db import audit_journal, database, journal_drainer  # noqa: E402
from app.db.database import get_connection, init_db  # noqa: E402
from app.db.errors import StorageError  # noqa: E402
from app.services import action_config  # noqa: E402
from app.db import storage_counters  # noqa: E402
from app.services.circuit_breaker import CircuitBreaker  # noqa: E402
from app.services import pattern_config  # noqa: E402
from app.services import pii_policy  # noqa: E402
from app.services.upstream import health as provider_health  # noqa: E402
from tests.mcp_stub import mcp_stub, mcp_stub_factory  # noqa: E402, F401  -- PRD-023 STORY-009: fixtures for every later MCP story


#: The marker on latency-budget assertions (PRD-012 STORY-013).
_BENCHMARK_MARKER = "benchmark"

#: The marker on live-client E2E tests (PRD-015 STORY-015).
_E2E_MARKER = "e2e"

#: The marker on real-fault tests that restart the test PostgreSQL server (PRD-018 STORY-013).
_CHAOS_MARKER = "chaos"

#: The marker on the real-model precision eval (PRD-024 STORY-012); opt-in by `-m semantic_eval` or the flag.
_SEMANTIC_EVAL_MARKER = "semantic_eval"

#: The marker on tests that reach storage (PRD-014 STORY-002), applied at collection.
_DB_MARKER = "db"

#: Requesting any of these, directly or through another fixture, makes a test a `db` test.
#: `item.fixturenames` is the transitive closure, so a module-local fixture built on
#: `temp_db` marks its tests too. `db_connect` opens a raw connection, so it counts.
_STORAGE_FIXTURES = frozenset(
    {"temp_db", "database_url", "uninitialized_db", "database_url_factory", "db_connect"}
)

#: Tests that reach storage without one of the fixtures above, and whose files must not be
#: edited (PRD-006's six suites) or reach it through a path no fixture names (app lifespan,
#: an in-process script, `request.getfixturevalue`). Seeded from STORY-001's measured list
#: of tests with driver calls and no storage fixture.
#:
#: An entry without `::` is a module path and matches every test in that module. Any
#: other entry is a nodeid and matches itself, its parametrized ids (`entry[...]`) and,
#: for a class, its methods (`entry::...`) -- never a longer name it merely prefixes.
_DB_NODEIDS: tuple[str, ...] = (
    # PRD-006: `require_admin_token` -> `identity.resolve()` -> `find_user_by_token_hash()`.
    "tests/test_admin_auth.py::test_incorrect_bearer_token_rejected",
    # PRD-006: `init_db()` against a dead port; the driver call is the test's subject.
    "tests/test_db.py::test_init_db_fails_fast_against_an_unreachable_endpoint",
    # The same, through `TestClient(app)`'s lifespan.
    "tests/test_main.py::test_lifespan_fails_when_the_database_is_unreachable",
    # In-process `bench.main()`: `init_db()`, `admit`/`charge` and a cleanup.
    "tests/test_measure_usage_latency.py::test_a_short_run_reports_both_calls_and_cleans_up",
    "tests/test_measure_usage_latency.py::test_a_refused_admit_ends_the_run_without_a_report",
    "tests/test_measure_usage_latency.py::test_a_changed_statement_count_ends_the_run_without_a_report",
    # In-process `bench.main()` for the semantic step: `init_db()`, audit rows and
    # embeddings through the pipeline's insert path, and a cleanup (PRD-024 STORY-014).
    "tests/test_measure_semantic_latency.py::test_a_short_run_reports_every_arm_and_cleans_up",
    "tests/test_measure_semantic_latency.py::test_a_run_that_fails_midway_still_cleans_up",
    # In-process `bench.main()` for /v1 latency: `init_db()`, a bench user, the
    # app's lifespan and audit rows through both ingresses.
    "tests/test_measure_v1_latency.py::test_a_short_run_reports_every_arm_and_deactivates_the_bench_user",
    "tests/test_measure_v1_latency.py::test_a_blocked_request_ends_the_run_without_a_report",
    # A child process that creates, uses and drops a database of its own on the server.
    "tests/test_measure_mcp_latency.py::test_a_short_run_reports_both_arms_and_at_most_three_units",
    # The same, for the write-ahead measurement (PRD-025 STORY-014).
    "tests/test_measure_write_ahead_latency.py::test_a_short_run_reports_the_three_arms_and_drops_its_database",
)


def _in_db_nodeids(nodeid: str, entries: tuple[str, ...] = _DB_NODEIDS) -> bool:
    """Whether `nodeid` is declared by `entries`, under the rule `_DB_NODEIDS` states."""
    for entry in entries:
        if "::" not in entry:
            if nodeid.split("::", 1)[0] == entry:
                return True
        elif nodeid == entry or nodeid.startswith((entry + "[", entry + "::")):
            return True
    return False


def pytest_addoption(parser) -> None:
    parser.addoption(
        "--run-benchmark",
        action="store_true",
        default=False,
        help="run @pytest.mark.benchmark latency assertions (PRD-012 STORY-013)",
    )
    parser.addoption(
        "--run-e2e",
        action="store_true",
        default=False,
        help="run @pytest.mark.e2e live-client tests; needs HARNESS_E2E_DATABASE_URL (PRD-015 STORY-015)",
    )
    parser.addoption(
        "--run-chaos",
        action="store_true",
        default=False,
        help="run @pytest.mark.chaos real-fault tests; they restart the test PostgreSQL server (PRD-018 STORY-013)",
    )
    parser.addoption(
        "--run-semantic-eval",
        action="store_true",
        default=False,
        help="run @pytest.mark.semantic_eval, the real-model precision eval (PRD-024 STORY-012); `-m semantic_eval` also selects it",
    )


def pytest_configure(config) -> None:
    config.addinivalue_line("markers", f"{_BENCHMARK_MARKER}: latency-budget assertion; skipped unless --run-benchmark")
    config.addinivalue_line("markers", f"{_E2E_MARKER}: live client E2E against a subprocess harness and stub; skipped unless --run-e2e")
    config.addinivalue_line("markers", f"{_CHAOS_MARKER}: real-fault test that restarts or pauses the test PostgreSQL server; skipped unless --run-chaos")
    config.addinivalue_line("markers", f"{_SEMANTIC_EVAL_MARKER}: real-model precision eval of the semantic duplicate tier; skipped unless -m semantic_eval or --run-semantic-eval")
    config.addinivalue_line("markers", f"{_DB_MARKER}: reaches storage (a storage fixture, or listed in _DB_NODEIDS); applied at collection")


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(config, items) -> None:
    """Mark `db` tests, then skip `benchmark` and `e2e` tests unless `--run-benchmark` / `--run-e2e` is given.

    A test is `db` when its fixture closure meets `_STORAGE_FIXTURES` or its
    nodeid is in `_DB_NODEIDS` (PRD-014 STORY-002), so `-m db` / `-m "not db"`
    select by what a test reaches rather than by what its file says. No test
    file names the marker, though `@pytest.mark.db` written in one works too.
    Marking comes before the benchmark check so `--run-benchmark` cannot change
    which tests are `db`, and `tryfirst` because `-m` is applied by pytest's own
    `pytest_collection_modifyitems`: this one has to have marked before that one
    deselects. Without it the order rests on plugin registration alone.

    A marker alone skips nothing, and `-m` only narrows a run someone already
    chose to make. STORY-013's note is that the budget assertion must not run
    by default, "so the everyday run stays fast": it times twenty 200,000-
    character conversations. STORY-013 and STORY-014 run it explicitly:

        pytest tests/test_pii_code_corpus.py -m benchmark --run-benchmark -s

    `@pytest.mark.e2e` (PRD-015 STORY-015) is skipped the same way unless
    `--run-e2e` is given, and each option un-skips only its own marker. The E2E
    tests start the harness and the stub as subprocesses against their own
    database (see `tests/e2e/test_openai_sdk.py`):

        HARNESS_E2E_DATABASE_URL=postgresql://postgres:harness@127.0.0.1:5433/harness_e2e_test pytest tests/e2e -m e2e --run-e2e -v

    `@pytest.mark.chaos` (PRD-018 STORY-013) is skipped unless `--run-chaos` is given.
    Those tests restart the `harness-pg-test` container, so they never run
    by default or in CI, and must not run beside another pytest process:

        pytest tests/test_db_resilience_chaos.py -m chaos --run-chaos -v -s

    `@pytest.mark.semantic_eval` (PRD-024 STORY-012) needs the real ONNX model and prints
    a distribution report. It is skipped unless the `-m` expression selects it or
    `--run-semantic-eval` is given, so the default suite and CI never run it:

        pytest tests/test_semantic_eval.py -m semantic_eval -s
    """
    db = getattr(pytest.mark, _DB_MARKER)
    for item in items:
        if _STORAGE_FIXTURES.intersection(getattr(item, "fixturenames", ())) or _in_db_nodeids(item.nodeid):
            item.add_marker(db)
    for marker, option in ((_BENCHMARK_MARKER, "--run-benchmark"), (_E2E_MARKER, "--run-e2e"), (_CHAOS_MARKER, "--run-chaos"), (_SEMANTIC_EVAL_MARKER, "--run-semantic-eval")):
        if config.getoption(option):
            continue
        # PRD-024 STORY-012: `-m semantic_eval` is the opt-in the AC names; a `not semantic_eval` is not.
        if marker == _SEMANTIC_EVAL_MARKER and _SEMANTIC_EVAL_MARKER in (config.option.markexpr or "") and f"not {_SEMANTIC_EVAL_MARKER}" not in config.option.markexpr:
            continue
        skip = pytest.mark.skip(reason=f"{marker}: pass {option}")
        for item in items:
            if marker in item.keywords:
                item.add_marker(skip)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    """Notes guard failures, and adds `storage diagnostics` to failing `db` tests.

    `_storage_policy` fails a test at teardown when its guard recorded an
    access, which catches an access something swallowed. When nothing did, the
    raised exception has already failed the test, and a second report from
    teardown would turn one undeclared test into "1 failed, 1 error".

    **The diagnostics section (PRD-014 STORY-005).** A `db` test whose setup,
    call or teardown failed gets a `storage diagnostics` section built from the
    driver calls recorded so far. It ends in a line starting `storage verdict: `,
    so `grep "storage verdict"` over a run's output classifies every failure. A
    passing test gets no section. The section **may be partial**:
    `monkeypatch.undo()` (seven sites in `tests/test_db.py`) removes the wrapper
    for the rest of that test, and a connection opened while it is gone is never
    recorded. The session probe in `_database_endpoint` runs before the wrapper
    exists, and its failure exits the run with its own message.
    """
    report = yield
    if (
        report.when in ("setup", "call")
        and report.failed
        and call.excinfo is not None
        and call.excinfo.errisinstance(pytest.fail.Exception)
        and str(call.excinfo.value).startswith(f"{item.nodeid} reached storage")
    ):
        item.stash[_REFUSED] = True
    if report.failed and item.get_closest_marker(_DB_MARKER) is not None:
        report.sections.append(("storage diagnostics", _diagnostics(item.stash.get(_RECORDS, []))))
    return report


def child_db_env(url: str) -> dict:
    """The `DATABASE_URL` entry a probe subprocess needs.

    A plain function rather than a fixture: the three call sites are a mix of
    function- and module-scoped fixtures, and a helper sidesteps the
    `ScopeMismatch` that `database_url_factory` below already exists to dodge.

    A child constructs its own `Settings()`, where `monkeypatch` cannot reach, so the
    URL travels in its environment.
    """
    return {"DATABASE_URL": url}


def _reset_database() -> None:
    """Drops every table (and with it its indexes), leaving an empty database.

    Through `app.db.database`'s own pool, so a connection the previous test left with a
    transaction open shows up here as a lock timeout instead of as a mystery later.

    **One retry on a lost connection, and only on that.** A test may restart the server,
    or end a connection the pool still holds. Every statement here is safe to repeat.
    """
    try:
        _drop_every_table()
    except StorageError as exc:
        if database._failure_of(exc) is not database.FailureClass.DEAD_STREAM:
            raise
        _drop_every_table()


def _drop_every_table() -> None:
    with get_connection() as conn:
        names = [
            f'"{row["tablename"]}"'
            for row in conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        ]
        if names:
            conn.execute(f"DROP TABLE {', '.join(names)} CASCADE")


# --- The driver recorder (PRD-014 STORY-005, Section 6.6) ---------------------

#: A call this slow is a stall whether or not it raised: no healthy statement of this
#: application comes near it, and the default statement timeout is not far above.
_STALL_SECONDS = 4.0

@dataclass(frozen=True)
class _Call:
    """One driver call: `connect`, or a method on a recorded connection."""

    op: str
    seconds: float
    client: Optional[int]  # the connection's number; None for a `connect` that failed
    idle: Optional[float]  # seconds the connection sat unused before it; None for `connect`
    error: Optional[str]  # the `_infra_error()` label, if the call raised one


#: What the driver did during one test, across setup, call and teardown.
_RECORDS = pytest.StashKey[list[_Call]]()

#: The test that calls record into. Not the test that opened the connection:
#: the pool keeps them across tests.
_current: Optional[pytest.Item] = None

_client_numbers = itertools.count(1)


def _begin(item) -> None:
    global _current
    _current = item


def _end(item) -> None:
    global _current
    if _current is item:
        _current = None


def _record(call: _Call) -> None:
    """Into the running test. Outside any `db` test there is nowhere to put it."""
    if _current is not None:
        _current.stash.setdefault(_RECORDS, []).append(call)


def _infra_error(exc: Exception, op: str) -> Optional[str]:
    """What to call `exc` if the infrastructure failed, or None if the statement did.

    The exception's type and SQLSTATE only: a driver message can quote SQL and values,
    and PRD Section 9.2 allows neither, nor a credential, in the section.
    """
    if not isinstance(exc, psycopg.Error):
        return None
    phase = op if op in ("connect", "commit") else "execute"
    if database._classify(exc, phase) is database.FailureClass.STATEMENT:
        return None
    name = type(exc).__name__.lstrip("_")
    return f"{name} {exc.sqlstate}" if exc.sqlstate else name


class _RecordedConnection:
    """Forwards every attribute to the real connection, timing each method call.

    **The original exception, re-raised.** `_storage_error()` classifies driver errors
    by type and SQLSTATE, so a wrapped or replaced exception would change what the
    application does (PRD R4).

    Records go to whichever test is running (`_current`), so a connection opened by
    one test and lent to the next by the pool reports in the second. Assignments are
    forwarded too: the pool sets `deadline` and `generation` on what it lends.
    """

    _OWN = ("_real", "_number", "_last_used")

    def __init__(self, real) -> None:
        self._real = real
        self._number = next(_client_numbers)
        self._last_used = time.monotonic()

    def __setattr__(self, name, value) -> None:
        if name in self._OWN:
            object.__setattr__(self, name, value)
        else:
            setattr(self._real, name, value)

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if not callable(attr):
            return attr

        def timed(*args, **kwargs):
            started = time.monotonic()
            idle = started - self._last_used
            error = None
            try:
                return attr(*args, **kwargs)
            except Exception as exc:
                error = _infra_error(exc, name)
                raise
            finally:
                self._last_used = time.monotonic()
                _record(_Call(name, self._last_used - started, self._number, idle, error))

        return timed


def _recorded_connect(real) -> Callable[..., _RecordedConnection]:
    """`database._open_connection`, timed, handing back a `_RecordedConnection`."""

    def connect(*args, **kwargs) -> _RecordedConnection:
        started = time.monotonic()
        try:
            connection = _RecordedConnection(real(*args, **kwargs))
        except Exception as exc:
            _record(_Call("connect", time.monotonic() - started, None, None, _infra_error(exc, "connect")))
            raise
        _record(_Call("connect", time.monotonic() - started, connection._number, None, None))
        return connection

    return connect


def _verdict(records: list[_Call]) -> str:
    """One line that says whether the infrastructure was involved (PRD Section 6.6)."""
    if not records:
        return "no driver calls recorded"
    failed = [call for call in records if call.error is not None]
    if failed:
        call = max(failed, key=lambda call: call.seconds)
        return f"likely infrastructure -- {call.op} took {call.seconds:.2f} s and ended in {call.error}"
    slowest = max(records, key=lambda call: call.seconds)
    if slowest.seconds >= _STALL_SECONDS:
        return f"likely infrastructure -- {slowest.op} took {slowest.seconds:.2f} s (no driver error)"
    return f"no infrastructure signal ({len(records)} calls, slowest {slowest.seconds:.2f} s)"


def _diagnostics(records: list[_Call]) -> str:
    """The `storage diagnostics` section's text. Its last line starts `storage verdict: `.

    Method names, durations, idle times and error labels only, never SQL text,
    parameters or whole driver messages (PRD Section 9.2). **ASCII only**, as
    `_UNDECLARED` is: piped or `tee`d output on Windows is cp1252, and a reader
    decoding it as UTF-8 (pytester, a log parser) fails on `—`, `×` or `→`.
    """
    verdict = f"storage verdict: {_verdict(records)}"
    if not records:
        return f"calls: 0\n{verdict}"
    clients = len({call.client for call in records if call.client is not None})
    connects = sum(call.op == "connect" for call in records)
    slowest = max(records, key=lambda call: call.seconds)
    idle = f" (connection idle {slowest.idle:.2f} s before)" if slowest.idle is not None else ""
    ended = f" -> {slowest.error}" if slowest.error is not None else ""
    stalls = ", ".join(f"{call.op} {call.seconds:.3f} s" for call in records if call.seconds >= _STALL_SECONDS)
    errors: dict[str, int] = {}
    for call in records:
        if call.error is not None:
            errors[call.error] = errors.get(call.error, 0) + 1
    return "\n".join(
        (
            f"calls: {len(records)} on {clients} connection{'s' if clients != 1 else ''}, "
            f"{connects} connect{'s' if connects != 1 else ''}",
            f"slowest: {slowest.op} {slowest.seconds:.3f} s{idle}{ended}",
            f"over {_STALL_SECONDS:g} s: {stalls or 'none'}",
            "driver errors: " + (", ".join(f"{n} x {label}" for label, n in errors.items()) or "none"),
            verdict,
        )
    )


#: What a test that is not `db` is told when it reaches storage (PRD-014 Section 10).
#: The teardown check and `pytest_runtest_makereport` recognise it by its first words.
_UNDECLARED = (
    "{nodeid} reached storage ({where}) without declaring it.\n"
    "Request temp_db (or database_url / uninitialized_db / database_url_factory / db_connect),\n"
    "add @pytest.mark.db, or -- for a suite that must not be edited -- add its nodeid to\n"
    "_DB_NODEIDS in tests/conftest.py."
)

#: The repository root, from the application package rather than pytest's rootdir, so
#: frames resolve the same in a `pytester` child whose rootdir is a temp directory.
_REPO = Path(database.__file__).resolve().parents[2]

#: Where "the first app frame" may live.
_APP_ROOTS = (_REPO / "app", _REPO / "chat_ui")

_HERE = Path(__file__).resolve()


def _where(path: Path, name: str) -> str:
    try:
        shown = path.relative_to(_REPO).as_posix()
    except ValueError:
        shown = path.as_posix()
    return f"{shown}:{name}"


def _first_app_frame(test_path: Optional[Path] = None) -> str:
    """The innermost frame of application code on the current stack, e.g.
    `app/db/database.py:get_connection`.

    Failing that -- a test that calls `psycopg.connect` itself -- the innermost
    frame in the test's own file, and failing that the innermost frame outside
    this one, so the message always names somewhere to look.
    """
    frames = [(Path(frame.filename).resolve(), frame.name) for frame in reversed(traceback.extract_stack())]
    for path, name in frames:
        if any(path.is_relative_to(root) for root in _APP_ROOTS):
            return _where(path, name)
    if test_path is not None:
        target = Path(test_path).resolve()
        for path, name in frames:
            if path == target:
                return _where(path, name)
    for path, name in frames:
        if path != _HERE:
            return _where(path, name)
    return "unknown"


def _refuse(item, sink: list[str]) -> Callable[..., NoReturn]:
    """What `database._shared_pool` and `psycopg.connect` become in a test that is not `db`.

    **`pytest.fail`, which raises a `BaseException`.** Routers and services turn
    `Exception` into status codes (`StorageError` into a `503`, for one), so an
    `Exception` would be swallowed and the test could pass on the error page.
    `pytest.fail.Exception` gets past every `except Exception`.

    **The sink is the backstop for what does catch it** -- an `except
    BaseException`, a worker thread from `asyncio.to_thread`, a background task:
    `_storage_policy` fails the test at teardown when anything was recorded.

    **Not "point the test at an unreachable URL".** On Windows a refused localhost
    connect costs about two seconds of SYN retries per test, and it reads as a
    network error -- the very ambiguity PRD-014 exists to remove. This refuses
    before any socket is opened.
    """

    def refused(*args, **kwargs) -> NoReturn:
        where = _first_app_frame(getattr(item, "path", None))
        sink.append(where)
        pytest.fail(_UNDECLARED.format(nodeid=item.nodeid, where=where), pytrace=False)

    return refused


@pytest.fixture(scope="session")
def _database_endpoint() -> str:
    """Proves the database is reachable once, and says how to start it if not.

    A hard failure rather than a skip: a suite that quietly stops exercising
    storage still reports green, which is worse than a red one.

    **Since PRD-014 STORY-004 it is not autouse.** Only `_storage_policy`'s `db`
    branch and the storage fixtures (`database_url`, `database_url_factory`)
    instantiate it, so a `-m "not db"` session never probes and runs with
    Docker stopped. A full run with Docker stopped ends at the *first `db` test*.
    """
    parts = urlsplit(_ENDPOINT)
    where = f"{parts.hostname}:{parts.port or 5432}{parts.path}"
    if "test" not in parts.path:
        pytest.exit(
            f"The suite drops every table of its database, and {where} is not named as a test\n"
            "database. Point HARNESS_TEST_DATABASE_URL at one whose name contains 'test'.",
            returncode=1,
        )
    try:
        psycopg.connect(_ENDPOINT, connect_timeout=5).close()
    except psycopg.Error as exc:
        pytest.exit(
            f"The test database at {where} is unreachable ({exc}).\n"
            "Start it with:\n"
            "  docker run -d --name harness-pg-test -p 5433:5432 -e POSTGRES_PASSWORD=harness \\\n"
            "    -e POSTGRES_DB=harness_test postgres:17.11@sha256:"
            "ff87138949ad9a46f32ff23bd6852b52ce024a13dffe9b4087be98292cdd3b4f -c fsync=off\n"
            "or point HARNESS_TEST_DATABASE_URL at another one.",
            returncode=1,
        )
    return _ENDPOINT


#: Set on an item whose setup or call already failed through the guard, so the
#: teardown check does not report the same access a second time.
_REFUSED = pytest.StashKey[bool]()


@pytest.fixture(autouse=True)
def _storage_policy(request, monkeypatch):
    """A `db` test starts on an empty database; any other test cannot reach one.

    Until STORY-005, `DATABASE_URL` had a default, so a test that reached storage
    without requesting a fixture quietly opened a real database and passed on what it
    found there. The isolation lives here rather than in the tests because some of
    those files are pinned (`test_untouched_app.py`) and because this way it holds for
    every test, not only for the ones that remember to ask. Explicit fixtures still win:
    `database_url` below patches the same setting afterwards, and pytest instantiates
    autouse fixtures first.

    **Since PRD-014 STORY-003 only `db` tests are reset** (the marker from
    `pytest_collection_modifyitems`), and every other test is refused storage
    outright. A test that is not `db` gets `DATABASE_URL` set to the endpoint --
    code that only *reads* the setting behaves as before -- and its patch points
    replaced by `_refuse()`: `database._shared_pool`, which every
    `get_connection()` goes through and which also stops a connection opened by an
    earlier `db` test from being lent, and psycopg's `connect`, which catches direct
    construction. Declared first among the function-scoped autouse fixtures, so
    nothing it guards runs before it.

    The guard rides on the test's own `monkeypatch`, so a test that patches
    either point itself is restored in the right order. The one way round it is
    `monkeypatch.undo()` in a test that is not `db`; the seven calls in
    `tests/test_db.py` are all in `db` tests.

    **Since PRD-014 STORY-005 a `db` test's driver calls are recorded.**
    `database._open_connection` is wrapped by `_recorded_connect()`, and `_current` points at this test from before the
    reset until this fixture's teardown. That teardown runs after the test's own
    fixtures have torn down, so their calls are recorded too. The `finally` clears
    the pointer even when the reset fails. A test that patches
    `_open_connection` itself layers over the wrapper and sees its own fake, unrecorded.
    """
    item = request.node
    if item.get_closest_marker(_DB_MARKER) is not None:
        monkeypatch.setattr(settings, "DATABASE_URL", request.getfixturevalue("_database_endpoint"))
        monkeypatch.setattr(
            database, "_open_connection", _recorded_connect(database._open_connection)
        )
        _begin(item)
        try:
            _reset_database()
            yield
        finally:
            _end(item)
        return
    monkeypatch.setattr(settings, "DATABASE_URL", _ENDPOINT)
    sink: list[str] = []
    refused = _refuse(item, sink)
    monkeypatch.setattr(database, "_shared_pool", refused)
    monkeypatch.setattr(psycopg, "connect", refused)
    monkeypatch.setattr(psycopg.Connection, "connect", refused)
    yield
    if sink and not item.stash.get(_REFUSED, False):
        pytest.fail(_UNDECLARED.format(nodeid=item.nodeid, where=sink[0]), pytrace=False)


@pytest.fixture(autouse=True)
def _fresh_storage_breaker():
    """Every test starts with a closed storage circuit breaker of its own (PRD-018 STORY-005).

    `database._storage_breaker` is module state that every unit of work records
    into, so without this the fifth test that exhausts a retry budget would open
    it for the sixth. It applies to every test, not only `db` ones: the non-`db`
    retry tests drive `_unit_of_work` through a fake world and record failures
    too. The original is restored by direct assignment, the way
    `_default_pattern_policy` restores its policy, because `tests/test_db.py`'s
    `monkeypatch.undo()` must not be able to leave a test's breaker behind.

    A test that wants an open breaker calls
    `database._storage_breaker.force_open(seconds)`, or installs one with an
    injected clock via `monkeypatch.setattr(database, "_storage_breaker",
    CircuitBreaker("storage", ..., clock=...))`.
    """
    original = database._storage_breaker
    # PRD-018 STORY-012: built through the factory so the swapped instance carries
    # the `breaker_opens` hook, as the production one does.
    database._storage_breaker = database._new_storage_breaker()
    yield
    database._storage_breaker = original


@pytest.fixture(autouse=True)
def _fresh_storage_counters():
    """Zero the process-local storage counters around every test (PRD-018 STORY-012).

    They are module globals (`app/db/storage_counters.py`), so without this a
    test's retries would show up in the next test's `/storage/status`.
    """
    storage_counters._reset()
    yield
    storage_counters._reset()


@pytest.fixture(autouse=True)
def _fresh_provider_health():
    """Every test starts with no provider breakers and zeroed counters (PRD-022 STORY-010).

    `upstream/health.py` keeps one breaker per provider as module state, so one
    test's outage would otherwise leave the next test's provider open.
    """
    provider_health.reset()
    yield
    provider_health.reset()


_audit_buffer_numbers = itertools.count(1)


@pytest.fixture(autouse=True)
def _isolated_audit_buffer(request, monkeypatch, tmp_path_factory):
    """Every test gets its own AUDIT_BUFFER_DIR and leaks no journal or drainer (PRD-018 STORY-009).

    The lifespans open the audit journal and start the drainer thread, so a
    lifespan test would otherwise write `./var/audit-buffer` in the repo. The
    path is under pytest's base temp and is NOT created here: the journal
    creates it on open, so a test that never opens one costs nothing. At
    teardown a journal or thread left open is force-cleaned (so the next test's
    `open_journal` cannot fail with "already open") and the leaking test fails
    by name. A non-`db` test must never meet the drainer thread (PRD-014 D2:
    nothing starts at import; only a lifespan starts it, and every lifespan test
    is a `db` test).
    """
    path = tmp_path_factory.getbasetemp() / "audit-buffer" / str(next(_audit_buffer_numbers))
    monkeypatch.setattr(settings, "AUDIT_BUFFER_DIR", str(path))
    yield
    leaked = journal_drainer.running() or audit_journal.current() is not None
    threads = [t for t in threading.enumerate() if t.name == "audit-journal-drainer" and t.is_alive()]
    if leaked or threads:
        journal_drainer._stop_all()
        if request.node.get_closest_marker(_DB_MARKER) is None:
            pytest.fail(
                "a non-db test met the audit-journal-drainer thread or journal "
                "(PRD-014 D2: only a lifespan starts it, and lifespan tests are db tests)",
                pytrace=False,
            )
        pytest.fail(
            "this test left the audit journal open or the audit-journal-drainer thread running "
            "(PRD-018 STORY-009): call journal_drainer.stop() / close_journal(), or exit the "
            "lifespan, before the test ends",
            pytrace=False,
        )


@pytest.fixture(autouse=True)
def _default_pattern_policy(monkeypatch):
    """Every test starts under the default pattern configuration (PRD-011 STORY-013).

    The default -- `PATTERNS_FILE` empty, `PATTERN_PROFILE_DEFAULT=chat`, the
    built-in policy in force -- is what an existing deployment gets after
    upgrading, so it is what every regression runs under unless a test opts out.
    Before this fixture the `/query` regression suites passed on it by luck:
    `Settings` reads `.env`, nothing reset either setting, and a developer's
    `PATTERN_PROFILE_DEFAULT=code` would have changed their verdicts. Pinning it
    here is the one way to reach those suites without editing them, which
    PRD-011 Section 11 forbids.

    A test that wants another policy patches the setting in its own fixture or
    body, which runs after this one, and may call `load()`: `_policy` is saved
    and restored directly rather than through `monkeypatch`, because `load()`
    rebinds it with a plain assignment and because `tests/test_db.py`'s
    `monkeypatch.undo()` must not be able to leave a test's policy behind.
    """
    monkeypatch.setattr(settings, "PATTERNS_FILE", "")
    monkeypatch.setattr(settings, "PATTERN_PROFILE_DEFAULT", "chat")
    original = pattern_config._policy
    yield
    pattern_config._policy = original


@pytest.fixture(autouse=True)
def _default_pii_policy():
    """Every test ends with the PII policies it started with (PRD-012 STORY-007).

    A test that patches a `PII_*` setting calls `pii_policy.load()` itself to
    see it. `_policies` is saved and restored directly, for the reason
    `_default_pattern_policy` gives: `load()` rebinds it with a plain
    assignment, which `monkeypatch` would not undo.
    """
    original = pii_policy._policies
    yield
    pii_policy._policies = original


@pytest.fixture(autouse=True)
def _default_action_policy(monkeypatch):
    """Every test starts under the built-in action policy (PRD-016 STORY-006).

    `_default_pattern_policy`'s shape and reason: a developer's `.env` with
    ACTION_POLICY_FILE set must not decide which policy a test runs under,
    and `load()` rebinds `_policy` with a plain assignment, which
    `monkeypatch` would not undo.
    """
    monkeypatch.setattr(settings, "ACTION_POLICY_FILE", "")
    original = action_config._policy
    yield
    action_config._policy = original


@pytest.fixture
def database_url(_database_endpoint, monkeypatch) -> str:
    """An isolated, empty database with `settings.DATABASE_URL` patched at it.

    No schema: `init_db()` has not run. Use `temp_db` for an initialized one.
    """
    monkeypatch.setattr(settings, "DATABASE_URL", _database_endpoint)
    return _database_endpoint


@pytest.fixture
def temp_db(database_url) -> str:
    """An isolated database with the current schema created.

    Named `temp_db` because that is what ~400 test signatures already spell; a
    module may override it to add seeding and still request this one by name.
    """
    init_db()
    return database_url


@pytest.fixture
def faulty_db(temp_db, monkeypatch):
    """A `db` database whose driver is wrapped by an empty `FaultScript` (PRD-018 STORY-003, D18).

    Yields the script: `script.add(Fault(...))` arms a failure, `script.forwarded()`
    and `script.connects` say what reached the real driver. The wrapper sits over
    whatever `database._open_connection` is at install time, so PRD-014's recorder still sees
    every forwarded call. The pooled connections are dropped at install (or the unfaulty
    one opened by `temp_db` would be lent) and at teardown (or the next test would
    inherit a faulty proxy). Real backoff sleeps run, at most 0.25 s per operation.
    """
    # Lazy: `tests/test_db_isolation_harness.py` copies this file into child pytest
    # runs, and a child that never uses the fixture must still import it.
    from tests.db_faults import FaultScript

    script = FaultScript()
    script.install(monkeypatch)
    yield script
    script.uninstall()


@pytest.fixture
def uninitialized_db(database_url) -> str:
    """A database `init_db()` never ran against, so no table exists at all.

    Serves the STORY-002 characterization tests, which pin what the storage
    layer does when the `users` table is absent -- a condition that has to be
    reachable without a test hand-rolling its own connection.
    """
    return database_url


@pytest.fixture(scope="session")
def database_url_factory(_database_endpoint) -> Callable[[str], str]:
    """Session-scoped URL minting for tests that hand the URL to a subprocess.

    Two reasons this exists alongside `database_url` rather than being folded
    into it. The probe fixtures in `test_admin_shell.py` and
    `test_render_invariants.py` are module-scoped, and a module-scoped fixture
    requesting a function-scoped one is a `ScopeMismatch`. And these callers
    pass the URL through the *child's* environment, so patching this process's
    `settings` would be a lie about what the fixture does.

    **It does not mint a distinct URL per call.** A call from inside a test finds the
    database `_storage_policy` emptied for it. A module-scoped probe is built before
    that, so there the database is emptied here; it would otherwise start on what the
    previous file left. `name` is kept because it documents the call site.
    """

    def make(name: str) -> str:
        if _current is None:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(settings, "DATABASE_URL", _database_endpoint)
                _reset_database()
        return _database_endpoint

    return make


@pytest.fixture
def db_connect() -> Callable[[str], object]:
    """Opens a connection to the database named by URL, for raw DDL.

    For the handful of tests that build a *pre-migration* schema by hand and so
    need a connection rather than the URL. "Raw" means the SQL is theirs and
    `init_db()` never ran -- the point of those tests is a table shape
    `init_db()` would not produce -- not that the connection bypasses the
    module.
    """

    def connect(url: str):
        return get_connection()

    return connect
