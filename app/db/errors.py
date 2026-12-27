"""The exception surface `app/db/` raises. No consumer imports a driver.

PRD-007 Section 7.2. Before this module existed, `app/services/duplicate_checker.py`
and `scripts/manage_users.py` imported `sqlite3` for the sole purpose of naming a
class in an `except` clause -- so a driver swap would have left those clauses
silently not matching, and an `except` that stops firing does not raise, it lets
the exception through.

Translation from the driver's exceptions to these lives at the `app/db/database.py`
boundary (`_storage_error()`), never here: this module deliberately imports no driver,
so the move to PostgreSQL replaced the driver without changing a type in it.
"""

from typing import Optional


class StorageError(Exception):
    """A storage operation failed.

    Caught by `app/services/duplicate_checker.py`, which degrades the duplicate
    lookup into a `DuplicateCheckError` rather than letting a driver exception
    escape into the query pipeline.

    It is the base of the others on purpose: a caller catching the general failure
    keeps catching the specific ones.
    """


class MissingRelationError(StorageError):
    """A table the statement named does not exist.

    Caught by `app/db/database.py`'s `find_user_by_token_hash()`, and there alone:
    a `users` table that `init_db()` never created folds into the same "no match"
    outcome as an unknown credential, because a caller resolving a credential needs
    a closed door -- 401, not 500 (PRD-005 Section 9).

    Deliberately narrow. A locked, unreadable, or otherwise broken database is a
    `StorageError` and must stay one; widening this type would turn a real storage
    outage into a silent 401.
    """

    def __init__(self, relation: str, message: str) -> None:
        self.relation = relation
        super().__init__(message)


class IntegrityError(StorageError):
    """A constraint was violated -- in this schema, a duplicate `user_id` or a
    duplicate `token_hash` on `insert_user()`.

    Caught by `scripts/manage_users.py`, which reports the failed create as a
    usable CLI error instead of a traceback.

    `constraint` names what failed (`"users.user_id"`, `"users.token_hash"`, or
    the constraint's own name when it has no column here), so a caller *can* tell the
    two duplicates apart -- the capability `insert_user()`'s docstring has always
    claimed its caller needs. The CLI does not branch on it yet: it prints one
    message for both cases, and
    `tests/test_manage_users_cli.py::test_create_user_duplicate_token_hash_is_not_distinguished_from_duplicate_user_id`
    pins that gap deliberately. Closing it is a behavior change and belongs in its
    own story.

    The name matches the driver's *concept*, not its class. Nothing here inherits
    from `psycopg`.
    """

    def __init__(self, constraint: Optional[str], message: str) -> None:
        self.constraint = constraint
        super().__init__(message)


class DatabaseUnreachableError(StorageError):
    """The database did not answer at all (PRD-007 STORY-008).

    Raised only by `app/db/database.py`'s `check_database_reachable()`, which
    `init_db()` calls before it touches the schema -- so this is a boot-time
    failure by construction, and by the time any request is served it has either
    been raised or will not be. Liveness after a successful start is deliberately
    out of MVP scope (PRD Section 4, Section 13).

    A `StorageError` like the rest, although no arm that catches one is running
    when this is raised -- nothing has started yet: the type should not lie
    about what it is: a storage failure.

    `endpoint` is the sanitized `scheme://host[:port]`, never the configured URL:
    that one carries the password, and PRD Section 9 requires the
    credential to be "never logged, never echoed in error messages". The raiser
    has already stripped it, so a caller may print this attribute freely.
    """

    def __init__(self, endpoint: str, message: str) -> None:
        self.endpoint = endpoint
        super().__init__(message)


class DatabaseAuthError(StorageError):
    """The database answered and rejected the credential (PRD-007 STORY-008).

    The distinction from `DatabaseUnreachableError` is the whole point of having
    two types: "cannot reach the endpoint" sends an operator to `DATABASE_URL`
    and the network, "the credential was refused" sends them to
    its user and password. One generic "database error" would send them nowhere.

    `endpoint` carries the same sanitized value, for the same reason. What this
    exception must never carry is the password itself -- naming the *setting* is the
    entire message, and `app/db/database.py` redacts the driver's own text before
    embedding it.
    """

    def __init__(self, endpoint: str, message: str) -> None:
        self.endpoint = endpoint
        super().__init__(message)


class StorageUnavailableError(StorageError):
    """Storage is unavailable right now: refuse and let the caller retry later.

    PRD-018 D7 / Section 6.5. Raised only by `database._unit_of_work()`: the
    circuit breaker is open, or an infrastructure-class failure (not a
    statement failure) left the unit -- its retry budget ran out, or it was
    refused a retry because replaying it could repeat a write. In the second
    case it is raised `from` the original `StorageError` and carries its message.

    A `StorageError` on purpose ("subclass, don't widen", PRD 6.10): every
    existing fail-closed arm (`check_duplicate`, `admit`) keeps working with no
    change, and `MissingRelationError`'s narrow arm never reads an outage as a
    bad credential.

    `retry_after_seconds` is >= 1: the seconds until the breaker's next
    half-open, or 1 when only this operation's own budget ran out (PRD 6.7). The
    message of a budget-exhausted failure may carry driver text; clients are
    shown fixed copy instead (STORY-006), never this string.
    """

    def __init__(self, message: str, retry_after_seconds: int) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


class AuditUnavailableError(StorageError):
    """The audit journal cannot take an entry (PRD-018 D10 / D13, T5).

    Raised only by `app/db/audit_journal.py`: the journal is not open or is
    closed, the append would exceed `AUDIT_BUFFER_MAX_BYTES` (nothing is
    written), the write/flush/fsync failed, or -- at open -- `AUDIT_BUFFER_DIR`
    cannot be created or written. A `StorageError` so the existing fail-closed
    arms see it; the 503 mapping on the ingresses is STORY-010's and the
    headroom refusal is the `AuditHeadroomError` subclass (STORY-011). The
    message never carries journal contents.
    """


class WriteAheadError(AuditUnavailableError):
    """A real-time answer's write-ahead row could not be recorded (PRD-025 D3, F1).

    Raised only by `query_pipeline.run_conversation`, before the first release:
    no content and no reasoning has reached the reader. It covers every
    `StorageError` of that one write, a statement fault included, so each
    ingress answers it as it answers an unrecordable request. The `/v1` stream
    also tells it apart: it alone is followed by `[DONE]`. The message is fixed
    text, never the driver's.
    """


class AuditHeadroomError(AuditUnavailableError):
    """The journal is above its admission headroom: refuse at pipeline entry (PRD-018 D10, 6.8 Bounds).

    Raised only by `audit_journal.check_admission_headroom()`, which
    `query_pipeline.run_conversation` calls before step 2, so nothing has run:
    no row, no upstream call. An `AuditUnavailableError` so every ingress arm
    that refuses an unrecordable request (503) catches it unchanged; the
    subclass exists only so those arms can say "not sent to the model",
    which is true here and not for a step 8 refusal (STORY-011 R2).
    """
