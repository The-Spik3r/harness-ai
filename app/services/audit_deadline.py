"""A deadline on one audit write (PRD-025 D7, 6.6, T7, T8).

`write_with_deadline` runs an audit insert on a dedicated, bounded executor and
waits at most `AUDIT_WRITE_DEADLINE_SECONDS`. On expiry it raises
`AuditWriteStalled`, a `StorageUnavailableError`, so the journal arms of
`audit_logger.log_query` and `action_audit.record` handle it unchanged.

The abandoned call cannot be interrupted: it ends by the database's own limits
and may still commit, which the `write_id` keys make harmless (one row per
key, and a late `open` never overwrites a `closed`). Expiry always wins, even
when the insert finishes before it can be cancelled.

An expiry is not reported to the breaker (OD4): a slow database is not a down
one, and the call reports its own failure when it has one.

With the deadline at `0` the write runs on the caller's thread and nothing is
created. The executor is lazy, as in `pipeline_executor`, and is shut down with
it.
"""

import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor, wait
from typing import Callable, Optional, TypeVar

from app.config import settings
from app.db import storage_counters
from app.db.errors import StorageUnavailableError

logger = logging.getLogger(__name__)

T = TypeVar("T")

_lock = threading.Lock()
_executor: Optional[ThreadPoolExecutor] = None


class AuditWriteStalled(StorageUnavailableError):
    """An audit write passed its deadline and was left running (PRD-025 D7)."""


def write_with_deadline(write: Callable[[], T], *, write_id: str, user_id: str) -> T:
    """Return or raise what `write()` does, or raise `AuditWriteStalled` on expiry."""
    seconds = settings.AUDIT_WRITE_DEADLINE_SECONDS
    if not seconds:
        return write()
    future = _submit(write)
    if future is None:
        return write()
    # `wait`, not `result(timeout)`: a TimeoutError raised by the write itself
    # must not read as an expiry.
    done, _ = wait([future], timeout=seconds)
    if done:
        return future.result()
    if not future.cancel():
        future.add_done_callback(lambda abandoned: _report_abandoned(abandoned, write_id))
    storage_counters.audit_write_stalled()
    logger.warning(
        "audit write stalled past deadline: user_id=%s write_id=%s seconds=%s",
        user_id,
        write_id,
        seconds,
    )
    raise AuditWriteStalled("audit write stalled past its deadline", 1)


def _submit(write: Callable[[], T]) -> "Optional[Future[T]]":
    """Queue `write`, or None when the executor takes no more work.

    Submitted under the lock, so `shutdown()` cannot fall between the
    executor's creation and the submission.
    """
    global _executor
    with _lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(
                max_workers=settings.PIPELINE_MAX_WORKERS,
                thread_name_prefix="audit-write",
            )
        try:
            return _executor.submit(write)
        except RuntimeError:
            # The interpreter is shutting down: the caller writes the row itself.
            return None


def _report_abandoned(future: Future, write_id: str) -> None:
    """Log an abandoned write's failure by class only: its message may carry text."""
    error = future.exception()
    if error is not None:
        logger.warning(
            "abandoned audit write failed: write_id=%s error=%s",
            write_id,
            type(error).__name__,
        )


def shutdown(wait_for_running: bool = False) -> None:
    """Drop the executor if one was ever created. Safe to call more than once.

    Does not wait for a stalled write by default: its caller has already
    journaled it.
    """
    global _executor
    with _lock:
        executor, _executor = _executor, None
    if executor is not None:
        executor.shutdown(wait=wait_for_running, cancel_futures=True)


def _reset_for_tests() -> None:
    """Join every running write, so none outlives its test."""
    shutdown(wait_for_running=True)
