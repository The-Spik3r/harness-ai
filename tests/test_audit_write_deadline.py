"""PRD-025 STORY-009: a stalled audit write is journaled after a deadline (D7, 6.6).

The stall is a fake that waits on an Event and then calls the **real** insert,
so on the `db` tests the abandoned call really lands late. The deadline is set
by `monkeypatch`, below the settings validator's 1 s minimum (it runs only at
construction). The paused-server case is in `test_db_resilience_chaos.py`.
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait as real_wait

import pytest

from app.config import settings
from app.db import audit_journal, database, storage_counters
from app.db.database import get_connection, insert_audit_log
from app.db.errors import AuditUnavailableError
from app.db.journal_drainer import DrainOutcome, drain_once
from app.db.models import AuditLog
from app.services import action_audit, audit_deadline, audit_logger, pipeline_executor
from app.services.action_adapters import ToolCall
from app.services.action_config import BUILT_IN_POLICY
from app.services.action_policy import evaluate
from app.services.audit_logger import AuditRef, log_query
from app.services.identity import Identity

_KEY = "a" * 32
_RELEASED = "2026-09-16T09:00:00Z"
_CANARY = "CANARY-abandoned-text-41c7"
_USER = Identity("dana@deadline.test", "user")
_DEADLINE = 0.1
_BUFFERED = dict(streamed_realtime=False, reasoning_shown=False)
_STREAM = dict(streamed_realtime=True, reasoning_shown=False)


class _Blocked:
    """A write that waits for `release`, then calls the one it stands for."""

    def __init__(self, real):
        self.real = real
        self.release = threading.Event()
        self.landed = threading.Event()
        self.calls = 0

    def __call__(self, *args):
        self.calls += 1
        assert self.release.wait(10), "never released"
        try:
            return self.real(*args)
        finally:
            self.landed.set()

    def land(self):
        self.release.set()
        assert self.landed.wait(10), "the abandoned write never ran"


@pytest.fixture
def deadline(monkeypatch):
    """The deadline on; every test starts and ends with no executor."""
    audit_deadline._reset_for_tests()
    monkeypatch.setattr(settings, "AUDIT_WRITE_DEADLINE_SECONDS", _DEADLINE)
    yield
    audit_deadline._reset_for_tests()


@pytest.fixture
def block(monkeypatch, deadline):
    """Replaces a module's writer with a `_Blocked`, released at teardown."""
    made = []

    def _block(module, name, real=None):
        fake = _Blocked(real or getattr(module, name))
        monkeypatch.setattr(module, name, fake)
        made.append(fake)
        return fake

    yield _block
    for fake in made:
        fake.release.set()
    audit_deadline._reset_for_tests()


@pytest.fixture
def journal(tmp_path):
    opened = audit_journal.open_journal(str(tmp_path / "buf"), 1 << 20, 2)
    yield opened
    audit_journal.close_journal()


def _stalls() -> int:
    return storage_counters.snapshot().audit_writes_stalled


def _decisions(count):
    return [
        evaluate(ToolCall(f"call_{i}", "read", json.dumps({"path": f"a{i}"})), _USER, BUILT_IN_POLICY)
        for i in range(count)
    ]


def _decision_rows(write_id, count=2):
    return action_audit.decision_rows(_decisions(count), _USER, write_id, None)


def _seed(stream_state=None, write_id=_KEY) -> int:
    """A committed row, written directly: no deadline, no stall."""
    return insert_audit_log(
        AuditLog(
            timestamp=_RELEASED,
            user_id=_USER.user_id,
            prompt_hash="h",
            prompt_preview="p",
            stream_state=stream_state,
            write_id=write_id,
        )
    )


def _table(name):
    with get_connection() as conn:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {name} ORDER BY id").fetchall()]


# --- AC1: expiry journals, warns, counts -------------------------------------


def test_an_expired_log_query_is_journaled_with_decisions(journal, block, caplog):
    blocked = block(audit_logger, "insert_audit_log", real=lambda entry: 1)

    with caplog.at_level(logging.WARNING):
        ref = log_query("dana", "hi", journal_decisions=_decision_rows, **_BUFFERED)

    assert not blocked.landed.is_set()  # returned while the insert was still blocked
    assert ref.audit_id is None and ref.timestamp is None
    (entry,) = journal.pending()
    assert entry.audit.write_id == ref.write_id
    assert [d.write_id for d in entry.decisions] == [f"{ref.write_id}:0", f"{ref.write_id}:1"]
    assert (
        f"audit write stalled past deadline: user_id=dana write_id={ref.write_id} "
        f"seconds={_DEADLINE}"
    ) in caplog.text
    assert "audit row journaled" in caplog.text
    assert _stalls() == 1
    assert database._storage_breaker.status().state == "closed"  # OD4


