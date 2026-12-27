"""PRD-014's harness, asserted rather than assumed.

`tests/conftest.py` decides which tests are `db` tests (STORY-002), and later
stories key the reset, the guard and the diagnostics on that one decision. A
marker that silently stopped applying would not turn anything red: `-m db`
would just select fewer tests and `-m "not db"` would quietly reach storage.
So the rule is checked here, against the conftest's own constants. The guard
(STORY-003) is checked the same way, and so is the lazy endpoint (STORY-004).
So is the driver recorder and its `storage diagnostics` section (STORY-005), on
fabricated records and a fake driver: no test here causes a real stall.

The guard's tests never call the guard *installed* on themselves: its teardown
check would fail them. In-process they build their own `_refuse()`. The cases
that need a whole test to end -- a swallowed refusal, a worker thread, the
teardown check, `TestClient` -- run in a `pytester` child that loads a copy of
the real `tests/conftest.py`.
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import textwrap
from pathlib import Path
from types import SimpleNamespace

import psycopg
import pytest

from app.config import settings
from app.db import database
from app.db.database import get_connection
from tests import conftest as harness
from tests.db_catalog import table_names
from tests.db_faults import ADMIN_SHUTDOWN, CONNECT_REFUSED, CONNECTION_LOST, NO_ANSWER
from tests.conftest import (
    _DB_NODEIDS,
    _ENDPOINT,
    _RECORDS,
    _STALL_SECONDS,
    _STORAGE_FIXTURES,
    _UNDECLARED,
    _Call,
    _diagnostics,
    _first_app_frame,
    _in_db_nodeids,
    _infra_error,
    _RecordedConnection,
    _recorded_connect,
    _refuse,
    _verdict,
)

pytest_plugins = ("pytester",)

_REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def _through_temp_db(temp_db):
    return temp_db


# --- The marker, applied at collection ----------------------------------------


def test_a_fixture_built_on_temp_db_marks_its_test(_through_temp_db, request):
    """The test names no storage fixture itself. It is `db` only because
    `item.fixturenames` is the transitive closure, which is what lets a module
    wrap `temp_db` in its own seeding fixture without declaring anything."""
    assert request.node.get_closest_marker("db") is not None


def test_a_test_without_storage_is_not_marked(request):
    """If this fails, something marks every test, and `-m "not db"` selects
    nothing."""
    assert request.node.get_closest_marker("db") is None


def test_every_storage_fixture_is_a_conftest_fixture(request):
    """A rename in `conftest.py` that `_STORAGE_FIXTURES` did not follow would
    unmark every test using that fixture, and nothing else would notice."""
    manager = request.session._fixturemanager
    missing = [name for name in sorted(_STORAGE_FIXTURES) if not manager.getfixturedefs(name, request.node)]
    assert missing == []


def test_every_db_nodeids_entry_names_a_file_that_exists(request):
    """Same failure from the other side: a module renamed out from under its
    entry would silently stop being `db`."""
    missing = [
        entry for entry in _DB_NODEIDS if not (request.config.rootpath / entry.split("::", 1)[0]).is_file()
    ]
    assert missing == []


# --- How `_DB_NODEIDS` entries match --------------------------------------------


def test_a_module_path_matches_every_test_in_the_module():
    entries = ("tests/test_x.py",)
    assert _in_db_nodeids("tests/test_x.py::test_a", entries)
    assert _in_db_nodeids("tests/test_x.py::TestThing::test_b", entries)
    assert _in_db_nodeids("tests/test_x.py::test_c[1]", entries)


def test_a_module_path_does_not_match_a_module_it_prefixes():
    assert not _in_db_nodeids("tests/test_x_extra.py::test_a", ("tests/test_x.py",))


def test_a_nodeid_matches_itself():
    assert _in_db_nodeids("tests/test_x.py::test_a", ("tests/test_x.py::test_a",))


def test_a_nodeid_matches_its_parametrized_ids():
    entries = ("tests/test_x.py::test_a",)
    assert _in_db_nodeids("tests/test_x.py::test_a[/fake-audit]", entries)
    assert _in_db_nodeids("tests/test_x.py::test_a[1-2]", entries)


def test_a_class_nodeid_matches_its_methods():
    assert _in_db_nodeids("tests/test_x.py::TestThing::test_b", ("tests/test_x.py::TestThing",))


def test_a_nodeid_does_not_match_a_longer_name_it_prefixes():
    """A bare `startswith` would let an entry for `test_a` mark `test_ab`."""
    assert not _in_db_nodeids("tests/test_x.py::test_ab", ("tests/test_x.py::test_a",))


def test_a_nodeid_does_not_match_other_tests_in_its_module():
    assert not _in_db_nodeids("tests/test_x.py::test_b", ("tests/test_x.py::test_a",))


def test_no_entries_match_nothing():
    assert not _in_db_nodeids("tests/test_x.py::test_a", ())


# --- The reset, for db tests ------------------------------------------------------


@pytest.mark.db
def test_a_db_test_runs_on_the_endpoint_against_an_empty_database():
    """Written with the explicit marker, which is the other way to be `db`."""
    assert settings.DATABASE_URL == _ENDPOINT
    with get_connection() as conn:
        assert table_names(conn) == set()


# --- The guard, in-process ------------------------------------------------------


def test_a_test_that_is_not_db_has_every_patch_point_refused():
    """Looked at, never called: calling either would fail this test at teardown."""
    for point in (database._shared_pool, psycopg.connect, psycopg.Connection.connect):
        assert point.__qualname__ == "_refuse.<locals>.refused"
    assert settings.DATABASE_URL == _ENDPOINT


def test_the_refusal_names_the_test_the_frame_and_every_way_to_declare(request):
    sink: list[str] = []
    refused = _refuse(request.node, sink)

    with pytest.raises(pytest.fail.Exception) as excinfo:
        refused()

    message = str(excinfo.value)
    assert message.startswith(f"{request.node.nodeid} reached storage (")
    for name in sorted(_STORAGE_FIXTURES):
        assert name in message, name
    assert "@pytest.mark.db" in message
    assert "_DB_NODEIDS" in message
    assert len(sink) == 1


def test_the_refusal_is_not_caught_by_except_exception(request):
    """Routers turn `Exception` into status codes; the refusal must get past them."""
    refused = _refuse(request.node, [])
    assert not issubclass(pytest.fail.Exception, Exception)

    with pytest.raises(pytest.fail.Exception):
        try:
            refused()
        except Exception:  # noqa: BLE001 -- the point of the test
            pytest.fail("an `except Exception` swallowed the refusal")


def test_the_first_app_frame_is_the_innermost_app_frame(request, monkeypatch):
    sink: list[str] = []
    monkeypatch.setattr(database, "_shared_pool", _refuse(request.node, sink))

    with pytest.raises(pytest.fail.Exception, match=r"\(app/db/database\.py:get_connection\)"):
        database.get_connection()

    assert sink == ["app/db/database.py:get_connection"]


def test_without_an_app_frame_the_test_itself_is_named(request):
    """`psycopg.connect` called straight from a test has no `app/` frame."""
    sink: list[str] = []
    with pytest.raises(pytest.fail.Exception):
        _refuse(request.node, sink)()

    assert sink == [
        "tests/test_db_isolation_harness.py:test_without_an_app_frame_the_test_itself_is_named"
    ]
    assert _first_app_frame(request.node.path) == sink[0]


def test_the_teardown_check_recognises_the_message_by_its_first_words():
    """`pytest_runtest_makereport` matches on this prefix to avoid a double report."""
    assert _UNDECLARED.startswith("{nodeid} reached storage")


# --- The recorder and the verdict, in-process (STORY-005) -----------------------

def _call(op="execute", seconds=0.01, client=1, idle=0.1, error=None) -> _Call:
    return _Call(op, seconds, client, idle, error)


def _item() -> SimpleNamespace:
    return SimpleNamespace(stash=pytest.Stash())


class _FakeReal:
    """A psycopg connection, as far as the proxy can tell."""

    autocommit = False
    deadline = None

    def __init__(self, raises: Exception | None = None) -> None:
        self.raises = raises

    def execute(self, sql, *parameters):
        if self.raises is not None:
            raise self.raises
        return "cursor"


def test_the_verdict_with_nothing_recorded():
    assert _verdict([]) == "no driver calls recorded"


def test_the_verdict_on_a_dead_stream():
    records = [_call(seconds=0.02), _call(seconds=15.047, error="AdminShutdown 57P01")]
    assert _verdict(records) == "likely infrastructure -- execute took 15.05 s and ended in AdminShutdown 57P01"


def test_the_verdict_on_a_connect_error():
    records = [_call(op="connect", seconds=21.004, client=None, idle=None, error="ConnectionTimeout")]
    assert _verdict(records) == "likely infrastructure -- connect took 21.00 s and ended in ConnectionTimeout"


def test_the_verdict_on_a_stall_without_an_error():
    records = [_call(seconds=0.01), _call(op="commit", seconds=12.3)]
    assert _verdict(records) == "likely infrastructure -- commit took 12.30 s (no driver error)"


def test_the_verdict_with_no_infrastructure_signal():
    records = [_call(seconds=0.01), _call(seconds=0.4)]
    assert _verdict(records) == "no infrastructure signal (2 calls, slowest 0.40 s)"


def test_a_driver_error_outranks_a_slower_stall():
    records = [_call(seconds=14.0), _call(seconds=0.3, error="AdminShutdown 57P01")]
    assert _verdict(records) == "likely infrastructure -- execute took 0.30 s and ended in AdminShutdown 57P01"


def test_a_call_just_under_the_threshold_is_not_a_stall():
    assert _verdict([_call(seconds=_STALL_SECONDS - 0.01)]).startswith("no infrastructure signal")


def test_the_section_lists_counts_slowest_stalls_and_errors():
    records = [
        _call(op="connect", seconds=0.2, client=1, idle=None),
        _call(seconds=0.01, client=1),
        _call(op="connect", seconds=0.1, client=2, idle=None),
        _call(seconds=6.047, client=2, idle=0.12, error="AdminShutdown 57P01"),
        _call(op="commit", seconds=5.0, client=2),
    ]
    assert _diagnostics(records).splitlines() == [
        "calls: 5 on 2 connections, 2 connects",
        "slowest: execute 6.047 s (connection idle 0.12 s before) -> AdminShutdown 57P01",
        "over 4 s: execute 6.047 s, commit 5.000 s",
        "driver errors: 1 x AdminShutdown 57P01",
        "storage verdict: likely infrastructure -- execute took 6.05 s and ended in AdminShutdown 57P01",
    ]


def test_a_quiet_section_says_none():
    lines = _diagnostics([_call(op="connect", idle=None), _call()]).splitlines()
    assert lines[0] == "calls: 2 on 1 connection, 1 connect"
    assert "over 4 s: none" in lines
    assert "driver errors: none" in lines
    assert lines[-1].startswith("storage verdict: no infrastructure signal")


def test_an_empty_section_still_ends_in_a_verdict():
    assert _diagnostics([]).splitlines() == ["calls: 0", "storage verdict: no driver calls recorded"]


def test_infrastructure_failures_are_labelled_by_type_and_sqlstate():
    assert _infra_error(ADMIN_SHUTDOWN(), "execute") == "AdminShutdown 57P01"
    assert _infra_error(CONNECTION_LOST(), "execute") == "OperationalError"
    assert _infra_error(NO_ANSWER(), "commit") == "WaitTimeout"
    assert _infra_error(CONNECT_REFUSED(), "connect") == "OperationalError"


def test_a_statement_error_gets_no_label():
    assert _infra_error(psycopg.errors.UndefinedTable("x"), "execute") is None
    assert _infra_error(KeyError("x"), "execute") is None


def test_the_section_carries_neither_the_password_nor_sql(monkeypatch):
    item = _item()
    monkeypatch.setattr(harness, "_current", item)
    secret_sql = "SELECT secret_column FROM users WHERE token_hash = %s"
    failure = psycopg.OperationalError(f"postgresql://u:s3cret@db/x while running {secret_sql}")
    connection = _RecordedConnection(_FakeReal(raises=failure))

    with pytest.raises(psycopg.OperationalError):
        connection.execute(secret_sql, ("p4ram",))

    section = _diagnostics(item.stash[_RECORDS])
    assert "OperationalError" in section
    for leaked in ("s3cret", "secret_column", "p4ram"):
        assert leaked not in section, leaked


def test_the_proxy_forwards_a_plain_attribute():
    assert _RecordedConnection(_FakeReal()).autocommit is False


def test_the_proxy_forwards_an_assignment():
    """The pool sets `deadline` on what it lends; kept by the proxy, it would bound nothing."""
    real = _FakeReal()
    _RecordedConnection(real).deadline = 3.0
    assert real.deadline == 3.0


def test_the_proxy_reraises_the_drivers_own_exception_and_records_it(monkeypatch):
    """`_storage_error()` reads the type and SQLSTATE of the very object raised."""
    item = _item()
    monkeypatch.setattr(harness, "_current", item)
    original = ADMIN_SHUTDOWN()
    client = _RecordedConnection(_FakeReal(raises=original))

    with pytest.raises(psycopg.Error) as excinfo:
        client.execute("SELECT 1")

    assert excinfo.value is original
    (call,) = item.stash[_RECORDS]
    assert (call.op, call.client, call.error) == ("execute", client._number, "AdminShutdown 57P01")
    assert call.idle is not None and call.idle >= 0


def test_a_cached_client_records_into_the_test_that_uses_it(monkeypatch):
    """The pool lends a connection opened in one test to the next."""
    first, second = _item(), _item()
    monkeypatch.setattr(harness, "_current", first)
    client = _RecordedConnection(_FakeReal())
    assert client.execute("SELECT 1") == "cursor"

    monkeypatch.setattr(harness, "_current", second)
    client.execute("SELECT 2")
    client.execute("SELECT 3")

    assert len(first.stash[_RECORDS]) == 1
    assert len(second.stash[_RECORDS]) == 2


def test_outside_any_db_test_a_call_is_forwarded_and_not_recorded(monkeypatch):
    monkeypatch.setattr(harness, "_current", None)
    assert _RecordedConnection(_FakeReal()).execute("SELECT 1") == "cursor"


def test_connect_is_recorded_and_returns_a_recorded_client(monkeypatch):
    item = _item()
    monkeypatch.setattr(harness, "_current", item)
    real = _FakeReal()

    client = _recorded_connect(lambda: real)()

    assert isinstance(client, _RecordedConnection) and client._real is real
    (call,) = item.stash[_RECORDS]
    assert (call.op, call.client, call.idle, call.error) == ("connect", client._number, None, None)


def test_a_failed_connect_is_recorded_and_reraised_unchanged(monkeypatch):
    item = _item()
    monkeypatch.setattr(harness, "_current", item)
    original = CONNECT_REFUSED()

    def refuse(*args, **kwargs):
        raise original

    with pytest.raises(psycopg.Error) as excinfo:
        _recorded_connect(refuse)()

    assert excinfo.value is original
    (call,) = item.stash[_RECORDS]
    assert (call.op, call.client, call.error) == ("connect", None, "OperationalError")


def test_ending_another_items_recording_leaves_the_pointer(monkeypatch):
    mine, other = _item(), _item()
    monkeypatch.setattr(harness, "_current", mine)
    harness._end(other)
    assert harness._current is mine
    harness._end(mine)
    assert harness._current is None


# --- The guard, in a child run of the real conftest -----------------------------

#: Every guard child module starts here. A child with no `db` test never runs the
#: conftest's session probe, so the `_database_endpoint` override (closest definition
#: wins) is belt-and-braces: it keeps a `db` arm, should a guard child ever grow one,
#: off the network. `HARNESS_TEST_DATABASE_URL` points at a dead port as well, so a
#: connect that did happen would fail loudly rather than reach the test server.
_DEAD_URL = "postgresql://u:p@127.0.0.1:9/test"
_CHILD_PRELUDE = f"""
import asyncio

