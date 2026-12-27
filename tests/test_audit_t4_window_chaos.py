"""PRD-025 STORY-013: how long journaled rows stay out of the database after it recovers (T4).

A journaled row is on this instance's disk and in no other instance's view until the
drainer replays it (PRD-018 T4). This measures that window on a real outage: the test
PostgreSQL server is paused, 20 rows are written (all journaled; the breaker opens),
the server is unpaused, and the time from its first answer to the last drained row is
printed for STORY-015. Five repetitions unpause at different points of the breaker's
open period. No time is asserted: the figure depends on the machine and the backlog.

`@pytest.mark.chaos`, skipped unless `--run-chaos`, and never beside another pytest
process. It pauses only the server `HARNESS_TEST_PG_CONTAINER` names:

    HARNESS_TEST_PG_CONTAINER=harness-pg-test pytest tests/test_audit_t4_window_chaos.py --run-chaos -s
"""

import os
import statistics
import threading
import time

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import psycopg
import pytest

from app.config import settings
from app.db import audit_journal, database, journal_drainer
from app.db.database import get_connection
from app.services.audit_logger import log_query
from tests.test_db_resilience_chaos import _CONTAINER, _docker, _own_server, _test_server  # noqa: F401

pytestmark = pytest.mark.chaos

_ROWS = 20
#: How long the server stays paused after the last row is journaled. They spread the
#: recovery over the breaker's 10 s open period.
_OFFSETS = (0.0, 2.5, 5.0, 7.5, 10.0)
#: A hang guard, not a target.
_GIVE_UP_SECONDS = 60.0


def _first_answer(url: str, answered: list, give_up: threading.Event) -> None:
    """Append the instant the server first answers, on a connection of its own."""
    while not give_up.is_set():
        try:
            with psycopg.connect(url, connect_timeout=2, autocommit=True) as conn:
                conn.execute("SELECT 1")
            answered.append(time.monotonic())
            return
        except psycopg.Error:
            give_up.wait(0.05)


def _window(url: str, offset: float, directory: str) -> tuple:
    """One outage. Returns `(seconds from recovery to the last drained row, write_ids)`."""
    database._storage_breaker = database._new_storage_breaker()
    journal_drainer.start(directory, 1 << 20, 2)  # the real thread
    paused = False
    give_up = threading.Event()
    try:
        journal = journal_drainer._journal
        assert journal is not None and journal.pending() == []
        _docker("pause", _CONTAINER)
        paused = True
        write_ids = [
            log_query(
                "t4@chaos.test", f"t4 offset {offset} row {number}",
                streamed_realtime=False, reasoning_shown=False,
            ).write_id
            for number in range(_ROWS)
        ]
        time.sleep(offset)
        assert len(journal.pending()) == _ROWS  # otherwise there was nothing to drain

        answered: list = []
        probe = threading.Thread(target=_first_answer, args=(url, answered, give_up), daemon=True)
        probe.start()  # in flight across the unpause, so the recovery instant is not late
        unpaused_at = time.monotonic()
        _docker("unpause", _CONTAINER)
        paused = False
        while journal.pending():
            assert time.monotonic() - unpaused_at < _GIVE_UP_SECONDS, f"{len(journal.pending())} rows left"
            time.sleep(0.01)
        drained_at = time.monotonic()
        probe.join(10)
        assert answered, "the server never answered the probe"
        return max(0.0, drained_at - answered[0]), write_ids
    finally:
        give_up.set()
        if paused:
            _docker("unpause", _CONTAINER)
        journal_drainer.stop()


@pytest.mark.skipif(
    "HARNESS_TEST_PG_CONTAINER" not in os.environ,
    reason="set HARNESS_TEST_PG_CONTAINER to the server this test may pause",
)
def test_the_time_from_recovery_to_the_last_drained_row(_own_server, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DB_STATEMENT_TIMEOUT_SECONDS", 1.0)
    monkeypatch.setattr(database, "_storage_breaker", database._storage_breaker)  # restored after
    assert database._BREAKER_OPEN_SECONDS == 10.0  # what `_OFFSETS` spreads over
    windows, written = [], []

    for number, offset in enumerate(_OFFSETS):
        window, write_ids = _window(_own_server, offset, str(tmp_path / f"buffer-{number}"))
        windows.append(window)
        written.extend(write_ids)
        print(f"\nT4 rows={_ROWS} unpaused {offset:4.1f} s after the last append: {window:.3f} s")
        assert audit_journal.current() is None

    print(
        f"\nT4 recovery to last drained row, {len(windows)} runs of {_ROWS} rows: "
        f"min {min(windows):.3f} s, median {statistics.median(windows):.3f} s, max {max(windows):.3f} s"
    )
    with get_connection() as conn:
        counts = {
            row["write_id"]: row["n"]
            for row in conn.execute("SELECT write_id, COUNT(*) AS n FROM audit_logs GROUP BY write_id")
        }
    assert len(set(written)) == _ROWS * len(_OFFSETS)
    assert counts == {write_id: 1 for write_id in written}
