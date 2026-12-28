"""PRD-018 STORY-013 (Section 12 testing approach, D18): three real-fault tests, opt-in.

`tests/db_faults.py` proves the classifier and the retry rules with a scripted driver.
These prove the same contract against failures nobody scripted: a connection the
operating system refuses, a server that restarts under pooled connections, and a server
that stops answering. They are `@pytest.mark.chaos`, skipped unless `--run-chaos` is
given (`tests/conftest.py`), so neither the everyday run nor CI ever restarts anything:

    pytest tests/test_db_resilience_chaos.py -m chaos --run-chaos -v -s

**Never beside another pytest process.** They stop the `harness-pg-test` container
(`HARNESS_TEST_PG_CONTAINER` names another), and every `db` test uses it. The
`_test_server` fixture leaves it started and ready whatever the test did.

The restart test accepts "absorbed" and "refused with `StorageUnavailableError`", and
fails only on what the PRD forbids (a raw driver error, or a counter that moved twice).
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import logging
import re
import shutil
import subprocess
import threading
import time
from urllib.parse import urlparse

import psycopg
import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db import audit_journal, database
from app.db.database import admit_usage, find_user_by_token_hash, get_connection, insert_user
from app.db.errors import StorageUnavailableError
from app.db.journal_drainer import drain_once
from app.db.models import User
from app.main import app
from app.services import audit_deadline, query_pipeline
from app.services.identity import hash_token
from app.services.openrouter_client import OpenRouterResult

pytestmark = pytest.mark.chaos

_CONTAINER = os.environ.get("HARNESS_TEST_PG_CONTAINER", "harness-pg-test")
_LOG = "app.db.database"
_DEAD_PORT_URL = "postgresql://u:p@127.0.0.1:1/x"  # nothing listens on port 1: a refused connection
_TOKEN = "chaos-token"
_USER = "chaos@chaos.test"


def _retry_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.name == _LOG and "retry op=" in r.getMessage()]


def _seed_user() -> None:
    insert_user(User(user_id=_USER, role="user", token_hash=hash_token(_TOKEN)))


def test_connection_refused_is_absorbed_then_refused_by_the_breaker(temp_db, caplog):
    """A dead endpoint: bounded retries, then the breaker answers without touching the network."""
    caplog.set_level(logging.INFO, logger=_LOG)
    _seed_user()
    healthy_url = settings.DATABASE_URL
    token_hash = hash_token(_TOKEN)
    try:
        settings.DATABASE_URL = _DEAD_PORT_URL
        database._renew_pool()

        with pytest.raises(StorageUnavailableError):
            find_user_by_token_hash(token_hash)
        # Bounded: at most the three attempts of the budget. A refused connect is not
        # instant on every host (about 2 s on Windows), so the retry deadline (D1) may
        # spend the budget in fewer attempts; what is fixed is the class and the bound.
        exhausted = [
            r.getMessage()
            for r in caplog.records
            if r.name == _LOG and "retry exhausted" in r.getMessage()
        ]
        assert len(exhausted) == 1 and "class=not_sent" in exhausted[0]
        attempts = int(re.search(r"attempts=(\d+)", exhausted[0]).group(1))
        assert 1 <= attempts <= 3

        for _ in range(8):  # five failed operations open the breaker (threshold 5)
            if database._storage_breaker.status().state == "open":
                break
            with pytest.raises(StorageUnavailableError):
                find_user_by_token_hash(token_hash)
        assert database._storage_breaker.status().state == "open"

        seen = len(_retry_lines(caplog))
        started = time.monotonic()
        with pytest.raises(StorageUnavailableError) as refused:
            find_user_by_token_hash(token_hash)
        elapsed = time.monotonic() - started
        assert elapsed < 0.5, f"an open breaker took {elapsed:.3f} s to refuse"
        assert len(_retry_lines(caplog)) == seen  # no attempt was made
        assert refused.value.retry_after_seconds >= 1

        # The same outage through a real route: PRD Section 6.7's 503, fixed copy.
        response = TestClient(app, headers={"Authorization": f"Bearer {_TOKEN}"}).post(
            "/query", json={"prompt": "hello"}
        )
        assert response.status_code == 503
        assert int(response.headers["retry-after"]) >= 1
        for driver_text in ("PostgreSQL", "Connection refused", "127.0.0.1"):
            assert driver_text not in response.text
    finally:
        settings.DATABASE_URL = healthy_url
        database._renew_pool()


def _docker(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True, timeout=timeout)


def _wait_ready(url: str, seconds: float = 30) -> None:
    """Polls with a connection of its own, so the pool is left as it is."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            psycopg.connect(url, connect_timeout=2).close()
            return
        except Exception:  # noqa: BLE001 -- any failure means "not up yet"
            if time.monotonic() > deadline:
                raise
            time.sleep(0.3)


@pytest.fixture
def _test_server(temp_db):
    """Skips without Docker or without the container; always leaves the server up."""
    host = urlparse(settings.DATABASE_URL).hostname
    if shutil.which("docker") is None or host not in ("127.0.0.1", "localhost"):
        pytest.skip("chaos restart needs Docker and the local test server")
    try:
        _docker("inspect", _CONTAINER, timeout=15)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pytest.skip(f"no Docker container named {_CONTAINER}")
    url = settings.DATABASE_URL
    yield url
    try:
        _docker("start", _CONTAINER)  # a no-op when it is running
        _wait_ready(url)
    finally:
        database._renew_pool()


