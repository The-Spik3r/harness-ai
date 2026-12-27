"""The stale-stream sweep (PRD-025 STORY-005: F7, D5, Sections 6.3 and 6.7).

An `open` audit row older than `AUDIT_STREAM_STALE_SECONDS` is marked `incomplete`,
at boot inside `init_db()` and on the journal drainer thread, both only with
`AUDIT_STREAM_WRITE_AHEAD` on. The `db` tests seed rows through `insert_audit_log`
and close them with a raw UPDATE; the non-`db` tests drive `journal_drainer._run`
with a stub journal, a fake `stop` and a fake clock, so none of them sleeps.
"""

import logging
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db import database, journal_drainer, storage_counters
from app.db.models import AuditLog
from app.main import app
from app.services.circuit_breaker import CircuitBreaker
from tests.db_faults import CONNECTION_LOST, DEADLOCK, Fault
from tests.test_db_concurrency import _WAIT, _second, held  # noqa: F401 - a fixture
from tests.test_db_resilience_drain import _FakeStop

_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_OLD = "2020-01-02T03:04:05Z"
_CUTOFF = "2021-01-01T00:00:00Z"
_MESSAGE = "stream not closed: the process ended or stalled after release (write-ahead row)"
_SWEEP_LOG = "stale stream sweep marked incomplete rows=%d"


@pytest.fixture
def switch_on(monkeypatch):
    monkeypatch.setattr(settings, "AUDIT_STREAM_WRITE_AHEAD", True)


def _seed(state="open", released_at=_OLD, **over) -> int:
    return database.insert_audit_log(
        AuditLog(
            **{
                "timestamp": _OLD,
                "user_id": "ana",
                "prompt_hash": "h",
                "stream_state": state,
                "released_at": released_at,
                **over,
            }
        )
    )


def _ago(seconds: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).strftime(_FORMAT)


def _row(audit_id: int) -> dict:
    with database.get_connection() as conn:
        return dict(conn.execute("SELECT * FROM audit_logs WHERE id = %s", (audit_id,)).fetchone())


def _state(audit_id: int) -> str:
    return _row(audit_id)["stream_state"]


def _close(audit_id: int) -> None:
    with database.get_connection() as conn:
        conn.execute("UPDATE audit_logs SET stream_state = 'closed' WHERE id = %s", (audit_id,))


def _sweep() -> int:
    return database.sweep_stale_stream_rows(_CUTOFF, database.STALE_STREAM_ERROR)


def _swept_counter() -> int:
    return storage_counters.snapshot().stream_rows_swept


def _sweep_messages(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "stale stream sweep" in r.getMessage()]


# --- db: the statement -------------------------------------------------------


def test_only_older_open_rows_become_incomplete(temp_db):
    stale = _seed()
    untouched = [
        _seed(released_at="2022-01-01T00:00:00Z"),  # newer
        _seed(released_at=_CUTOFF),  # strictly older only
        _seed(released_at=None),
        _seed("closed", error_message="kept"),
        _seed("incomplete", error_message="kept"),
        _seed(None, released_at=None),  # not a stream
    ]
    before = {i: _row(i) for i in [stale, *untouched]}

    assert database.STALE_STREAM_ERROR == _MESSAGE
    assert _sweep() == 1

    assert _row(stale) == {**before[stale], "stream_state": "incomplete", "error_message": _MESSAGE}
    assert {i: _row(i) for i in untouched} == {i: before[i] for i in untouched}
    assert _sweep() == 0


def test_a_close_committing_while_the_sweep_waits_stays_closed(temp_db, held):
    closing, other = _seed(), _seed()
    finish = held(lambda: _close(closing))
    sweep = _second(_sweep)

    finish()

    assert sweep.result(_WAIT) == 1
    assert (_state(closing), _state(other)) == ("closed", "incomplete")
    assert _row(closing)["error_message"] is None


def test_two_sweeps_at_once_count_each_row_once(temp_db, held):
    ids = [_seed() for _ in range(5)]
    finish = held(_sweep)
    second = _second(_sweep)

    assert finish() + second.result(_WAIT) == len(ids)
    assert {_state(i) for i in ids} == {"incomplete"}
    assert _swept_counter() == len(ids)


def test_a_deadlocked_sweep_is_retried(faulty_db):
    audit_id = _seed()
    faulty_db.add(Fault(DEADLOCK, sql="UPDATE audit_logs"))

    assert _sweep() == 1

    assert len(faulty_db.fired) == 1
    assert _state(audit_id) == "incomplete"
    assert _swept_counter() == 1


def test_a_lost_commit_answer_under_reports_and_never_double_counts(faulty_db, caplog):
    audit_id = _seed()
    faulty_db.add(
        Fault(CONNECTION_LOST, op="commit", when="after", follows="UPDATE audit_logs")
    )

    with caplog.at_level(logging.INFO, logger="app.db.database"):
        assert _sweep() == 0

    assert len(faulty_db.fired) == 1
    assert _state(audit_id) == "incomplete"
    assert _swept_counter() == 0
    assert _SWEEP_LOG % 1 not in _sweep_messages(caplog)


def test_a_sweep_that_changed_rows_logs_the_count_and_counts(temp_db, caplog):
    _seed(user_id="secret-user", error_message="secret-error")
    _seed()

    with caplog.at_level(logging.INFO, logger="app.db.database"):
        assert _sweep() == 2
        assert _sweep() == 0

    assert _sweep_messages(caplog) == [_SWEEP_LOG % 2]
    assert [r.levelno for r in caplog.records if "stale stream" in r.getMessage()] == [logging.INFO]
    assert "secret" not in caplog.text
    assert _swept_counter() == 2