def test_an_expired_record_is_journaled(journal, block, caplog):
    blocked = block(action_audit, "insert_action_decisions", real=lambda rows: [1])

    with caplog.at_level(logging.WARNING):
        ids = action_audit.record(_decisions(2), _USER, audit_ref=AuditRef(41, _KEY))

    assert ids == [] and not blocked.landed.is_set()
    (entry,) = journal.pending()
    assert entry.audit is None and entry.audit_id == 41 and entry.write_id == _KEY
    assert [d.write_id for d in entry.decisions] == [f"{_KEY}:0", f"{_KEY}:1"]
    assert f"user_id={_USER.user_id} write_id={_KEY}" in caplog.text
    assert "action decisions journaled" in caplog.text
    assert _stalls() == 1


def test_an_insert_that_finishes_before_the_cancel_still_expires(journal, deadline, monkeypatch):
    def finished_too_late(futures, timeout):
        real_wait(futures)
        return set(), set(futures)

    monkeypatch.setattr(audit_deadline, "wait", finished_too_late)
    monkeypatch.setattr(audit_logger, "insert_audit_log", lambda entry: 5)

    ref = log_query("dana", "hi", **_BUFFERED)

    assert ref.audit_id is None and _stalls() == 1
    assert [e.write_id for e in journal.pending()] == [ref.write_id]


def test_an_abandoned_failure_is_logged_by_class_only(journal, block, caplog):
    def fail(entry):
        raise RuntimeError(_CANARY)

    blocked = block(audit_logger, "insert_audit_log", real=fail)

    with caplog.at_level(logging.DEBUG):
        ref = log_query("dana", "hi", **_BUFFERED)
        blocked.land()
        audit_deadline._reset_for_tests()  # joins the thread that runs the callback

    assert f"abandoned audit write failed: write_id={ref.write_id} error=RuntimeError" in caplog.text
    assert _CANARY not in caplog.text


def test_a_failed_append_after_an_expiry_is_audit_unavailable(block):
    block(audit_logger, "insert_audit_log", real=lambda entry: 1)
    assert audit_journal.current() is None

    with pytest.raises(AuditUnavailableError):
        log_query("dana", "hi", **_BUFFERED)

    assert _stalls() == 1


def test_a_timeout_raised_by_the_write_is_not_an_expiry(journal, deadline, monkeypatch):
    def fail(entry):
        raise TimeoutError("the write's own")

    monkeypatch.setattr(audit_logger, "insert_audit_log", fail)

    with pytest.raises(TimeoutError):
        log_query("dana", "hi", **_BUFFERED)

    assert _stalls() == 0 and journal.pending() == []


# --- AC2: the late landing leaves one row ------------------------------------


@pytest.mark.parametrize("late_first", [True, False], ids=["before-the-drain", "after-the-drain"])
@pytest.mark.parametrize("kind", ["plain", "open", "closed", "decisions-only"])
def test_a_late_landing_leaves_one_row(temp_db, journal, block, kind, late_first):
    if kind == "decisions-only":
        audit_id = _seed()
        blocked = block(action_audit, "insert_action_decisions")
        action_audit.record(_decisions(2), _USER, audit_ref=AuditRef(audit_id, _KEY))
    else:
        if kind == "closed":
            _seed("open")
        blocked = block(audit_logger, "insert_audit_log")
        stream = {
            "plain": dict(journal_decisions=_decision_rows, **_BUFFERED),
            "open": dict(stream_state="open", released_at=_RELEASED, **_STREAM),
            "closed": dict(stream_state="closed", released_at=_RELEASED, **_STREAM),
        }[kind]
        log_query(_USER.user_id, "hi", write_id=_KEY, **stream)
    assert len(journal.pending()) == 1

    if late_first:
        blocked.land()
    assert drain_once(journal) is DrainOutcome.DRAINED
    if not late_first:
        blocked.land()
    audit_deadline._reset_for_tests()

    (row,) = _table("audit_logs")
    assert row["write_id"] == _KEY and journal.pending() == []
    assert row["stream_state"] == (kind if kind in ("open", "closed") else None)
    decisions = _table("action_decisions")
    if kind in ("plain", "decisions-only"):
        assert [d["write_id"] for d in decisions] == [f"{_KEY}:0", f"{_KEY}:1"]
        assert {d["audit_id"] for d in decisions} == {row["id"]}
    else:
        assert decisions == []
    # Counted once per call, though the row is written twice.
    snapshot = storage_counters.snapshot()
    assert snapshot.stream_rows_opened == (1 if kind == "open" else 0)
    assert snapshot.stream_rows_closed == (1 if kind == "closed" else 0)


