"""PRD-025 STORY-004: one row per `write_id`, final wins (D2, D6, 6.4).

A `closed` row upserts over its `open` or `incomplete` one; every other keyed
insert is still `DO NOTHING`. `log_query` passes the stream fields through and
counts each recorded stream row once. No pipeline caller passes them yet
(STORY-006), so these tests are the callers. STORY-005 (the sweep) is built in
parallel: here the sweep is the one `UPDATE` it amounts to.
"""

import dataclasses
import os
import re

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest

from app.db import audit_journal, database, storage_counters
from app.db.database import drain_journal_entry, get_connection, insert_audit_log
from app.db.errors import AuditUnavailableError, StorageUnavailableError
from app.db.journal_drainer import DrainOutcome, drain_once
from app.db.models import AuditLog
from app.services import audit_logger
from app.services.audit_logger import AuditRef, log_query
from tests.db_faults import CONNECTION_LOST, Fault
from tests.test_db_concurrency import _second, held  # noqa: F401 -- `held` is a fixture

_KEY = "a" * 32
_RELEASED = "2026-09-16T09:00:00Z"
_STREAM = dict(streamed_realtime=True, reasoning_shown=False)


def _row(version: int, **over) -> AuditLog:
    """A row whose every column differs between `version` 1 and 2."""
    values = {}
    for field in dataclasses.fields(AuditLog):
        kind = str(field.type)
        if field.name == "id":
            continue
        if "bool" in kind:
            values[field.name] = version == 2
        elif "int" in kind:
            values[field.name] = version
        elif "float" in kind:
            values[field.name] = version / 4
        else:
            values[field.name] = f"{field.name}-{version}"
    return AuditLog(**{**values, "write_id": _KEY, **over})


def _rows() -> list[dict]:
    with get_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY id").fetchall()]


def _sweep() -> None:
    with get_connection() as conn:
        conn.execute("UPDATE audit_logs SET stream_state = 'incomplete' WHERE stream_state = 'open'")


@pytest.fixture
def journal(tmp_path):
    opened = audit_journal.open_journal(str(tmp_path / "buf"), 1 << 20, 2)
    yield opened
    audit_journal.close_journal()


def _unavailable(*args, **kwargs):
    raise StorageUnavailableError("down", 1)


# --- AC1: log_query ----------------------------------------------------------


def test_log_query_uses_the_given_write_id_and_fields(temp_db):
    stream = dict(
        write_id=_KEY, stream_state="open", released_at=_RELEASED, stream_owner="host-1",
        reasoning_hash="rh", reasoning_chars=12,
    )

    ref = log_query("ana", "hi", **stream, **_STREAM)

    (row,) = _rows()
    assert ref == AuditRef(row["id"], _KEY)
    assert {name: row[name] for name in stream} == stream
    assert row["timestamp"] == ref.timestamp == _RELEASED  # 6.4: equal while open

    log_query("ana", "hi", **{**stream, "stream_state": "closed"}, **_STREAM)
    (closed,) = _rows()
    assert closed["stream_state"] == "closed" and closed["released_at"] == _RELEASED
    assert closed["timestamp"] != _RELEASED  # the close is stamped when it is made


@pytest.mark.parametrize(
    "stream", [{}, {"stream_state": "open", "released_at": _RELEASED}], ids=["none", "open"]
)
def test_without_a_close_the_statement_is_todays(temp_db, monkeypatch, stream):
    seen = []
    real = database._Connection.execute

    def execute(self, sql, *parameters):
        seen.append(sql)
        return real(self, sql, *parameters)

    monkeypatch.setattr(database._Connection, "execute", execute)

    ref = log_query("ana", "hi", streamed_realtime=False, reasoning_shown=False, **stream)

    assert [s for s in seen if "INSERT INTO audit_logs" in s] == [
        database._INSERT_AUDIT_LOG_SQL + database._ON_WRITE_ID_CONFLICT
    ]
    assert re.fullmatch(r"[0-9a-f]{32}", ref.write_id)
    (row,) = _rows()
    assert row["stream_state"] == stream.get("stream_state") and row["stream_owner"] is None
    assert row["reasoning_hash"] is None and row["reasoning_chars"] is None


# --- AC2: the 6.4 table ------------------------------------------------------


@pytest.mark.parametrize("incoming", ["open", "closed"])
@pytest.mark.parametrize("existing", [None, "open", "incomplete", "closed"])
def test_precedence_table(temp_db, existing, incoming):
    first_id = insert_audit_log(_row(1, stream_state=existing)) if existing else None
    before = _rows()

    returned = insert_audit_log(_row(2, stream_state=incoming))

    (row,) = _rows()
    assert returned == row["id"]
    if existing is None:
        assert row["user_id"] == "user_id-2" and row["stream_state"] == incoming
        return
    assert returned == first_id
    if incoming == "closed" and existing != "closed":
        second = dataclasses.asdict(_row(2, stream_state="closed"))
        expected = {
            name: int(value) if isinstance(value, bool) else value for name, value in second.items()
        }
        expected.update(
            id=first_id, released_at="released_at-1", stream_owner="stream_owner-1"
        )
        assert row == expected
    else:
        assert [row] == before