# --- db: the boot ------------------------------------------------------------


def test_the_boot_sweeps_once_and_skips_a_locked_row(temp_db, held, switch_on, caplog):
    locked, free = _seed(), _seed()
    recent = _seed(released_at=_ago(60))
    finish = held(lambda: _close(locked))

    with caplog.at_level(logging.INFO, logger="app.db.database"):
        database.init_db()  # returns while the close still holds its row

    assert _state(free) == "incomplete"
    assert _sweep_messages(caplog) == [_SWEEP_LOG % 1]
    assert _swept_counter() == 1
    finish()
    assert (_state(locked), _state(recent)) == ("closed", "open")


def test_switch_off_boot_issues_no_sweep(faulty_db, monkeypatch):
    audit_id = _seed()
    monkeypatch.setattr(settings, "AUDIT_STREAM_WRITE_AHEAD", False)

    def no_clock():
        raise AssertionError("the off boot computed a cutoff")

    monkeypatch.setattr(database, "_stale_stream_cutoff", no_clock)
    faulty_db.calls.clear()

    database.init_db()

    assert faulty_db.calls, "the recorder saw nothing"
    assert not [sql for _, sql in faulty_db.calls if sql.startswith("UPDATE AUDIT_LOGS")]
    assert _state(audit_id) == "open"


# --- db: the drainer thread and the lifespan ---------------------------------


def test_the_real_drainer_thread_sweeps(temp_db, switch_on):
    audit_id = _seed()
    recent = _seed(released_at=_ago(60))

    journal_drainer.start(settings.AUDIT_BUFFER_DIR, 1 << 20, 2)
    try:
        deadline = time.monotonic() + _WAIT
        while _state(audit_id) == "open":
            assert time.monotonic() < deadline, "the drainer never swept"
            time.sleep(0.01)
    finally:
        journal_drainer.stop()

    assert (_state(audit_id), _state(recent)) == ("incomplete", "open")


def test_a_lifespan_leaves_a_stale_row_incomplete(temp_db, switch_on, monkeypatch):
    monkeypatch.setattr(settings, "RBAC_ENABLED", False)  # no user to bootstrap
    audit_id = _seed()

    with TestClient(app):
        assert _state(audit_id) == "incomplete"


# --- non-db: the drainer loop ------------------------------------------------

_EMPTY_JOURNAL = SimpleNamespace(pending=lambda: [])


@pytest.fixture
def sweeps(monkeypatch, switch_on):
    """The calls made to the sweep; a fresh closed breaker."""
    calls = []
    monkeypatch.setattr(
        database, "_storage_breaker", CircuitBreaker("storage", 1, 30, probe=lambda: True)
    )
    monkeypatch.setattr(
        database, "sweep_stale_stream_rows", lambda *args: calls.append(args) or 0
    )
    return calls


def _run(ticks: int, clock) -> None:
    journal_drainer._run(_EMPTY_JOURNAL, _FakeStop(ticks), clock)


def test_the_sweep_runs_at_most_every_60_s_with_an_empty_journal(sweeps):
    times = iter([0.0, 1.0, 59.9, 60.0, 61.0])
    seen = []

    def clock():
        seen.append(next(times))
        return seen[-1]

    _run(5, clock)

    assert seen == [0.0, 1.0, 59.9, 60.0, 61.0]
    assert [message for _, message in sweeps] == [_MESSAGE] * 2
    # The cutoff is AUDIT_STREAM_STALE_SECONDS ago, in the stored format.
    assert abs(
        datetime.strptime(sweeps[0][0], _FORMAT)
        - datetime.strptime(_ago(settings.AUDIT_STREAM_STALE_SECONDS), _FORMAT)
    ) <= timedelta(seconds=5)


def test_no_sweep_and_no_probe_while_the_breaker_is_not_closed(sweeps, monkeypatch):
    now, probes = [0.0], []
    breaker = CircuitBreaker(
        "storage", 1, 30, probe=lambda: probes.append(1) or True, clock=lambda: now[0]
    )
    monkeypatch.setattr(database, "_storage_breaker", breaker)
    breaker.force_open(30)
    now[0] = 1000.0  # the open window has elapsed: only before() would probe

    _run(3, lambda: now[0])

    assert sweeps == [] and probes == []
    assert breaker.status().state == "open"


def test_a_failing_sweep_is_logged_without_parameters_and_draining_goes_on(
    sweeps, monkeypatch, caplog
):
    drains, attempts = [], []

    def fail(*args):
        attempts.append(args)
        raise RuntimeError("secret-parameter")

    monkeypatch.setattr(database, "sweep_stale_stream_rows", fail)
    monkeypatch.setattr(
        journal_drainer,
        "drain_once",
        lambda journal: drains.append(1) or journal_drainer.DrainOutcome.EMPTY,
    )
    times = iter([0.0, 1.0, 60.0, 61.0])

    with caplog.at_level(logging.INFO, logger="app.db.journal_drainer"):
        _run(4, lambda: next(times))

    assert len(drains) == 4
    assert len(attempts) == 2  # a failure waits out the interval too
    assert _sweep_messages(caplog) == ["stale stream sweep failed error=RuntimeError"] * 2
    assert "secret" not in caplog.text


def test_switch_off_reads_no_clock_and_sweeps_nothing(sweeps, monkeypatch):
    monkeypatch.setattr(settings, "AUDIT_STREAM_WRITE_AHEAD", False)

    def forbidden():
        raise AssertionError("the off loop read the clock")

    _run(3, forbidden)

    assert sweeps == []