import psycopg
import pytest

from app.config import settings
from app.db import database
from app.db.database import get_connection


@pytest.fixture(scope="session")
def _database_endpoint():
    return "{_DEAD_URL}"
"""

#: The lazy endpoint's children start here instead: no override, so the real
#: `_database_endpoint` decides whether the dead port is ever probed. On top of
#: `_CHILD_PRELUDE` these tests would pass with the fixture autouse again.
_LAZY_PRELUDE = """
import pytest

from app.config import settings
"""

_GET_CONNECTION_REFUSED = "test_child.py::test_it reached storage (app/db/database.py:get_connection)"


#: The recorder's children start here: a fake server installed at import, so
#: `_storage_policy` wraps it as it would the real one, and `db` tests run
#: with no server. `_FAIL["execute"]` / `_FAIL["connect"]`, once set, is what is raised.
_FAKE_DRIVER_PRELUDE = f"""
import psycopg
import pytest

from app.db import database
from app.db.database import get_connection
from tests.db_fakes import FakeConnection
from tests.db_faults import ADMIN_SHUTDOWN

_FAIL = {{}}


def CONNECT_TIMEOUT():
    return psycopg.errors.ConnectionTimeout("connection timeout expired: postgresql://u:s3cret@db")


def _fake_open():
    if "connect" in _FAIL:
        raise _FAIL["connect"]()
    return FakeConnection(lambda: _FAIL, rows=())