def test_set_list_is_the_insert_columns_but_three():
    updates = database._ON_WRITE_ID_CLOSE.split("DO UPDATE SET ")[1].split(" WHERE ")[0]
    assigned = [part.split(" = ") for part in updates.split(", ")]
    inserted = database._INSERT_AUDIT_LOG_SQL.split("(")[1].split(")")[0].split(", ")

    assert all(value == f"excluded.{column}" for column, value in assigned)
    assert [column for column, _ in assigned] == [
        c for c in inserted if c not in {"write_id", "released_at", "stream_owner"}
    ]


# --- AC3: the five orderings -------------------------------------------------


def _assert_one_closed_row() -> None:
    (row,) = _rows()
    assert row["stream_state"] == "closed" and row["user_id"] == "user_id-2"


def test_open_journaled_then_close_direct(temp_db, journal):
    journal.append(_row(1, stream_state="open"))
    insert_audit_log(_row(2, stream_state="closed"))

    assert drain_once(journal) is DrainOutcome.DRAINED
    _assert_one_closed_row()


@pytest.mark.parametrize("open_first", [True, False], ids=["before-the-close", "after-the-close"])
def test_close_journaled_then_open_drained(temp_db, journal, open_first):
    journal.append(_row(2, stream_state="closed"))
    stalled = _row(1, stream_state="open")  # e.g. another process's journal

    if open_first:
        drain_journal_entry(stalled, ())
    assert drain_once(journal) is DrainOutcome.DRAINED
    if not open_first:
        drain_journal_entry(stalled, ())

    _assert_one_closed_row()


def test_sweep_before_close(temp_db):
    insert_audit_log(_row(1, stream_state="open"))
    _sweep()
    insert_audit_log(_row(2, stream_state="closed"))

    _assert_one_closed_row()


def test_close_before_sweep(temp_db):
    insert_audit_log(_row(1, stream_state="open"))
    insert_audit_log(_row(2, stream_state="closed"))
    _sweep()

    _assert_one_closed_row()


def test_a_stalled_open_landing_after_the_close(temp_db):
    closed_id = insert_audit_log(_row(2, stream_state="closed"))

    assert insert_audit_log(_row(1, stream_state="open")) == closed_id
    _assert_one_closed_row()


def test_a_close_racing_an_uncommitted_open_waits_and_overwrites(held):
    finish = held(lambda: insert_audit_log(_row(1, stream_state="open")))
    close = _second(lambda: insert_audit_log(_row(2, stream_state="closed")))

    open_id = finish()

    assert close.result(5) == open_id
    _assert_one_closed_row()


def test_an_open_racing_an_uncommitted_close_waits_and_changes_nothing(held):
    finish = held(lambda: insert_audit_log(_row(2, stream_state="closed")))
    stalled = _second(lambda: insert_audit_log(_row(1, stream_state="open")))

    closed_id = finish()

    assert stalled.result(5) == closed_id
    _assert_one_closed_row()


# --- counters: once per recorded stream row ----------------------------------


def _counted() -> tuple[int, int]:
    snapshot = storage_counters.snapshot()
    return snapshot.stream_rows_opened, snapshot.stream_rows_closed


def _log(state, **over):
    return log_query("ana", "hi", stream_state=state, released_at=_RELEASED, **_STREAM, **over)


def test_counters_count_once_per_committed_row(temp_db):
    _log(None)
    assert _counted() == (0, 0)
    ref = _log("open")
    assert _counted() == (1, 0)
    _log("closed", write_id=ref.write_id)
    assert _counted() == (1, 1)


def test_a_retried_insert_counts_once(faulty_db):
    faulty_db.add(Fault(CONNECTION_LOST, sql="INSERT INTO AUDIT_LOGS"))

    _log("open")

    assert faulty_db.fired and _counted() == (1, 0)


def test_counters_count_a_journaled_row_once_and_the_drain_adds_none(temp_db, journal, monkeypatch):
    monkeypatch.setattr(audit_logger, "insert_audit_log", _unavailable)
    ref = _log("open")
    assert _counted() == (1, 0)
    _log("closed", write_id=ref.write_id)
    assert _counted() == (1, 1)

    assert drain_once(journal) is DrainOutcome.DRAINED
    assert drain_once(journal) is DrainOutcome.EMPTY

    assert _counted() == (1, 1)
    (row,) = _rows()
    assert row["stream_state"] == "closed"


def test_an_unrecorded_row_counts_nothing(monkeypatch):
    monkeypatch.setattr(audit_logger, "insert_audit_log", _unavailable)
    assert audit_journal.current() is None

    with pytest.raises(AuditUnavailableError):
        _log("open")

    assert _counted() == (0, 0)
