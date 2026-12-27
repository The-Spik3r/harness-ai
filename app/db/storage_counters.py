"""Process-local storage counters (PRD-018 D16, F8).

Plain in-memory integers behind one lock: reset on restart, per process, no
metrics dependency. They answer "is this a blip, an outage or a backlog" in
`GET /storage/status` and the admin console Storage view without a shell.

This is a leaf module on purpose: it imports nothing from `app`, so
`audit_journal.py` (which must not import `database`) and `database.py` (which
reads the journal) can both count into it without a cycle.

Cardinality is bounded: `op` is a string literal at each call site and `cls` is
the closed `FailureClass` vocabulary (`"<op>:<class>"` keys).

Orchestrator rulings (PRD-018 STORY-012):

- `exhausted` also counts retries *refused* (e.g. `NON_IDEMPOTENT` on
  `OUTCOME_UNKNOWN`): one increment per operation that ends in an infrastructure
  failure, placed just before `breaker.record_failure`, so `exhausted` equals the
  number of recorded failures. There is no separate `refused` map.
- `breaker_opens` counts every transition into `open`, a re-open after a failed
  half-open probe included.
"""

from __future__ import annotations

import os
import socket
import threading
from dataclasses import dataclass, field

_lock = threading.Lock()
_retries: dict[str, int] = {}
_exhausted: dict[str, int] = {}
_breaker_opens = 0
_journal_appended = 0
_journal_drained = 0
_torn_tail_discarded = 0
# Stream and stall counters (PRD-025 Section 10).
_stream_rows_opened = 0
_stream_rows_closed = 0
_stream_rows_swept = 0
_audit_writes_stalled = 0


@dataclass(frozen=True)
class CounterSnapshot:
    """A copy of every counter; plain values, serializes as is."""

    retries: dict[str, int] = field(default_factory=dict)
    exhausted: dict[str, int] = field(default_factory=dict)
    breaker_opens: int = 0
    journal_appended: int = 0
    journal_drained: int = 0
    torn_tail_discarded: int = 0
    stream_rows_opened: int = 0
    stream_rows_closed: int = 0
    stream_rows_swept: int = 0
    audit_writes_stalled: int = 0


def instance_id() -> str:
    """This process as `host:pid`: what `GET /storage/status` reports and a stream
    row's `stream_owner` stores (PRD-025 D2)."""
    return f"{socket.gethostname()}:{os.getpid()}"


def retry(op: str, cls: str) -> None:
    """One retry was scheduled for `op` after a `cls` failure."""
    key = f"{op}:{cls}"
    with _lock:
        _retries[key] = _retries.get(key, 0) + 1


def exhausted(op: str, cls: str) -> None:
    """`op` ended in an infrastructure failure (budget spent or retry refused)."""
    key = f"{op}:{cls}"
    with _lock:
        _exhausted[key] = _exhausted.get(key, 0) + 1


def breaker_opened() -> None:
    global _breaker_opens
    with _lock:
        _breaker_opens += 1


def journal_appended() -> None:
    global _journal_appended
    with _lock:
        _journal_appended += 1


def journal_drained() -> None:
    global _journal_drained
    with _lock:
        _journal_drained += 1


def torn_tail_discarded(count: int) -> None:
    global _torn_tail_discarded
    with _lock:
        _torn_tail_discarded += count


def stream_row_opened() -> None:
    """A stream's row was recorded ahead of the release (PRD-025 D1)."""
    global _stream_rows_opened
    with _lock:
        _stream_rows_opened += 1


def stream_row_closed() -> None:
    """A stream's open row was closed with its final values (PRD-025 D2)."""
    global _stream_rows_closed
    with _lock:
        _stream_rows_closed += 1


def stream_rows_swept(count: int) -> None:
    """`count` stale open rows were marked incomplete (PRD-025 D5)."""
    global _stream_rows_swept
    with _lock:
        _stream_rows_swept += count


def audit_write_stalled() -> None:
    """An audit write passed its deadline (PRD-025 D7)."""
    global _audit_writes_stalled
    with _lock:
        _audit_writes_stalled += 1


def snapshot() -> CounterSnapshot:
    with _lock:
        return CounterSnapshot(
            retries=dict(_retries),
            exhausted=dict(_exhausted),
            breaker_opens=_breaker_opens,
            journal_appended=_journal_appended,
            journal_drained=_journal_drained,
            torn_tail_discarded=_torn_tail_discarded,
            stream_rows_opened=_stream_rows_opened,
            stream_rows_closed=_stream_rows_closed,
            stream_rows_swept=_stream_rows_swept,
            audit_writes_stalled=_audit_writes_stalled,
        )


def _reset() -> None:
    """Zero everything. Tests only (`tests/conftest.py::_fresh_storage_counters`)."""
    global _breaker_opens, _journal_appended, _journal_drained, _torn_tail_discarded
    global _stream_rows_opened, _stream_rows_closed, _stream_rows_swept, _audit_writes_stalled
    with _lock:
        _retries.clear()
        _exhausted.clear()
        _breaker_opens = 0
        _journal_appended = 0
        _journal_drained = 0
        _torn_tail_discarded = 0
        _stream_rows_opened = 0
        _stream_rows_closed = 0
        _stream_rows_swept = 0
        _audit_writes_stalled = 0