database._open_connection = _fake_open


@pytest.fixture(scope="session")
def _database_endpoint():
    return "{_DEAD_URL}"
"""


def _run_child(pytester, monkeypatch, body: str, prelude: str = _CHILD_PRELUDE, *args: str):
    monkeypatch.setenv("PYTHONPATH", str(_REPO_ROOT))
    monkeypatch.setenv("HARNESS_TEST_DATABASE_URL", _DEAD_URL)
    pytester.makeconftest((_REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    pytester.makepyfile(test_child=prelude + textwrap.dedent(body))
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", *args)


def _section(output: str) -> str:
    """The `storage diagnostics` section of a child's output, header to verdict."""
    lines = output.splitlines()
    start = next(i for i, line in enumerate(lines) if "storage diagnostics" in line)
    end = next(i for i in range(start, len(lines)) if lines[i].startswith("storage verdict: "))
    return "\n".join(lines[start : end + 1])


def _assert_no_network(output: str) -> None:
    for sign in ("Connection refused", "connection timeout", "Cannot reach", "DatabaseUnreachableError"):
        assert sign not in output, sign


def test_reaching_storage_undeclared_fails_once_with_the_whole_message(pytester, monkeypatch):
    result = _run_child(pytester, monkeypatch, """
        def test_it():
            get_connection()
    """)

    result.assert_outcomes(failed=1)  # and errors=0: teardown does not report it again
    output = result.stdout.str()
    assert _GET_CONNECTION_REFUSED in output
    for name in sorted(_STORAGE_FIXTURES):
        assert name in output, name
    assert "@pytest.mark.db" in output
    assert "_DB_NODEIDS" in output
    _assert_no_network(output)