def test_a_server_restart_under_pooled_connections_is_absorbed(
    _test_server, caplog
):
    """The pool holds connections the restarted server no longer knows."""
    caplog.set_level(logging.INFO, logger=_LOG)
    _seed_user()
    token_hash = hash_token(_TOKEN)
    expected = find_user_by_token_hash(token_hash)  # leaves a connection in the pool
    assert expected is not None and expected.user_id == _USER

    _docker("restart", _CONTAINER)
    _wait_ready(_test_server)

    # An operation sees either the lost connection (retried on a new one) or a refusal; never a raw driver error.
    try:
        assert find_user_by_token_hash(token_hash) == expected
    except StorageUnavailableError:
        pass
    try:
        admit_usage(_USER)
    except StorageUnavailableError:
        pass

    for line in _retry_lines(caplog):
        print(line)  # visible with -s: the classes the real server produced
    with get_connection() as conn:
        row = conn.execute(
            "SELECT COALESCE(SUM(requests), 0) AS n FROM usage_daily WHERE user_id = %s", (_USER,)
        ).fetchone()
    assert row["n"] <= 1, "the counter moved twice: a non-idempotent write was replayed"


def test_a_server_that_stops_answering_costs_one_timeout_and_freezes_nobody(
    _test_server, caplog, monkeypatch
):
    """`docker pause`: packets are acknowledged and nothing answers. The old driver froze
    the whole interpreter here for as long as it lasted."""
    monkeypatch.setattr(settings, "DB_STATEMENT_TIMEOUT_SECONDS", 1.0)
    _seed_user()
    token_hash = hash_token(_TOKEN)
    assert find_user_by_token_hash(token_hash) is not None

    longest, last, stop = 0.0, time.monotonic(), threading.Event()

    def heartbeat():
        nonlocal longest, last
        while not stop.wait(0.01):
            now = time.monotonic()
            longest, last = max(longest, now - last), now

    thread = threading.Thread(target=heartbeat, daemon=True)
    _docker("pause", _CONTAINER)
    try:
        thread.start()
        started = time.monotonic()
        with pytest.raises(StorageUnavailableError):
            find_user_by_token_hash(token_hash)
        elapsed = time.monotonic() - started
    finally:
        stop.set()
        _docker("unpause", _CONTAINER)
    assert 1.0 <= elapsed < 4.0  # the statement timeout plus a second, once
    assert longest < 0.5
    assert find_user_by_token_hash(token_hash) is not None  # and it recovers


@pytest.fixture
def _own_server(_test_server):
    """PRD-025: the named server, and only if `DATABASE_URL` is its own."""
    published = _docker("port", _CONTAINER, "5432/tcp", timeout=15).stdout.split()
    if str(urlparse(_test_server).port) not in {address.rsplit(":", 1)[-1] for address in published}:
        pytest.skip(f"DATABASE_URL is not the server of {_CONTAINER}")
    return _test_server


@pytest.mark.skipif(
    "HARNESS_TEST_PG_CONTAINER" not in os.environ,
    reason="set HARNESS_TEST_PG_CONTAINER to the server this test may pause",
)
@pytest.mark.parametrize("run", range(5))
def test_a_paused_server_at_step_8_is_released_by_the_deadline(run, _own_server, tmp_path, monkeypatch):
    """PRD-025 D7: the server stops answering as the success row is written. The answer
    is released by the deadline, not by the statement timeout, and the row is one."""
    monkeypatch.setattr(settings, "AUDIT_WRITE_DEADLINE_SECONDS", 2.0)
    monkeypatch.setattr(
        "app.routers.query.call_openrouter",
        lambda messages, model="gpt-4", api_key=None, params=None, **kwargs: OpenRouterResult(
            response="ok", model_used=model, tokens_used=12
        ),
    )
    _seed_user()
    paused_at = []
    real_log_query = query_pipeline.log_query

    def log_query_on_a_paused_server(*args, **kwargs):
        _docker("pause", _CONTAINER)
        paused_at.append(time.monotonic())
        return real_log_query(*args, **kwargs)

    monkeypatch.setattr(query_pipeline, "log_query", log_query_on_a_paused_server)
    journal = audit_journal.open_journal(str(tmp_path / "buf"), 1 << 20, 2)
    try:
        client = TestClient(app, headers={"Authorization": f"Bearer {_TOKEN}"})
        try:
            response = client.post("/query", json={"prompt": f"hello {run}"})
            elapsed = time.monotonic() - paused_at[0]
        finally:
            if paused_at:
                _docker("unpause", _CONTAINER)
        print(f"released {elapsed:.3f} s after step 8")  # visible with -s
        assert response.status_code == 200
        assert response.json()["audit_id"] is None
        assert elapsed < 2.5
        (entry,) = journal.pending()
        write_id = response.json()["audit_ref"]
        assert entry.write_id == write_id

        _wait_ready(_own_server)
        audit_deadline._reset_for_tests()  # joins the abandoned insert
        drain_once(journal)
        assert journal.pending() == []
        with get_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM audit_logs WHERE write_id = %s", (write_id,)
            ).fetchone()
        assert row["n"] == 1
    finally:
        audit_deadline._reset_for_tests()
        audit_journal.close_journal()
