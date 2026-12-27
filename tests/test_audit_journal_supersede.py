"""PRD-025 STORY-004: one pending journal entry per `write_id` (D2, D6, 6.6).

A `closed` entry, or a decisions-only one, supersedes a pending `open` entry:
on append, on adoption, and against a drain already in flight. Only the tests
at the end touch the database.
"""

import json
import os
import uuid

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest

from app.db import audit_journal, database, journal_drainer
from app.db.audit_journal import AuditJournal
from app.db.database import get_connection, insert_audit_log, list_action_decisions
from app.db.errors import AuditUnavailableError, StorageUnavailableError
from app.db.journal_drainer import DrainOutcome, drain_once
from app.db.models import ActionDecisionRow, AuditLog
from app.services import action_audit
from app.services.action_adapters import ToolCall
from app.services.action_config import BUILT_IN_POLICY
from app.services.action_policy import evaluate
from app.services.audit_logger import AuditRef
from app.services.identity import Identity

_KEY = "a" * 32
_TS = "2026-09-16T09:00:00Z"
_USER = Identity("dana@supersede.test", "user")


def _audit(state, write_id=_KEY, **over) -> AuditLog:
    base = dict(
        timestamp=_TS, user_id="u1", prompt_hash="h", dedup_key="k",
        write_id=write_id, stream_state=state,
    )
    return AuditLog(**{**base, **over})


def _decision(index=0) -> ActionDecisionRow:
    return ActionDecisionRow(
        timestamp=_TS, audit_id=None, session_id=None, user_id="u1", role="user",
        tool_call_id="call_1", tool_name="run", operation_kind=None, target_preview=None,
        arguments_hash="ah", arguments_preview=None, decision="allow", rule="r", reason="why",
        granted_by=None, classifications="[]", policy_digest="pd", write_id=f"{_KEY}:{index}",
    )


def _append(journal, kind):
    """Append the entry `kind` names: an audit row's state, or `decisions`."""
    if kind == "decisions":
        return journal.append(None, (_decision(),), audit_id=7, write_id=_KEY)
    return journal.append(_audit(kind))


def _journal(tmp_path) -> AuditJournal:
    return AuditJournal(str(tmp_path / "buf"), 1 << 20, 2)


@pytest.fixture
def journal(tmp_path):
    j = _journal(tmp_path)
    yield j
    j.close()


@pytest.fixture(autouse=True)
def _clean_drainer_state():
    journal_drainer._held_back.clear()
    yield
    journal_drainer._held_back.clear()


_SUPERSEDERS = ["closed", "decisions"]


def _is(entry, kind) -> bool:
    if kind == "decisions":
        return entry.audit is None and entry.audit_id == 7
    return entry.audit is not None and entry.audit.stream_state == kind


# --- append ------------------------------------------------------------------


@pytest.mark.parametrize("kind", _SUPERSEDERS)
def test_a_pending_open_is_superseded(journal, kind):
    journal.append(_audit("open"))

    _append(journal, kind)

    (entry,) = journal.pending()
    assert _is(entry, kind) and journal.entries() == 1
    overlay = journal.pending_audit_rows("u1", "k")
    assert [r.stream_state for r in overlay] == ([] if kind == "decisions" else ["closed"])
    # Both lines are in the file until it compacts.
    assert journal.bytes() == journal.path.stat().st_size
    assert len(journal.path.read_bytes().splitlines()) == 2


@pytest.mark.parametrize(
    "first, second",
    [
        ("closed", "closed"), ("closed", "open"), ("open", "open"),
        (None, None), (None, "closed"), ("open", None),
        ("decisions", "decisions"), ("decisions", "closed"), ("decisions", "open"),
        ("closed", "decisions"), (None, "decisions"),
    ],
)
def test_every_other_duplicate_is_refused(journal, first, second):
    _append(journal, first)
    size = journal.bytes()

    with pytest.raises(ValueError, match="already pending"):
        _append(journal, second)

    assert journal.bytes() == size
    (entry,) = journal.pending()
    assert _is(entry, first) if first else entry.audit.stream_state is None