def test_an_except_exception_in_the_test_does_not_swallow_the_refusal(pytester, monkeypatch):
    result = _run_child(pytester, monkeypatch, """
        def test_it():
            try:
                get_connection()
            except Exception:
                pass
    """)

    result.assert_outcomes(failed=1)
    assert _GET_CONNECTION_REFUSED in result.stdout.str()


def test_an_access_swallowed_by_except_baseexception_fails_at_teardown(pytester, monkeypatch):
    result = _run_child(pytester, monkeypatch, """
        def test_it():
            try:
                get_connection()
            except BaseException:
                pass
    """)

    result.assert_outcomes(passed=1, errors=1)
    output = result.stdout.str()
    assert "ERROR at teardown of test_it" in output
    assert _GET_CONNECTION_REFUSED in output


def test_an_access_in_a_worker_thread_fails_at_teardown(pytester, monkeypatch):
    """`chat_ui/chat_ui/admin_state.py` reaches storage through `asyncio.to_thread`."""
    result = _run_child(pytester, monkeypatch, """
        def _swallowing():
            try:
                get_connection()
            except BaseException:
                pass

        def test_it():
            asyncio.run(asyncio.to_thread(_swallowing))
    """)

    result.assert_outcomes(passed=1, errors=1)
    assert _GET_CONNECTION_REFUSED in result.stdout.str()