@pytest.mark.parametrize("closed_first", [True, False], ids=["closed-first", "closed-after-expiry"])
def test_a_late_open_never_reverts_closed(temp_db, journal, block, closed_first):
    if closed_first:
        _seed("closed")
    blocked = block(audit_logger, "insert_audit_log")
    log_query(
        _USER.user_id, "hi", write_id=_KEY, stream_state="open", released_at=_RELEASED, **_STREAM
    )
    if not closed_first:
        _seed("closed")

    assert drain_once(journal) is DrainOutcome.DRAINED
    blocked.land()
    audit_deadline._reset_for_tests()

    (row,) = _table("audit_logs")
    assert row["stream_state"] == "closed"


# --- AC3: the MCP pre-forward write waits ------------------------------------


def test_the_mcp_write_waits_and_never_journals(journal, block):
    blocked = block(action_audit, "insert_action_decisions", real=lambda rows: [7])
    mcp = action_audit.McpRecord(
        surface="mcp", mcp_server=None, skills=(), arguments_canonical_hash="h",
        linked_decision_id=None, mcp_config_digest="d", jsonrpc_id=1,
    )
    returned = []
    caller = threading.Thread(
        target=lambda: returned.append(action_audit.record(_decisions(1), _USER, mcp=mcp))
    )

    caller.start()
    caller.join(_DEADLINE * 5)
    assert caller.is_alive() and returned == []  # not returned, so not forwarded
    assert journal.pending() == [] and _stalls() == 0
    blocked.release.set()
    caller.join(10)

    assert returned == [[7]] and journal.pending() == []
    assert audit_deadline._executor is None


# --- AC4: off, and on with a healthy database --------------------------------


def _write_threads(monkeypatch):
    seen = []
    monkeypatch.setattr(
        audit_logger, "insert_audit_log", lambda entry: seen.append(threading.current_thread()) or 5
    )
    monkeypatch.setattr(
        action_audit,
        "insert_action_decisions",
        lambda rows: seen.append(threading.current_thread()) or [1],
    )
    return seen


def test_deadline_off_runs_on_the_callers_thread(journal, monkeypatch):
    audit_deadline._reset_for_tests()
    monkeypatch.setattr(settings, "AUDIT_WRITE_DEADLINE_SECONDS", 0)
    seen = _write_threads(monkeypatch)

    ref = log_query("dana", "hi", **_BUFFERED)
    action_audit.record(_decisions(1), _USER, audit_ref=ref)

    assert seen == [threading.current_thread()] * 2
    assert audit_deadline._executor is None
    assert not [t for t in threading.enumerate() if t.name.startswith("audit-write")]


def test_a_healthy_write_journals_nothing(journal, deadline, monkeypatch):
    seen = _write_threads(monkeypatch)

    ref = log_query("dana", "hi", **_BUFFERED)
    ids = action_audit.record(_decisions(1), _USER, audit_ref=ref)

    assert ref.audit_id == 5 and ids == [1]
    assert all(t.name.startswith("audit-write") for t in seen) and len(seen) == 2
    assert journal.pending() == [] and _stalls() == 0


# --- the executor ------------------------------------------------------------


def test_a_write_queued_behind_stalled_threads_is_journaled_and_never_run(
    journal, block, monkeypatch
):
    monkeypatch.setattr(settings, "PIPELINE_MAX_WORKERS", 1)
    blocked = block(audit_logger, "insert_audit_log", real=lambda entry: 1)

    first = log_query("dana", "one", **_BUFFERED)
    second = log_query("dana", "two", **_BUFFERED)
    blocked.release.set()
    audit_deadline._reset_for_tests()

    assert blocked.calls == 1
    assert [e.write_id for e in journal.pending()] == [first.write_id, second.write_id]
    assert _stalls() == 2


def test_an_executor_that_takes_no_work_writes_on_the_callers_thread(journal, deadline, monkeypatch):
    seen = _write_threads(monkeypatch)
    closed = ThreadPoolExecutor(max_workers=1)
    closed.shutdown()
    monkeypatch.setattr(audit_deadline, "_executor", closed)

    assert log_query("dana", "hi", **_BUFFERED).audit_id == 5
    assert seen == [threading.current_thread()]


def test_pipeline_shutdown_drops_the_audit_executor_without_waiting(journal, block):
    blocked = block(audit_logger, "insert_audit_log", real=lambda entry: 1)
    log_query("dana", "hi", **_BUFFERED)
    assert audit_deadline._executor is not None

    started = time.monotonic()
    pipeline_executor.shutdown()

    assert time.monotonic() - started < 1
    assert audit_deadline._executor is None and not blocked.landed.is_set()
    pipeline_executor.shutdown()  # idempotent
    blocked.land()