def test_an_open_entry_carries_no_decisions(journal):
    with pytest.raises(ValueError, match="no decisions"):
        journal.append(_audit("open"), (_decision(),))

    assert journal.pending() == [] and journal.bytes() == 0


@pytest.mark.parametrize("kind", _SUPERSEDERS)
def test_a_refused_append_leaves_the_open_pending(tmp_path, monkeypatch, kind):
    journal = _journal(tmp_path)
    journal.append(_audit("open"))

    def refuse(_fd):
        raise OSError(28, "no space")

    with monkeypatch.context() as patched:
        patched.setattr(audit_journal.os, "fsync", refuse)
        with pytest.raises(AuditUnavailableError):
            _append(journal, kind)

    (entry,) = journal.pending()
    assert _is(entry, "open")
    journal.close()


# --- reopen and adoption -----------------------------------------------------


def _adopted(tmp_path) -> AuditJournal:
    journal = _journal(tmp_path)
    journal.adopt()
    return journal


@pytest.mark.parametrize("kind", _SUPERSEDERS)
def test_one_file_with_both_lines_adopts_as_the_superseder(tmp_path, kind):
    a = _journal(tmp_path)
    a.append(_audit("open"))
    _append(a, kind)
    a.close()

    b = _adopted(tmp_path)
    try:
        (entry,) = b.pending()
        assert _is(entry, kind)
        b.mark_drained(entry)
        assert b.entries() == 0 and b.adopted_files() == 0 and not a.path.exists()
    finally:
        b.close()


@pytest.mark.parametrize("open_name", ["0", "z"], ids=["open-file-first", "open-file-last"])
@pytest.mark.parametrize("kind", _SUPERSEDERS)
def test_two_files_adopt_as_the_superseder_in_either_order(tmp_path, kind, open_name):
    paths = {}
    for name, what in ((open_name, "open"), ("z" if open_name == "0" else "0", kind)):
        journal = _journal(tmp_path)
        _append(journal, what)
        journal.close()
        paths[what] = journal.path.with_name(f"audit-journal-{name}-{uuid.uuid4().hex}.jsonl")
        journal.path.rename(paths[what])

    b = _adopted(tmp_path)
    try:
        (entry,) = b.pending()
        assert _is(entry, kind)
        assert not paths["open"].exists() and paths[kind].exists()  # its only line was retired
        assert b.bytes() == paths[kind].stat().st_size and b.adopted_files() == 1
        b.mark_drained(entry)
        assert b.adopted_files() == 0 and not paths[kind].exists()
    finally:
        b.close()


def test_a_torn_close_line_leaves_the_open_pending(tmp_path):
    a = _journal(tmp_path)
    a.append(_audit("open"))
    a.close()
    line = audit_journal._encode(audit_journal.JournalEntry(_KEY, _TS, _audit("closed"), None, ()))
    with a.path.open("ab") as file:
        file.write(line[:-20])  # the crash, mid-write: nothing was retired yet

    b = _adopted(tmp_path)
    try:
        (entry,) = b.pending()
        assert _is(entry, "open") and b.status().torn_tail_discarded == 1
    finally:
        b.close()


# --- mark_drained by entry ---------------------------------------------------


@pytest.mark.parametrize("kind", _SUPERSEDERS)
def test_marking_a_superseded_entry_keeps_the_superseder(journal, kind):
    old = journal.append(_audit("open"))
    _append(journal, kind)

    journal.mark_drained(old)

    (entry,) = journal.pending()
    assert _is(entry, kind)
    journal.mark_drained(entry)
    assert journal.entries() == 0 and journal.path.stat().st_size == 0
    with pytest.raises(KeyError):
        journal.mark_drained(entry)