def test_a_direct_psycopg_connect_is_refused_and_names_the_test(pytester, monkeypatch):
    result = _run_child(pytester, monkeypatch, """
        def test_it():
            psycopg.connect("postgresql://u:p@127.0.0.1:9/test")
    """)

    result.assert_outcomes(failed=1)
    output = result.stdout.str()
    assert "test_child.py::test_it reached storage (" in output
    assert "test_child.py:test_it)" in output
    _assert_no_network(output)


def test_a_pool_left_by_an_earlier_test_is_not_lent(pytester, monkeypatch):
    """The pool a `db` test leaves behind, installed by hand with a connection in it."""
    result = _run_child(pytester, monkeypatch, """
        def test_it():
            database._pool = object()
            get_connection().execute("SELECT 1")
    """)

    result.assert_outcomes(failed=1)
    assert _GET_CONNECTION_REFUSED in result.stdout.str()


def test_a_refusal_inside_a_testclient_request_fails_the_test(pytester, monkeypatch):
    """`ServerErrorMiddleware` catches `Exception` only, and `TestClient` re-raises
    server exceptions by default, so the refusal surfaces from the request."""
    result = _run_child(pytester, monkeypatch, """
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        api = FastAPI()

        @api.get("/x")
        def x():
            get_connection()
            return {}

        def test_it():
            TestClient(api).get("/x")
    """)

    result.assert_outcomes(failed=1)
    assert _GET_CONNECTION_REFUSED in result.stdout.str()


def test_a_test_that_touches_no_storage_does_not_hear_from_the_guard(pytester, monkeypatch):
    result = _run_child(pytester, monkeypatch, """
        def test_it():
            assert settings.DATABASE_URL == "postgresql://u:p@127.0.0.1:9/test"
    """)

    result.assert_outcomes(passed=1)


# --- The diagnostics section, in a child run of the real conftest ---------------


def test_a_failing_db_test_reports_storage_diagnostics(pytester, monkeypatch):
    result = _run_child(pytester, monkeypatch, """
        @pytest.mark.db
        def test_it():
            with get_connection() as conn:
                conn.execute("SELECT 1")
            assert False
    """, _FAKE_DRIVER_PRELUDE)

    result.assert_outcomes(failed=1)
    section = _section(result.stdout.str())
    assert "calls: " in section and "on 1 connection, 1 connect" in section
    assert "storage verdict: no infrastructure signal (" in section


def test_a_passing_db_test_has_no_section(pytester, monkeypatch):
    """`-rA` prints passing tests' sections too, so absence here means none was added."""
    result = _run_child(pytester, monkeypatch, """
        @pytest.mark.db
        def test_it():
            with get_connection() as conn:
                conn.execute("SELECT 1").fetchone()
    """, _FAKE_DRIVER_PRELUDE, "-rA")

    result.assert_outcomes(passed=1)
    assert "storage diagnostics" not in result.stdout.str()