def test_draining_the_close_compacts_with_an_earlier_entry_ahead_of_both(journal):
    journal.append(_audit(None, write_id="b" * 32))
    journal.append(_audit("open"))
    journal.append(_audit("closed"))
    first, close = journal.pending()

    journal.mark_drained(close)
    assert journal.path.stat().st_size > 0  # the first line is not drained
    journal.mark_drained(first)

    assert journal.path.stat().st_size == 0 and journal.entries() == 0


# --- the drainer -------------------------------------------------------------


class _FakeDrain:
    """`database.drain_journal_entry`; runs `during` once, inside the first call."""

    def __init__(self, monkeypatch, during=None, error=None):
        self.states, self.during, self.error = [], during, error
        monkeypatch.setattr(database, "drain_journal_entry", self)

    def __call__(self, audit, decisions, *, audit_id=None):
        self.states.append("decisions" if audit is None else audit.stream_state)
        during, self.during = self.during, None
        if during:
            during()
        error, self.error = self.error, None
        if error:
            raise error
        return 7


@pytest.mark.parametrize("kind", _SUPERSEDERS)
def test_a_supersede_while_the_open_is_being_drained(journal, monkeypatch, kind):
    journal.append(_audit("open"))
    drain = _FakeDrain(monkeypatch, during=lambda: _append(journal, kind))

    assert drain_once(journal) is DrainOutcome.DRAINED
    (entry,) = journal.pending()
    assert _is(entry, kind)
    assert drain_once(journal) is DrainOutcome.DRAINED

    assert drain.states == ["open", kind] and journal.entries() == 0


@pytest.mark.parametrize("kind", _SUPERSEDERS)
def test_a_held_back_open_does_not_hold_back_its_superseder(journal, monkeypatch, kind):
    journal.append(_audit("open"))
    drain = _FakeDrain(monkeypatch, error=RuntimeError("poison"))
    assert drain_once(journal) is DrainOutcome.HELD_BACK
    assert drain_once(journal) is DrainOutcome.EMPTY and journal_drainer.held_back() == 1

    _append(journal, kind)

    assert drain_once(journal) is DrainOutcome.DRAINED
    assert drain.states == ["open", kind]
    assert journal_drainer.held_back() == 0 and journal.entries() == 0


# --- db ----------------------------------------------------------------------


def _rows() -> list:
    with get_connection() as conn:
        return conn.execute("SELECT id, stream_state FROM audit_logs").fetchall()


def test_a_superseded_open_drains_as_one_closed_row(temp_db, journal):
    journal.append(_audit("open"))
    journal.append(_audit("closed"))

    assert drain_once(journal) is DrainOutcome.DRAINED
    assert drain_once(journal) is DrainOutcome.EMPTY

    (row,) = _rows()
    assert row["stream_state"] == "closed"


def test_record_supersedes_a_pending_open_when_its_insert_fails(temp_db, tmp_path, monkeypatch):
    # The open is still pending, the close committed directly, and then the
    # decisions insert failed: the journal takes them instead of refusing.
    journal = audit_journal.open_journal(str(tmp_path / "buf"), 1 << 20, 2)
    try:
        journal.append(_audit("open"))
        audit_id = insert_audit_log(_audit("closed"))

        def unavailable(_rows):
            raise StorageUnavailableError("down", 1)

        monkeypatch.setattr(action_audit, "insert_action_decisions", unavailable)
        decisions = [
            evaluate(ToolCall("call_0", "read", json.dumps({"path": "a"})), _USER, BUILT_IN_POLICY)
        ]

        assert action_audit.record(decisions, _USER, audit_ref=AuditRef(audit_id, _KEY)) == []

        (entry,) = journal.pending()
        assert entry.audit is None and entry.audit_id == audit_id
        assert drain_once(journal) is DrainOutcome.DRAINED and journal.entries() == 0
        (row,) = _rows()
        assert (row["id"], row["stream_state"]) == (audit_id, "closed")
        (decision,) = list_action_decisions(audit_id=audit_id)
        assert decision.write_id == f"{_KEY}:0"
    finally:
        audit_journal.close_journal()