def test_a_dead_stream_during_the_call_is_classified_as_infrastructure(pytester, monkeypatch):
    """Through `runpytest_subprocess`'s pipe, so the section must be ASCII: piped output on Windows is cp1252."""
    result = _run_child(pytester, monkeypatch, """
        @pytest.mark.db
        def test_it():
            _FAIL["execute"] = ADMIN_SHUTDOWN
            with get_connection() as conn:
                conn.execute("SELECT 1")
    """, _FAKE_DRIVER_PRELUDE)

    result.assert_outcomes(failed=1)
    result.stdout.fnmatch_lines(
        ["storage verdict: likely infrastructure -- execute took * s and ended in AdminShutdown 57P01"]
    )
    assert "driver errors: 1 x AdminShutdown 57P01" in _section(result.stdout.str())


def test_a_connect_error_in_setup_is_classified_and_redacted(pytester, monkeypatch):
    """The section repeats nothing of the driver's message, which can hold the password."""
    result = _run_child(pytester, monkeypatch, """
        _FAIL["connect"] = CONNECT_TIMEOUT

        @pytest.mark.db
        def test_it():
            pass
    """, _FAKE_DRIVER_PRELUDE)

    result.assert_outcomes(errors=1)
    section = _section(result.stdout.str())
    assert "calls: 1 on 0 connections, 1 connect" in section
    assert "storage verdict: likely infrastructure -- connect took " in section
    assert section.endswith("and ended in ConnectionTimeout")
    assert "s3cret" not in section


def test_a_teardown_failure_records_the_teardowns_calls(pytester, monkeypatch):
    """The test's fixtures tear down before `_storage_policy` clears the pointer."""
    result = _run_child(pytester, monkeypatch, """
        @pytest.fixture
        def dies_at_teardown():
            yield
            _FAIL["execute"] = ADMIN_SHUTDOWN
            with get_connection() as conn:
                conn.execute("SELECT 1")

        @pytest.mark.db
        def test_it(dies_at_teardown):
            pass
    """, _FAKE_DRIVER_PRELUDE)

    result.assert_outcomes(passed=1, errors=1)
    output = result.stdout.str()
    assert "ERROR at teardown of test_it" in output
    assert _section(output).endswith("and ended in AdminShutdown 57P01")


def test_a_failing_test_that_is_not_db_has_no_section(pytester, monkeypatch):
    result = _run_child(pytester, monkeypatch, """
        def test_it():
            assert False
    """, _FAKE_DRIVER_PRELUDE)

    result.assert_outcomes(failed=1)
    assert "storage diagnostics" not in result.stdout.str()


# --- The lazy endpoint, in a child run of the real conftest ---------------------


def test_a_test_that_is_not_db_runs_with_the_endpoint_unreachable(pytester, monkeypatch):
    """`-m "not db"` with Docker stopped, in one test: nothing asks for the probe."""
    result = _run_child(pytester, monkeypatch, """
        def test_it():
            assert settings.DATABASE_URL == "postgresql://u:p@127.0.0.1:9/test"
    """, prelude=_LAZY_PRELUDE)

    result.assert_outcomes(passed=1)
    assert "is unreachable" not in result.stdout.str()


def test_a_db_test_exits_the_run_with_the_unreachable_message(pytester, monkeypatch):
    """`pytest.exit` leaves no outcome summary to parse, so the return code and
    the message are the assertion."""
    result = _run_child(pytester, monkeypatch, """
        @pytest.mark.db
        def test_it():
            pass
    """, prelude=_LAZY_PRELUDE)

    assert result.ret == 1
    result.stdout.fnmatch_lines(["*The test database at 127.0.0.1:9/test is unreachable*"])
    output = result.stdout.str()
    assert "Start it with:" in output
    assert "1 passed" not in output
