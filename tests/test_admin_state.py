"""The console's gate, asserted rather than reviewed.

Three of STORY-003's properties are invisible in a diff and would fail silently
if they regressed: that every refusal produces the *same* message (a second,
more helpful one would be an oracle), that sign-out clears the record from state
rather than hiding it from the view, and that `load()` reads nothing at all
until the gate has passed (PRD-006 Risk 1 — the read is gated, not just the
render). Each is pinned below.

STORY-004 added the load half, and its properties are invisible in a diff for
the same reason: that every read runs on a worker thread rather than the event
loop, that a read failing part-way leaves the previously loaded record exactly
as it was, and that `loading` is cleared on the failure path too. A `grep` for
`asyncio.to_thread` proves none of these; the tests below drive the handler and
observe the thread each read actually ran on.

STORY-005 added the filter and sort half, whose invisible properties are that
`visible_rows` reads no database at all, that an empty verdict selection means
"no verdict filter" rather than "no rows", and that Reflex tracks all five of
the var's dependencies — its tracker fails by returning *none* of them, which
yields a filter that quietly stops updating.

STORY-006 finished the file, and its three additions are invisible in a diff
for the same reason the others are. The four verdicts are asserted against
constructed `AuditLog`s carried through the console's *own* path — the
projection and `load()` — so a register that stopped deriving a verdict fails
here rather than rendering every row as the empty default, and the fifth case
pins PRD-006 Risk 3: a failure that recorded a model is still **fault**. The
no-leak claim is asserted field by field on a fully seeded row, because a
preview smuggled into a differently named field passes every structural check.
And the two filters are applied to rows that genuinely came from a read, with
the recorded call list asserted unchanged across the filtering — which is what
"filtering never re-reads the database" actually claims.
"""

import asyncio
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

# Repo root, not chat_ui/ — putting the inner package on sys.path[0] shadows
# the namespace package every other test module imports through.
sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

import reflex as rx

from app.config import settings
from app.db.database import SummarySnapshot
from app.db.models import AuditLog
import chat_ui.chat_ui.admin_state as _admin_state_module
from chat_ui.chat_ui.admin_formatting import (
    SHARE_UNDEFINED,
    VERDICT_CLEARED,
    VERDICT_DENIED,
    VERDICT_FAULT,
    VERDICT_HELD,
    VERDICTS,
    format_count,
    format_share,
    to_audit_row,
)
from chat_ui.chat_ui.admin_copy import (
    EMPTY_MATCHES_TEMPLATE,
    FIGURE_BLOCKED_DUPLICATES_LABEL,
    FIGURE_BLOCKED_SUSPICIOUS_LABEL,
    FIGURE_BLOCKED_USAGE_LIMITS_LABEL,
    FIGURE_COMPLETION_LABEL,
    FIGURE_INPUT_TOKENS_LABEL,
    FIGURE_OUTPUT_TOKENS_LABEL,
    FIGURE_PII_QUERIES_LABEL,
    FIGURE_TOP_MODELS_LABEL,
    FIGURE_TOP_PII_LABEL,
    FIGURE_TOP_USERS_LABEL,
    FIGURE_TOTAL_LABEL,
    FIGURE_UNIQUE_USERS_LABEL,
    FILTER_DESCRIPTION_JOIN,
    FILTER_DESCRIPTION_SEARCH_TEMPLATE,
    FILTER_DESCRIPTION_VERDICT_JOIN,
    NEVER_REFRESHED_LABEL,
    RANKED_CUT_TEMPLATE,
    REFRESHED_TEMPLATE,
    REGISTER_SCOPE_TEMPLATE,
    SHARE_TEMPLATE,
    SUMMARY_SCOPE_ALL_TIME,
    SUMMARY_SCOPE_TOKENS,
    VERDICT_DENIED_LABEL,
    VERDICT_HELD_LABEL,
)
from chat_ui.chat_ui.admin_models import AuditRow, SummaryFigure
from chat_ui.chat_ui.admin_state import (
    GATE_REFUSED_MESSAGE,
    RANKED_LIMIT,
    REGISTER_ROW_LIMIT,
    REGISTER_STATE_EMPTY,
    REGISTER_STATE_FAULT,
    REGISTER_STATE_NO_MATCHES,
    REGISTER_STATE_ROWS,
    SUMMARY_STATE_EMPTY,
    SUMMARY_STATE_FAULT,
    SUMMARY_STATE_FIGURES,
    AdminState,
)

CONFIGURED_TOKEN = "correct-horse-battery"


@pytest.fixture
def configured_token(monkeypatch):
    monkeypatch.setattr(settings, "ADMIN_TOKEN", CONFIGURED_TOKEN)
    return CONFIGURED_TOKEN


def _state() -> AdminState:
    return AdminState(_reflex_internal_init=True)


def _authenticate(state: AdminState, token: str):
    """Drives the handler directly, as tests/test_chat_state.py:80-84 does."""
    state.token_input = token
    return type(state).event_handlers["authenticate"].fn(state)


def _sign_out(state: AdminState):
    return type(state).event_handlers["sign_out"].fn(state)


async def _load(state: AdminState):
    return await type(state).event_handlers["load"].fn(state)


def _populate(state: AdminState) -> dict:
    """Fills every declared field with a non-default value, and returns the
    defaults each one must be restored to."""
    state.rows = [AuditRow(audit_id=3180, user_id="a.torres", verdict="denied")]
    state.total_recorded = 3180
    state.blocked_duplicates = 12
    state.blocked_suspicious = 3
    state.unique_users = 7
    state.successful_queries = 3100
    state.pii_detected_queries = 412
    state.top_models = ["gpt-4"]
    state.top_users = ["a.torres"]
    state.top_pii_entities = ["EMAIL_ADDRESS"]
    # PRD-013 STORY-006: three additive figures.
    state.input_tokens = 2140
    state.output_tokens = 312
    state.blocked_usage_limits = 6
    state.last_refreshed = "14:22:07"
    state.loading = True
    state.error = "previous fault"
    return {
        "rows": [],
        "total_recorded": 0,
        "blocked_duplicates": 0,
        "blocked_suspicious": 0,
        "unique_users": 0,
        "successful_queries": 0,
        "pii_detected_queries": 0,
        "top_models": [],
        "top_users": [],
        "top_pii_entities": [],
        "input_tokens": 0,
        "output_tokens": 0,
        "blocked_usage_limits": 0,
        "last_refreshed": "",
        "loading": False,
        "error": "",
    }


# ---------------------------------------------------------------------------
# Structure (AC 1)
# ---------------------------------------------------------------------------


def test_admin_state_is_a_sibling_of_chat_state_not_a_substate():
    """PRD-006 Section 4: "ChatState never reads admin state." Subclassing any
    other state would make the console a child of the chat in one line."""
    assert AdminState.__bases__ == (rx.State,)


def test_gate_fields_exist_with_refusing_defaults():
    state = _state()

    assert state.token_input == ""
    assert state.authenticated is False
    assert state.gate_error == ""
    assert state.rows == []


# ---------------------------------------------------------------------------
# The gate (AC 2, AC 3, AC 5)
# ---------------------------------------------------------------------------


def test_correct_token_authenticates_clears_the_error_and_triggers_the_load(
    configured_token,
):
    state = _state()

    returned = _authenticate(state, configured_token)

    assert state.authenticated is True
    assert state.gate_error == ""
    # The secret does not stay resident once `authenticated` is the credential.
    assert state.token_input == ""
    assert returned.fn.__name__ == "load"


@pytest.mark.parametrize(
    "token",
    [
        "",
        "nope",
        "x" * len(CONFIGURED_TOKEN),
    ],
    ids=["empty", "wrong-length", "wrong-same-length"],
)
def test_every_wrong_token_is_refused(configured_token, token):
    state = _state()

    _authenticate(state, token)

    assert state.authenticated is False
    assert state.gate_error == GATE_REFUSED_MESSAGE
    # A refused gate re-renders empty, never repopulated (STORY-009 AC 3).
    assert state.token_input == ""


def test_the_three_refusals_produce_the_identical_message(configured_token):
    """Asserted as equal to each other, not merely as non-empty: a message that
    differed by failure mode would tell an attacker which half they got right."""
    messages = []
    for token in ("", "nope", "x" * len(configured_token)):
        state = _state()
        _authenticate(state, token)
        messages.append(state.gate_error)

    assert len(set(messages)) == 1, messages


def test_non_ascii_token_of_differing_byte_length_is_refused_without_raising(
    configured_token,
):
    """secrets.compare_digest raises TypeError on non-ASCII str operands, and
    this token comes from a browser field — so both sides are encoded first."""
    state = _state()

    _authenticate(state, "ñ" * 12)  # 24 UTF-8 bytes against 21 configured

    assert state.authenticated is False
    assert state.gate_error == GATE_REFUSED_MESSAGE


def test_blank_configured_token_does_not_open_the_console(monkeypatch):
    """ADMIN_TOKEN is required but "" satisfies it, and compare_digest(b"", b"")
    is True — so emptiness on either side refuses before the comparison."""
    monkeypatch.setattr(settings, "ADMIN_TOKEN", "")
    state = _state()

    _authenticate(state, "")

    assert state.authenticated is False
    assert state.gate_error == GATE_REFUSED_MESSAGE


def test_gate_uses_constant_time_comparison(configured_token, monkeypatch):
    """Mirrors tests/test_admin_auth.py:87-108, which spies the same call on the
    API's gate. Both operands must arrive as bytes."""
    import chat_ui.chat_ui.admin_state as admin_state_mod

    calls = []
    original = admin_state_mod.secrets.compare_digest

    def _tracking_compare_digest(a, b):
        calls.append((a, b))
        return original(a, b)

    monkeypatch.setattr(
        admin_state_mod.secrets, "compare_digest", _tracking_compare_digest
    )

    state = _state()
    _authenticate(state, configured_token)

    assert state.authenticated is True
    assert len(calls) == 1
    assert all(isinstance(operand, bytes) for operand in calls[0])


# ---------------------------------------------------------------------------
# Sign-out (AC 4)
# ---------------------------------------------------------------------------


def test_sign_out_clears_the_token_the_rows_and_the_figures(configured_token):
    state = _state()
    _authenticate(state, configured_token)
    defaults = _populate(state)
    state.token_input = "still typed"

    _sign_out(state)

    assert state.authenticated is False
    assert state.token_input == ""
    assert state.gate_error == ""
    for field, default in defaults.items():
        assert getattr(state, field) == default, field


def test_sign_out_clears_every_declared_var(configured_token):
    """The guarantee has to hold for fields that do not exist yet: STORY-004 and
    STORY-005 add more, and a field cleared nowhere is the one that survives a
    sign-out unnoticed."""
    state = _state()
    _authenticate(state, configured_token)
    _populate(state)

    _sign_out(state)

    for name in AdminState.base_vars:
        value = getattr(state, name)
        assert value in ("", 0, False, None) or value == [], (name, value)


# ---------------------------------------------------------------------------
# The read is gated, not just the view (AC 6, Risk 1)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_load_on_an_unauthenticated_state_reads_nothing():
    """The /admin/stats-reached-directly case. PRD-006 Risk 1: an unauthenticated
    page has no data in state to leak regardless of what renders."""
    state = _state()

    await _load(state)

    assert state.rows == []
    assert state.loading is False
    assert state.error == ""


@pytest.mark.asyncio
async def test_load_is_still_gated_after_sign_out(configured_token):
    state = _state()
    _authenticate(state, configured_token)
    _populate(state)
    _sign_out(state)

    await _load(state)

    assert state.authenticated is False
    assert state.rows == []


# ---------------------------------------------------------------------------
# Read-only by construction (PRD-006 Section 9)
# ---------------------------------------------------------------------------


def test_admin_state_has_no_write_path_to_the_audit_log():
    """"insert_audit_log is not imported, and there is no write path from any
    admin page." Asserted against the module's namespace, not its source text."""
    import chat_ui.chat_ui.admin_state as admin_state_mod

    assert not hasattr(admin_state_mod, "insert_audit_log")


def test_admin_console_has_no_path_to_the_usage_counters():
    """PRD-013 (STORY-016): the Usage table reads `usage_daily` and resolves
    limits with `limits_for`, but neither console module may reach a counter
    write -- `usage_limits` holds `admit`/`charge`, `database` holds
    `admit_usage`/`charge_usage`, and both are imported from by name only."""
    import chat_ui.chat_ui.admin_formatting as admin_formatting_mod
    import chat_ui.chat_ui.admin_state as admin_state_mod

    for module in (admin_state_mod, admin_formatting_mod):
        for name in ("admit_usage", "charge_usage", "admit", "charge", "usage_limits"):
            assert not hasattr(module, name), (module.__name__, name)


# ---------------------------------------------------------------------------
# The load path (STORY-004)
# ---------------------------------------------------------------------------

_ORIGINAL_READS = _admin_state_module._READS


@pytest.fixture(autouse=True)
def _no_usage_read(monkeypatch):
    """PRD-013 (STORY-016): `load()` makes a second, separate read for the Usage
    table. Every load test in this file is about the register and the summary,
    so the usage read is stubbed empty by default -- the fakes that replace only
    `summary_snapshot` would otherwise reach the database for it. `_Reads.install`
    overrides this with its own recorder; `tests/test_usage_view.py` tests the
    usage read itself."""
    monkeypatch.setattr(_admin_state_module, "usage_snapshot", lambda: [])


@pytest.fixture(autouse=True)
def _no_actions_read(monkeypatch):
    """PRD-016 (STORY-019): `load()` makes a third, separate read for the Actions
    view. These tests are about the register and the summary, so the two action
    reads are stubbed empty -- a fixture only, no assertion changed. The Actions
    reads are tested in `tests/test_actions_view.py`."""
    monkeypatch.setattr(
        _admin_state_module, "list_action_decisions", lambda **_kwargs: []
    )
    monkeypatch.setattr(
        _admin_state_module,
        "count_action_decisions",
        lambda: {"allow": 0, "flag": 0, "deny": 0},
    )

_READ_RETURNS = {
    "list_audit_logs": None,  # filled per test with _logs()
    "count_audit_logs": 3180,
    "count_blocked_duplicates": 12,
    "count_blocked_suspicious": 3,
    "count_unique_users": 7,
    "count_successful_queries": 3100,
    "count_pii_detected_queries": 412,
    "top_models": ["gpt-4", "claude"],
    "top_users": ["a.torres"],
    "top_pii_entities": ["EMAIL_ADDRESS"],
    # PRD-013 STORY-006: three additive reads. Non-zero, so a figure `load()`
    # failed to commit would still read as its default.
    "sum_input_tokens": 2140,
    "sum_output_tokens": 312,
    "count_blocked_usage_limits": 6,
}


def _logs() -> list[AuditLog]:
    """Three rows, newest first, of three different verdicts. Both previews are
    populated deliberately: Risk 2 is only tested if there is something to leak."""
    return [
        AuditLog(
            id=3,
            timestamp="2026-08-28T14:00:00+00:00",
            user_id="a.torres",
            prompt_hash="h3",
            prompt_preview="SENTINEL PROMPT TEXT",
            response_preview="SENTINEL RESPONSE TEXT",
            model_used="gpt-4",
            tokens_used=10,
            success=True,
        ),
        AuditLog(
            id=2,
            timestamp="2026-08-28T13:00:00+00:00",
            user_id="b.singh",
            prompt_hash="h2",
            was_duplicate_blocked=True,
            success=True,
        ),
        AuditLog(
            id=1,
            timestamp="2026-08-28T12:00:00+00:00",
            user_id="c.diaz",
            prompt_hash="h1",
            success=False,
            error_message="boom",
        ),
    ]


class _Reads:
    """Replaces `_READS` with stubs that record what ran, and on which thread.

    The thread is the point. AC 1 says "never on the event loop", and no static
    check can show that — only the ident recorded inside the call can.

    Since STORY-012 the stubs are not awaited by `load()` directly: `load()`
    makes one call to `summary_snapshot()`, so this also installs a fake
    `summary_snapshot` that stands in for the database. The fake is what keeps
    every assertion in this file meaning what it meant — it walks `_READS` and
    genuinely calls each stub, in the worker thread `load()` offloaded it to, so
    `calls`, `threads` and `kwargs` are still records of reads that happened
    rather than numbers the fake invents.
    """

    def __init__(
        self, monkeypatch, failing=None, on_call=None, *, logs=None, usage=None
    ):
        self._monkeypatch = monkeypatch
        self.failing = failing
        self.on_call = on_call
        # PRD-013 (STORY-016): what the Usage read returns. `load()` now makes
        # a second, separate read; stubbing it here keeps every load test in
        # this file off the database, and leaves `calls` a record of the
        # summary reads alone, as every assertion on it expects.
        self.usage = [] if usage is None else list(usage)
        self.usage_calls = 0
        # Keyword-only, defaulting to `_logs()` — STORY-006 needs `load()` to
        # return its own five constructed rows, and every earlier call site
        # passes nothing and takes the identical path.
        self.logs = logs
        self.calls = []
        self.threads = []
        self.kwargs = {}

    def install(self):
        import chat_ui.chat_ui.admin_state as admin_state_mod

        returns = dict(_READ_RETURNS)
        returns["list_audit_logs"] = _logs() if self.logs is None else list(self.logs)
        # Built from the pristine table, never from `admin_state_mod._READS`: a
        # test that installs twice (fail, then recover) would otherwise wrap its
        # own stubs and lose the real function names the returns are keyed by.
        stubbed = tuple(
            (field, label, self._stub(field, fn.__name__, returns), kwargs)
            for field, label, fn, kwargs in _ORIGINAL_READS
        )
        self._monkeypatch.setattr(admin_state_mod, "_READS", stubbed)
        self._monkeypatch.setattr(
            admin_state_mod, "summary_snapshot", self._snapshot
        )
        self._monkeypatch.setattr(admin_state_mod, "usage_snapshot", self._usage)
        return self

    def _usage(self):
        self.usage_calls += 1
        return list(self.usage)

    def _snapshot(self, row_limit, ranked_limit):
        """The database, as `load()` now reaches it: one call, ten figures.

        Reads the *installed* `_READS` — the stubbed table — and calls each
        entry's function, so the third slot is exercised rather than decorative
        and a test that replaces one read still replaces it.

        The limits are threaded through from the arguments `load()` actually
        passed, not copied from the table's literals: that is what leaves
        `assert reads.kwargs["rows"] == {"limit": 100}` with teeth, since a
        `load()` that stopped forwarding REGISTER_ROW_LIMIT would show up here.

        It stops at the first stub that raises, and records that field and every
        field after it as failed. Stopping is not decoration — it is what the
        sequential loop did, and it is why `len(failing.calls) == 8` remains a
        statement about how far the read got rather than a number this fake
        chose. The real `summary_snapshot()` fails the same shape: one broken
        column, or a dead statement, arrives as entries in `errors` keyed by
        these same field names.
        """
        import chat_ui.chat_ui.admin_state as admin_state_mod

        limits = {
            "rows": {"limit": row_limit},
            "top_models": {"limit": ranked_limit},
            "top_users": {"limit": ranked_limit},
            "top_pii_entities": {"limit": ranked_limit},
        }
        figures = {}
        errors = {}
        failed = False
        for field, _label, read, _kwargs in admin_state_mod._READS:
            if failed:
                errors[field] = RuntimeError("not read: the batch already failed")
                continue
            try:
                figures[field] = read(**limits.get(field, {}))
            except Exception as exc:  # noqa: BLE001 — attribution is the point
                errors[field] = exc
                failed = True
        # PRD-022 STORY-015: `SUMMARY_FIGURES` is 16 and the snapshot must
        # partition it; the three `/stats`-only figures are not in `_READS`.
        for extra in ("fallback_answers", "failed_attempts", "answers_by_provider"):
            figures[extra] = 0
        return SummarySnapshot(figures=figures, errors=errors)

    def _stub(self, field, name, returns):
        def stub(**kwargs):
            self.calls.append(field)
            self.threads.append(threading.get_ident())
            self.kwargs[field] = kwargs
            if self.on_call is not None:
                self.on_call()
            if self.failing == field:
                raise RuntimeError("db is on fire")
            return returns[name]

        return stub


def _loaded_record(state: AdminState) -> dict:
    """Every field `load()` writes, as a comparable snapshot."""
    return {
        "rows": list(state.rows),
        "total_recorded": state.total_recorded,
        "blocked_duplicates": state.blocked_duplicates,
        "blocked_suspicious": state.blocked_suspicious,
        "unique_users": state.unique_users,
        "successful_queries": state.successful_queries,
        "pii_detected_queries": state.pii_detected_queries,
        "top_models": list(state.top_models),
        "top_users": list(state.top_users),
        "top_pii_entities": list(state.top_pii_entities),
        # PRD-013 STORY-006: three additive figures.
        "input_tokens": state.input_tokens,
        "output_tokens": state.output_tokens,
        "blocked_usage_limits": state.blocked_usage_limits,
        "last_refreshed": state.last_refreshed,
    }


@pytest.mark.asyncio
async def test_a_flag_row_renders_cleared_with_its_role_and_action(
    configured_token, monkeypatch
):
    """PRD-011 D6 (STORY-010 AC 4): a flag row reaches the Register as
    **cleared**, carrying its role and action; a block row stays **denied**.
    The blocked-suspicious figure is the database's own count, not something
    the state recomputes from the rows."""
    state = _state()
    _authenticate(state, configured_token)
    logs = [
        AuditLog(
            id=2,
            timestamp="2026-09-23T11:00:00+00:00",
            user_id="a.torres",
            prompt_hash="hf",
            suspicious_pattern="ignore previous instructions",
            success=True,
            pattern_role="tool",
            pattern_action="flag",
        ),
        AuditLog(
            id=1,
            timestamp="2026-09-23T10:00:00+00:00",
            user_id="a.torres",
            prompt_hash="hb",
            suspicious_pattern="ignore previous instructions",
            success=True,
            pattern_role="user",
            pattern_action="block",
        ),
    ]
    _Reads(monkeypatch, logs=logs).install()

    await _load(state)

    assert [
        (row.verdict, row.pattern_role, row.pattern_action) for row in state.rows
    ] == [("cleared", "tool", "flag"), ("denied", "user", "block")]
    assert state.blocked_suspicious == _READ_RETURNS["count_blocked_suspicious"]


def test_the_read_table_names_all_ten_database_functions():
    """AC 1 as a structural claim: ten distinct functions, ten distinct fields,
    each field an actual var on the state — a typo would otherwise create a new
    attribute at commit time and lose the read in silence."""
    import chat_ui.chat_ui.admin_state as admin_state_mod

    reads = admin_state_mod._READS
    # PRD-013 STORY-006: ten reads became thirteen.
    assert len(reads) == 13
    assert len({field for field, _, _, _ in reads}) == 13
    assert len({fn for _, _, fn, _ in reads}) == 13
    assert {fn.__name__ for _, _, fn, _ in reads} == {
        "list_audit_logs",
        "count_audit_logs",
        "count_blocked_duplicates",
        "count_blocked_suspicious",
        "count_unique_users",
        "count_successful_queries",
        "count_pii_detected_queries",
        "top_models",
        "top_users",
        "top_pii_entities",
        # PRD-013 STORY-006.
        "sum_input_tokens",
        "sum_output_tokens",
        "count_blocked_usage_limits",
    }
    for field, _, _, _ in reads:
        assert field in AdminState.base_vars, field


@pytest.mark.asyncio
async def test_load_runs_all_ten_reads_off_the_event_loop(
    configured_token, monkeypatch
):
    """AC 1. The assertion that matters is the thread ident: a read left on the
    loop would record the caller's own ident here."""
    state = _state()
    _authenticate(state, configured_token)
    reads = _Reads(monkeypatch).install()

    await _load(state)

    assert len(reads.calls) == 13  # PRD-013 STORY-006: ten reads became thirteen.
    assert threading.get_ident() not in reads.threads
    # The register's window is the cap PRD-006 Section 4 fixes, passed as the
    # keyword argument AC 1 names.
    assert reads.kwargs["rows"] == {"limit": 100}


@pytest.mark.asyncio
async def test_load_builds_audit_rows_newest_first_with_the_true_total(
    configured_token, monkeypatch
):
    """AC 2. Order is asserted as *preserved*: `list_audit_logs` already returns
    newest-first, and a sort here would fight STORY-005's computed var."""
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch).install()

    await _load(state)

    assert all(isinstance(row, AuditRow) for row in state.rows)
    assert [row.audit_id for row in state.rows] == [3, 2, 1]
    # Built through to_audit_row, not constructed inline: the verdict and the
    # relative time only exist if the projection ran.
    assert [row.verdict for row in state.rows] == ["cleared", "held", "fault"]
    assert state.rows[0].timestamp_relative != ""
    assert state.total_recorded == 3180
    assert state.blocked_duplicates == 12
    assert state.blocked_suspicious == 3
    assert state.unique_users == 7
    assert state.successful_queries == 3100
    assert state.pii_detected_queries == 412
    assert state.top_models == ["gpt-4", "claude"]
    assert state.top_users == ["a.torres"]
    assert state.top_pii_entities == ["EMAIL_ADDRESS"]


@pytest.mark.asyncio
async def test_neither_preview_survives_the_read(configured_token, monkeypatch):
    """PRD-006 Risk 2, held across the new read path rather than only at the
    model: the console reads a wider row than it renders, and this is the point
    where the two preview columns would enter state if the projection were
    bypassed."""
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch).install()

    await _load(state)

    assert "SENTINEL" not in repr(state.rows)
    for row in state.rows:
        assert not hasattr(row, "prompt_preview")
        assert not hasattr(row, "response_preview")


@pytest.mark.asyncio
async def test_loading_is_true_for_the_duration_and_false_after(
    configured_token, monkeypatch
):
    """AC 3. Observed from inside the reads themselves — checking it only after
    the fact cannot distinguish "set and cleared" from "never set"."""
    state = _state()
    _authenticate(state, configured_token)
    seen = []
    _Reads(monkeypatch, on_call=lambda: seen.append(state.loading)).install()

    await _load(state)

    assert len(seen) == 13  # PRD-013 STORY-006: ten reads became thirteen.
    assert all(seen), seen
    assert state.loading is False


@pytest.mark.asyncio
async def test_load_stamps_the_time_of_the_read(configured_token, monkeypatch):
    """AC 5."""
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch).install()

    await _load(state)

    assert state.last_refreshed.endswith(" UTC")
    assert state.error == ""


@pytest.mark.asyncio
async def test_a_failed_read_names_it_and_leaves_the_record_untouched(
    configured_token, monkeypatch
):
    """AC 4, and the reason results are collected into locals: the eighth of ten
    reads fails, and not one of the seven that already returned is committed."""
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch).install()
    await _load(state)
    before = _loaded_record(state)

    failing = _Reads(monkeypatch, failing="top_models").install()
    await _load(state)

    assert len(failing.calls) == 8
    assert "the model ranking" in state.error
    assert _loaded_record(state) == before
    assert state.loading is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failing,label",
    [("rows", "the audit rows"), ("top_pii_entities", "the PII entity ranking")],
    ids=["first-read", "last-read"],
)
async def test_every_read_position_faults_the_same_way(
    configured_token, monkeypatch, failing, label
):
    """AC 4 at both ends of the table: the first read failing must not leave a
    half-written state either, and the last one must not slip past the arm."""
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch, failing=failing).install()

    await _load(state)

    assert label in state.error
    assert state.rows == []
    assert state.last_refreshed == ""
    assert state.loading is False


@pytest.mark.asyncio
async def test_a_recovered_read_clears_the_fault(configured_token, monkeypatch):
    """The state STORY-017's retry depends on: a fault panel that never cleared
    would outlive the failure that caused it."""
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch, failing="rows").install()
    await _load(state)
    assert state.error

    _Reads(monkeypatch).install()
    await _load(state)

    assert state.error == ""
    assert len(state.rows) == 3
    assert state.last_refreshed.endswith(" UTC")


# --- The batched read (STORY-012) ----------------------------------------
# `load()` no longer awaits ten reads; it awaits one `summary_snapshot()` that
# returns all ten figures, plus a per-figure `errors` map. The tests above pin
# the behaviour that must not change. These four pin what changed: that it is
# genuinely one call, and that the attribution the batch carries in place of ten
# separate exceptions still reaches the fault panel with the right label on it.


def _snapshot_values(logs=None) -> dict:
    """The ten figures as `summary_snapshot()` would return them, keyed by field.

    Built from `_ORIGINAL_READS` and `_READ_RETURNS` — the same values the stub
    table serves — so a figure renamed in one place cannot quietly disagree here.
    """
    returns = dict(_READ_RETURNS)
    returns["list_audit_logs"] = _logs() if logs is None else list(logs)
    return {field: returns[fn.__name__] for field, _, fn, _ in _ORIGINAL_READS}


def _label_for(field: str) -> str:
    """The `READ_LABEL_*` copy for one figure, read from the table rather than
    retyped: the point of admin_copy is that a reworded label is one edit."""
    return next(label for name, label, _, _ in _ORIGINAL_READS if name == field)


def _fixed_snapshot(monkeypatch, figures, errors):
    """Installs a `summary_snapshot()` that returns exactly this partition, and
    records the limits it was handed."""
    calls = []

    def fake(row_limit, ranked_limit):
        calls.append((row_limit, ranked_limit))
        # PRD-022 STORY-015: the snapshot must partition all 16 figures; the
        # three `/stats`-only ones are filled here, the console never reads them.
        full = dict(figures)
        for extra in ("fallback_answers", "failed_attempts", "answers_by_provider"):
            if extra not in errors:
                full.setdefault(extra, 0)
        return SummarySnapshot(figures=full, errors=dict(errors))

    monkeypatch.setattr(_admin_state_module, "summary_snapshot", fake)
    return calls


@pytest.mark.asyncio
async def test_the_ten_figures_arrive_in_one_round_trip(configured_token, monkeypatch):
    """AC 1, counted rather than asserted in prose — the same way
    `tests/test_db.py::test_summary_snapshot_issues_one_round_trip` counts it.

    The limits are checked here too: `load()` owns the cap the register states
    and the "top 5" the sheet states, and a `load()` that dropped them would
    leave the copy claiming a cut nothing enforces.
    """
    state = _state()
    _authenticate(state, configured_token)
    calls = _fixed_snapshot(monkeypatch, _snapshot_values(), {})

    await _load(state)

    assert calls == [(REGISTER_ROW_LIMIT, RANKED_LIMIT)]
    assert [row.audit_id for row in state.rows] == [3, 2, 1]
    assert state.total_recorded == 3180
    assert state.top_pii_entities == ["EMAIL_ADDRESS"]
    assert state.error == ""


@pytest.mark.asyncio
async def test_a_figure_that_failed_to_decode_is_named_by_its_own_label(
    configured_token, monkeypatch
):
    """PRD-007 Risk 6, at the layer only batching can reach.

    Nine figures arrived and one did not — the shape a single statement produces
    when one column fails to decode, which no ten-sequential-reads test could
    express. The fault must still name *that* figure. The record staying whole is
    PRD-006 STORY-004's guarantee, unchanged: what an admin was looking at is
    still there under the panel.
    """
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch).install()
    await _load(state)
    before = _loaded_record(state)

    figures = _snapshot_values()
    figures.pop("top_users")
    _fixed_snapshot(
        monkeypatch, figures, {"top_users": ValueError("top_users is not a list")}
    )
    await _load(state)

    assert _label_for("top_users") in state.error
    assert "top_users is not a list" in state.error
    assert _loaded_record(state) == before
    assert state.loading is False


@pytest.mark.asyncio
async def test_the_first_failing_figure_in_read_order_names_the_fault(
    configured_token, monkeypatch
):
    """One statement can report several broken figures at once, where ten
    sequential reads always stopped at the first. Which one gets named is
    therefore a choice, and it is `_READS`' order — not the decode order the
    errors dict happens to carry, which is why the two are seeded here in the
    opposite order to the table.
    """
    state = _state()
    _authenticate(state, configured_token)
    figures = _snapshot_values()
    figures.pop("total_recorded")
    figures.pop("top_models")
    _fixed_snapshot(
        monkeypatch,
        figures,
        {
            "top_models": RuntimeError("eighth"),
            "total_recorded": RuntimeError("second"),
        },
    )

    await _load(state)

    assert _label_for("total_recorded") in state.error
    assert _label_for("top_models") not in state.error
    assert state.rows == []
    assert state.last_refreshed == ""
    assert state.loading is False


_NEW_FIGURES = ("input_tokens", "output_tokens", "blocked_usage_limits")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra", ("fallback_answers", "failed_attempts", "answers_by_provider")
)
async def test_an_error_on_a_stats_only_figure_does_not_fail_the_console(
    configured_token, monkeypatch, extra
):
    """PRD-022 STORY-015: the three `/stats`-only figures are not console state,
    so an error recorded against one does not fault the load, and `load()`
    commits only `_READS`' figures (no `setattr` of an undefined var)."""
    state = _state()
    _authenticate(state, configured_token)
    _fixed_snapshot(monkeypatch, _snapshot_values(), {extra: ValueError("boom")})

    await _load(state)

    assert state.error == ""
    assert state.total_recorded == 3180
    assert not hasattr(state, extra)


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", _NEW_FIGURES)
async def test_a_failed_new_figure_is_named_and_the_sheet_stays_standing(
    configured_token, monkeypatch, failing
):
    """STORY-015 AC 5: a failure of one of PRD-013's three reads names *that*
    figure, and the rest of the sheet stays rendered.

    "Rendered" is the console's standing contract rather than a partial commit:
    nothing is written, so the last good record stays on screen under a fault
    that names the figure (`FAULT_MESSAGE_TEMPLATE`, "Nothing on screen has
    changed"), and the summary's fault arm renders the sheet, not a panel.
    """
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch).install()
    await _load(state)
    before = _loaded_record(state)
    labels_before = [figure.label for figure in _figures(state)]
    values_before = [figure.value for figure in _figures(state)]

    figures = _snapshot_values()
    figures.pop(failing)
    _fixed_snapshot(monkeypatch, figures, {failing: ValueError(f"{failing} broke")})
    await _load(state)

    assert _label_for(failing) in state.error
    for other, label, _fn, _kwargs in _ORIGINAL_READS:
        if other != failing:
            assert label not in state.error, other
    assert _loaded_record(state) == before
    assert state.summary_state == SUMMARY_STATE_FAULT
    assert [figure.label for figure in _figures(state)] == labels_before
    assert [figure.value for figure in _figures(state)] == values_before
    assert len(labels_before) == 12
    assert state.loading is False


@pytest.mark.asyncio
async def test_a_batched_read_that_raises_outright_still_names_a_read(
    configured_token, monkeypatch
):
    """The arm with no partition to walk: the call itself failed, so there are no
    columns and no per-figure errors to attribute anything to. A fault panel
    naming nothing is the blank page Risk 6 forbids, so the first read's label
    stands — what a total outage read as before, when the rows were the first of
    ten sequential reads to fail.
    """

    def fake(row_limit, ranked_limit):
        raise RuntimeError("the endpoint is unreachable")

    state = _state()
    _authenticate(state, configured_token)
    monkeypatch.setattr(_admin_state_module, "summary_snapshot", fake)

    await _load(state)

    assert _label_for("rows") in state.error
    assert "the endpoint is unreachable" in state.error
    assert state.rows == []
    assert state.last_refreshed == ""
    assert state.loading is False


# --- The refreshed stamp (STORY-017) -------------------------------------
# The line the Refresh control produces. Asserted against the constants, never
# against a retyped literal: the point of the copy module is that a reworded
# stamp is one edit, and a test carrying its own copy of the words would make it
# two.


def test_the_stamp_states_that_nothing_has_been_read_yet(configured_token):
    """A blank slot beside the control reads as a broken control. Before the
    first read the line says so instead."""
    state = _state()

    assert state.last_refreshed == ""
    assert state.refreshed_stamp == NEVER_REFRESHED_LABEL


def test_the_stamp_carries_the_time_of_the_read(configured_token):
    """AC 1: the control says Refresh and the line says Refreshed — one verb,
    and the same word in both, which is why both read from admin_copy."""
    state = _state()
    state.last_refreshed = "2026-08-31 14:22:07 UTC"

    assert state.refreshed_stamp == REFRESHED_TEMPLATE.format(
        time="2026-08-31 14:22:07 UTC"
    )
    assert "2026-08-31 14:22:07 UTC" in state.refreshed_stamp


def test_the_stamp_is_computed_so_a_sign_out_clears_it(configured_token):
    """`sign_out()` is `reset()`, which restores declared vars. A declared stamp
    would survive as the time of a read whose rows have just been cleared; a
    computed one reads the cleared `last_refreshed` and states the truth."""
    state = _state()
    _authenticate(state, configured_token)
    state.last_refreshed = "2026-08-31 14:22:07 UTC"
    assert state.refreshed_stamp != NEVER_REFRESHED_LABEL

    _sign_out(state)

    assert state.refreshed_stamp == NEVER_REFRESHED_LABEL
    # The mechanism, stated: it is not a declared var, so there is nothing for
    # reset() to restore and nothing to survive the sign-out.
    assert "refreshed_stamp" not in AdminState.base_vars
    assert "refreshed_stamp" in AdminState.computed_vars


@pytest.mark.asyncio
async def test_a_failed_read_does_not_advance_the_stamp(
    configured_token, monkeypatch
):
    """AC 3: the fault panel promises "Nothing on screen has changed", and a
    stamp that advanced on a read that never landed would break that promise on
    the one line whose whole job is to say how fresh the record is."""
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch).install()
    await _load(state)
    stamped = state.refreshed_stamp

    _Reads(monkeypatch, failing="top_users").install()
    await _load(state)

    assert state.error
    assert state.refreshed_stamp == stamped


@pytest.mark.asyncio
async def test_the_retry_clears_the_fault_and_advances_the_stamp(
    configured_token, monkeypatch
):
    """AC 4 at the state layer: the panel's retry is `load()`, and a successful
    one must both clear the panel and move the line the panel stands over.

    The clock is patched so "advanced" is an assertion rather than a race — two
    reads inside the same second would otherwise stamp identically and pass this
    test for the wrong reason.
    """
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch).install()

    # Three reads, three clock values: the good one, the one that raises (which
    # reads the clock before it fails, and must not stamp with it), the retry.
    clock = iter(
        [
            datetime(2026, 8, 31, 14, 22, 7, tzinfo=timezone.utc),
            datetime(2026, 8, 31, 14, 25, 0, tzinfo=timezone.utc),
            datetime(2026, 8, 31, 14, 31, 40, tzinfo=timezone.utc),
        ]
    )

    class _Clock:
        @staticmethod
        def now(tz=None):
            return next(clock)

    monkeypatch.setattr(_admin_state_module, "datetime", _Clock)

    await _load(state)
    first = state.refreshed_stamp
    assert state.error == ""

    _Reads(monkeypatch, failing="rows").install()
    await _load(state)
    assert state.error
    assert state.refreshed_stamp == first

    # The retry: the same handler the panel's control is bound to.
    _Reads(monkeypatch).install()
    await _load(state)

    assert state.error == ""
    assert len(state.rows) == 3
    assert state.refreshed_stamp != first
    assert "14:31:40" in state.refreshed_stamp


@pytest.mark.asyncio
async def test_a_second_concurrent_load_is_refused_by_the_loading_guard(
    configured_token, monkeypatch
):
    """Two loads in flight would race each other's commit and could publish the
    older of two results."""
    state = _state()
    _authenticate(state, configured_token)
    reads = _Reads(monkeypatch).install()

    await asyncio.gather(_load(state), _load(state))

    assert len(reads.calls) == 13  # PRD-013 STORY-006: ten reads became thirteen.
    assert state.loading is False


@pytest.mark.asyncio
async def test_an_unauthenticated_load_calls_none_of_the_ten(monkeypatch):
    """STORY-004 AC 6, strengthened past STORY-003's version: not merely "rows
    stay empty" but "no read function was entered at all".

    Also STORY-006 AC 5 — the `/admin/stats`-reached-without-a-session case, and
    PRD-006 Risk 1's load-bearing half. Both of that AC's halves are stated here
    together: the register is empty *because* nothing was read, not because a
    read returned nothing.
    """
    state = _state()
    reads = _Reads(monkeypatch).install()

    await _load(state)

    assert reads.calls == []
    assert state.rows == []
    assert state.loading is False
    assert state.error == ""
    assert state.last_refreshed == ""


# ---------------------------------------------------------------------------
# STORY-005: the filter and sort vars over the loaded rows
#
# Three of this story's properties are invisible in a diff and would fail
# silently if they regressed. That `visible_rows` performs no database read — a
# var that grew an await would still look correct in review. That an empty
# verdict selection means "no verdict filter" rather than "no rows" — the
# inverted reading empties the register on page load and reads as "nothing
# recorded", the exact misreading PRD-006 Section 4 forbids. And that Reflex
# actually tracks all five dependencies — its tracker's failure mode is a
# console.warn and an EMPTY dependency set, which yields a filter that computes
# once and then never updates again.
#
# STORY-006's block, at the foot of this file, closes the pair these tests
# leave open: the rows filtered here are built by hand, and the no-read claim is
# proved against raising stubs, so neither states the two together.
# ---------------------------------------------------------------------------

# The ten reads under the names they carry in `admin_state`'s own namespace —
# the three rankings are imported aliased, so this is not `_READ_RETURNS`' key
# set. Used to prove a negative: that none of them is reachable from the var.
_READ_ATTRIBUTES = (
    # The batched read `load()` actually calls, first: a stub table alone would
    # no longer stop a read from reaching the database.
    "summary_snapshot",
    "list_audit_logs",
    "count_audit_logs",
    "count_blocked_duplicates",
    "count_blocked_suspicious",
    "count_unique_users",
    "count_successful_queries",
    "count_pii_detected_queries",
    "read_top_models",
    "read_top_users",
    "read_top_pii_entities",
)


def _call(state: AdminState, handler: str, *args):
    return type(state).event_handlers[handler].fn(state, *args)


# Newest first — the order `list_audit_logs` returns. All four verdicts present,
# and `a.torres` appears in three casings so the case-fold is exercised.
_FILTER_ROWS = [
    AuditRow(audit_id=130, user_id="m.silva", verdict="cleared", model_used="gpt-4"),
    AuditRow(audit_id=129, user_id="a.torres", verdict="fault", model_used="claude-3"),
    AuditRow(audit_id=128, user_id="j.rios", verdict="held", model_used="gpt-4"),
    AuditRow(audit_id=127, user_id="a.torres", verdict="denied", model_used="GPT-4"),
    AuditRow(audit_id=126, user_id="A.Torres", verdict="cleared", model_used="gpt-4"),
]


def _loaded(configured_token) -> AdminState:
    state = _state()
    _authenticate(state, configured_token)
    state.rows = list(_FILTER_ROWS)
    return state


def _visible(state: AdminState) -> list[int]:
    return [row.audit_id for row in state.visible_rows]


def test_an_open_row_passes_no_verdict_chip(configured_token):
    """PRD-025 STORY-012 (F8): shown with no chip selected, hidden under any."""
    state = _loaded(configured_token)
    state.rows = [AuditRow(audit_id=131, user_id="m.silva", verdict="open")]

    assert _visible(state) == [131]
    for verdict in ("cleared", "held", "denied", "fault"):
        state.selected_verdicts = [verdict]
        assert _visible(state) == [], verdict


def test_the_filter_and_sort_state_is_four_plain_vars(configured_token):
    """AC 1. Plain base vars, not computed ones — the controls write them."""
    state = _loaded(configured_token)

    for name in ("selected_verdicts", "search", "sort_key", "sort_descending"):
        assert name in AdminState.base_vars, name
    assert state.selected_verdicts == []
    assert state.search == ""
    assert state.sort_key == ""
    assert state.sort_descending is False


def test_visible_rows_is_a_computed_var_over_the_rows_and_the_filter_state():
    """AC 2, first half. A base var here would mean the register renders a
    snapshot that some handler has to remember to refresh."""
    assert "visible_rows" in AdminState.computed_vars
    assert "visible_rows" not in AdminState.base_vars


def test_visible_rows_tracks_all_five_of_its_dependencies():
    """The silent failure this story is most exposed to.

    `ComputedVar._deps` catches every exception out of Reflex's dependency
    tracker, warns, and returns NO dependencies — leaving a var that computes
    correctly once and then never updates. Nothing in a diff shows it, and the
    filter simply appears not to work. The tracker only sees attributes loaded
    from `self` in the getter's own body, so this test is what pins the rule
    that `visible_rows` reads its five vars itself rather than letting
    `filter_rows` / `sort_rows` reach for them.
    """
    tracked = AdminState.computed_vars["visible_rows"]._deps(objclass=AdminState)[
        AdminState.get_full_name()
    ]

    for name in ("rows", "selected_verdicts", "search", "sort_key", "sort_descending"):
        assert name in tracked, (name, tracked)


def test_evaluating_visible_rows_performs_no_database_read(
    configured_token, monkeypatch
):
    """AC 2, second half — PRD-006 Section 6: "filtering never re-reads the
    database".

    Every one of the ten reads is replaced with a raising stub, then the var is
    evaluated across the filter and sort space. Reading the source proves
    nothing here; entering the var with no reachable read does.
    """

    def boom(*args, **kwargs):
        raise AssertionError("visible_rows performed a database read")

    for name in _READ_ATTRIBUTES:
        monkeypatch.setattr(_admin_state_module, name, boom)
    monkeypatch.setattr(
        _admin_state_module,
        "_READS",
        tuple(
            (field, label, boom, kwargs)
            for field, label, _fn, kwargs in _ORIGINAL_READS
        ),
    )

    state = _loaded(configured_token)
    for verdicts in ([], ["denied"], ["cleared", "fault"]):
        # PRD-013 (STORY-015): a pasted conversation key and an ingress too.
        for text in ("", "127", "a.torres", "zzz", "ab" * 32, "v1"):
            for key in ("", "timestamp", "user", "verdict", "unrecognised"):
                for descending in (False, True):
                    state.selected_verdicts = verdicts
                    state.search = text
                    state.sort_key = key
                    state.sort_descending = descending
                    assert isinstance(state.visible_rows, list)
                    assert isinstance(state.filters_active, bool)


def test_an_empty_verdict_selection_passes_every_row(configured_token):
    """AC 6. `row.verdict not in []` is True for every row, so a predicate
    missing the `if verdicts and` guard empties the register the moment the page
    loads — and an empty register reads as "nothing recorded" (STORY-014)."""
    state = _loaded(configured_token)

    assert state.selected_verdicts == []
    assert len(state.visible_rows) == len(_FILTER_ROWS)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("127", [127]),
        ("a.torres", [129, 127, 126]),
        ("A.TORRES", [129, 127, 126]),
        ("claude-3", [129]),
        ("GPT-4", [130, 128, 127, 126]),
        ("  127  ", [127]),
        ("zzz", []),
    ],
)
def test_free_text_matches_user_model_and_id_case_insensitively(
    configured_token, text, expected
):
    """AC 3. `127` isolating audit #127 is PRD Section 5 story 5 — the loop that
    closes on PRD-004's chat success footer, where the user read the id."""
    state = _loaded(configured_token)
    state.search = text

    assert _visible(state) == expected


# PRD-013 (STORY-015): rows carrying the audit fields, kept apart from
# `_FILTER_ROWS` so every expectation above stays as it was. No user or model
# here contains `v1`, `chat` or `query`, so an ingress match is exact.
_KEY_A = "ab" * 32
_KEY_B = "cd" * 32
_AUDIT_FILTER_ROWS = [
    AuditRow(audit_id=140, user_id="agent.ops", verdict="cleared", model_used="gpt-4",
             conversation_key=_KEY_A, ingress="v1"),
    AuditRow(audit_id=139, user_id="m.silva", verdict="denied", model_used="gpt-4",
             conversation_key=_KEY_B, ingress="chat"),
    AuditRow(audit_id=138, user_id="agent.ops", verdict="cleared", model_used="claude-3",
             conversation_key=_KEY_A, ingress="v1"),
    AuditRow(audit_id=137, user_id="j.rios", verdict="cleared", model_used="gpt-4",
             conversation_key="—", ingress="—"),
    AuditRow(audit_id=136, user_id="a.torres", verdict="held", model_used="gpt-4",
             conversation_key="ef" * 32, ingress="query"),
]


@pytest.mark.parametrize(
    "text,expected",
    [
        (_KEY_A, [140, 138]),
        (_KEY_A.upper(), [140, 138]),
        (_KEY_A[:12], [140, 138]),
        (_KEY_B, [139]),
        ("v1", [140, 138]),
        ("chat", [139]),
        ("QUERY", [136]),
    ],
    ids=["key", "key-upper", "key-prefix", "other-key", "v1", "chat", "query-upper"],
)
def test_free_text_matches_conversation_key_and_ingress(
    configured_token, text, expected
):
    """STORY-015 AC 3 (PRD-013 Section 6.10): pasting a key shows one
    conversation, and an ingress name shows its traffic — only those rows."""
    state = _state()
    _authenticate(state, configured_token)
    state.rows = list(_AUDIT_FILTER_ROWS)
    state.search = text

    assert _visible(state) == expected


def test_the_conversation_search_composes_with_the_verdict(configured_token):
    """The key narrows like any other text: AND with the verdict selection."""
    state = _state()
    _authenticate(state, configured_token)
    state.rows = list(_AUDIT_FILTER_ROWS)
    state.search = "v1"
    state.selected_verdicts = ["denied"]

    assert _visible(state) == []


def test_the_two_filters_compose_as_and(configured_token):
    """AC 4. An OR would widen the register at the exact moment the admin is
    narrowing it."""
    state = _loaded(configured_token)

    state.selected_verdicts = ["denied"]
    denied_only = _visible(state)
    state.selected_verdicts = []
    state.search = "a.torres"
    text_only = _visible(state)
    state.selected_verdicts = ["denied"]
    both = _visible(state)

    assert denied_only == [127]
    assert text_only == [129, 127, 126]
    assert both == [127]
    assert len(both) <= len(denied_only)
    assert len(both) < len(text_only)


def test_the_default_order_is_the_order_list_audit_logs_returned(configured_token):
    """AC 5's default. `sort_key` defaults to "" — not to "timestamp" — because
    sign_out()'s reset() requires a falsy default on every declared var. The two
    must therefore render the identical register."""
    state = _loaded(configured_token)

    assert _visible(state) == [130, 129, 128, 127, 126]

    state.sort_key = "timestamp"
    assert _visible(state) == [130, 129, 128, 127, 126]


def test_each_sort_key_changes_the_ordering(configured_token):
    """AC 5. User sorts A-Z case-insensitively; verdict leads with the
    exceptions the register exists to surface, not alphabetically."""
    state = _loaded(configured_token)
    default = _visible(state)

    state.sort_key = "user"
    assert _visible(state) == [129, 127, 126, 128, 130]
    assert _visible(state) != default

    state.sort_key = "verdict"
    assert [row.verdict for row in state.visible_rows] == [
        "fault",
        "denied",
        "held",
        "cleared",
        "cleared",
    ]
    assert _visible(state) != default


def test_sort_descending_reverses_the_chosen_order(configured_token):
    state = _loaded(configured_token)
    ascending = _visible(state)

    state.sort_descending = True

    assert _visible(state) == list(reversed(ascending))


def test_an_unrecognised_sort_key_or_verdict_degrades_instead_of_raising(
    configured_token,
):
    """No ordering may raise into a page render. An AuditRow's verdict defaults
    to "" — an unpopulated row must sort, not explode."""
    state = _loaded(configured_token)
    state.rows = [*_FILTER_ROWS, AuditRow(audit_id=125, user_id="x", verdict="")]

    state.sort_key = "nonsense"
    assert _visible(state) == [130, 129, 128, 127, 126, 125]

    state.sort_key = "verdict"
    assert _visible(state)[-1] == 125


def test_visible_rows_does_not_reorder_or_alter_the_loaded_rows(configured_token):
    """A computed var that sorted `rows` in place would rewrite the source of
    truth as a side effect of rendering."""
    state = _loaded(configured_token)
    before = [row.audit_id for row in state.rows]

    state.sort_key = "user"
    state.sort_descending = True
    state.search = "torres"
    assert state.visible_rows

    assert [row.audit_id for row in state.rows] == before


def test_the_pure_helpers_return_new_lists():
    """The same guarantee where object identity survives — Reflex re-wraps every
    element of a list var in a fresh MutableProxy on each read, so identity is
    only meaningful off the state."""
    rows = list(_FILTER_ROWS)
    identities = [id(row) for row in rows]

    assert _admin_state_module.filter_rows(rows, [], "") is not rows
    assert _admin_state_module.filter_rows(rows, ["denied"], "torres") is not rows
    assert _admin_state_module.sort_rows(rows, "user", True) is not rows

    assert [row.audit_id for row in rows] == [r.audit_id for r in _FILTER_ROWS]
    assert [id(row) for row in rows] == identities


def test_filters_active_reports_the_filters_and_ignores_the_sort(configured_token):
    """STORY-014's no-matches state is `filters_active and not visible_rows`, so
    a sort counting as an active filter would offer to "clear" an ordering."""
    state = _loaded(configured_token)
    assert state.filters_active is False

    state.sort_key = "user"
    state.sort_descending = True
    assert state.filters_active is False

    state.search = "   "
    assert state.filters_active is False

    state.search = "a.torres"
    assert state.filters_active is True

    state.search = ""
    state.selected_verdicts = ["denied"]
    assert state.filters_active is True


def test_toggle_verdict_adds_removes_and_reassigns(configured_token):
    """Reassignment rather than an in-place append: Reflex marks a var dirty on
    assignment, and a mutated list can leave `visible_rows` on its cached
    value."""
    state = _loaded(configured_token)

    _call(state, "toggle_verdict", "denied")
    assert state.selected_verdicts == ["denied"]

    _call(state, "toggle_verdict", "fault")
    assert state.selected_verdicts == ["denied", "fault"]
    assert _visible(state) == [129, 127]

    _call(state, "toggle_verdict", "denied")
    assert state.selected_verdicts == ["fault"]
    assert _visible(state) == [129]


def test_sort_by_selects_a_key_then_flips_direction_on_repeat(configured_token):
    state = _loaded(configured_token)

    _call(state, "sort_by", "user")
    assert state.sort_key == "user"
    assert state.sort_descending is False

    _call(state, "sort_by", "user")
    assert state.sort_descending is True

    _call(state, "sort_by", "verdict")
    assert state.sort_key == "verdict"
    assert state.sort_descending is False


def test_clear_filters_restores_the_window_without_touching_sort_or_rows(
    configured_token,
):
    """An admin clearing a filter is not asking for a reload."""
    state = _loaded(configured_token)
    state.selected_verdicts = ["denied"]
    state.search = "a.torres"
    state.sort_key = "user"

    _call(state, "clear_filters")

    assert state.selected_verdicts == []
    assert state.search == ""
    assert state.sort_key == "user"
    assert len(state.rows) == len(_FILTER_ROWS)
    assert state.filters_active is False


def test_sign_out_clears_the_filter_and_sort_state_too(configured_token):
    """AC 7. A filter surviving a sign-out is the standing disclosure PRD-006
    Section 9 is about — the next person at the machine sees a register already
    narrowed to a named user."""
    state = _loaded(configured_token)
    state.selected_verdicts = ["denied"]
    state.search = "a.torres"
    state.sort_key = "user"
    state.sort_descending = True

    _sign_out(state)

    assert state.selected_verdicts == []
    assert state.search == ""
    assert state.sort_key == ""
    assert state.sort_descending is False
    assert state.rows == []


# --- STORY-012: the row disclosure's open state --------------------------


def test_open_rows_is_a_declared_var_with_an_empty_default(configured_token):
    """A plain base var, not a computed one — the toggle writes it — and empty,
    which is what makes sign_out()'s reset() close every disclosure."""
    state = _loaded(configured_token)

    assert "open_rows" in AdminState.base_vars
    assert state.open_rows == []


def test_toggle_detail_opens_closes_and_reassigns(configured_token):
    """Reassignment rather than an in-place append, for the reason
    `toggle_verdict` records: Reflex marks a var dirty on assignment, and a
    mutated list can leave the register rendering its cached open set."""
    state = _loaded(configured_token)

    _call(state, "toggle_detail", 129)
    assert state.open_rows == [129]
    # The object itself, not its id(): a freed list's address is reused, so
    # id() comparison can pass on a mutation and fail on a reassignment.
    first = state.open_rows

    _call(state, "toggle_detail", 127)
    assert state.open_rows == [129, 127]
    assert state.open_rows is not first
    assert first == [129], "the previous list was mutated in place"
    second = state.open_rows

    _call(state, "toggle_detail", 129)
    assert state.open_rows == [127]
    assert state.open_rows is not second
    assert second == [129, 127], "the previous list was mutated in place"


def test_each_rows_disclosure_is_independent(configured_token):
    """AC 8. Closing one disclosure closes exactly one."""
    state = _loaded(configured_token)

    for audit_id in (130, 129, 128):
        _call(state, "toggle_detail", audit_id)
    assert state.open_rows == [130, 129, 128]

    _call(state, "toggle_detail", 129)

    assert state.open_rows == [130, 128]


def test_open_rows_is_keyed_on_the_audit_id_not_the_position(configured_token):
    """The whole reason the open set is ids rather than indices.

    `visible_rows` is reordered by the sort, so a disclosure held by position
    would reattach itself to whatever row landed in that slot. Held by id, the
    open row is the same row before and after.
    """
    state = _loaded(configured_token)
    _call(state, "toggle_detail", 127)

    assert _visible(state)[3] == 127

    _call(state, "sort_by", "user")

    assert state.open_rows == [127]
    # 127 has moved off position 3, and the open set has not followed the slot.
    assert _visible(state)[3] != 127
    assert 127 in _visible(state)


def test_sign_out_closes_every_disclosure(configured_token):
    """An open disclosure surviving a sign-out is a standing disclosure of the
    error messages and matched patterns PRD-006 Section 9 puts behind the gate."""
    state = _loaded(configured_token)
    _call(state, "toggle_detail", 130)
    _call(state, "toggle_detail", 128)
    assert state.open_rows == [130, 128]

    _sign_out(state)

    assert state.open_rows == []


def test_the_verdict_vocabulary_is_imported_not_redeclared():
    """PRD-006 Section 6 fixes the four strings in admin_formatting.py so two
    rows with identical fields can never render differently. A second copy here
    is how that drifts."""
    from chat_ui.chat_ui import admin_formatting

    assert _admin_state_module.VERDICTS is admin_formatting.VERDICTS
    source = Path(_admin_state_module.__file__).read_text(encoding="utf-8")
    for verdict in admin_formatting.VERDICTS:
        assert '"' + verdict + '"' not in source, verdict


# ---------------------------------------------------------------------------
# STORY-006: the verdicts, the projection and the filters, from the state's side
#
# `tests/test_admin_formatting.py` already asserts `derive_verdict`'s four arms
# as a unit. These three blocks assert the same properties on the *console's own
# path* — through `to_audit_row`, through `load()`, into `AdminState.rows` and
# out through `visible_rows` — because that is the path a regression breaks
# while the formatting tests stay green: `load()` swapping its row constructor,
# or a preview arriving on a field the projection was supposed to drop.
# ---------------------------------------------------------------------------

# One clock for every projection below, so a relative time can never make a test
# depend on when it ran.
_NOW = datetime(2026, 8, 28, 15, 0, 0, tzinfo=timezone.utc)

# One log per verdict, newest first, and a fifth that is the Risk 3 regression
# guard. `a.torres` carries two of the three faults so a verdict filter and a
# text filter have something to narrow *together* (AC 7).
_VERDICT_LOGS = [
    AuditLog(
        id=205,
        timestamp="2026-08-28T14:50:00+00:00",
        user_id="a.torres",
        prompt_hash="h205",
        was_duplicate_blocked=True,
    ),
    AuditLog(
        id=204,
        timestamp="2026-08-28T14:40:00+00:00",
        user_id="b.singh",
        prompt_hash="h204",
        suspicious_pattern="ignore_instructions",
    ),
    AuditLog(
        id=203,
        timestamp="2026-08-28T14:30:00+00:00",
        user_id="a.torres",
        prompt_hash="h203",
        success=False,
        error_message="upstream timed out",
    ),
    AuditLog(
        id=202,
        timestamp="2026-08-28T14:20:00+00:00",
        user_id="c.diaz",
        prompt_hash="h202",
        model_used="gpt-4",
        tokens_used=180,
    ),
    # The Risk 3 case: a failure that DID record a model. The output-side
    # PiiRedactorError arm (app/services/query_pipeline.py:91-93) writes
    # model_used together with success=False, so splitting **fault** on that
    # field would misclassify this row as something else entirely.
    AuditLog(
        id=201,
        timestamp="2026-08-28T14:10:00+00:00",
        user_id="a.torres",
        prompt_hash="h201",
        model_used="gpt-4",
        tokens_used=42,
        success=False,
        error_message="output redaction failed",
    ),
]

# Imported constants, never re-typed literals: the vocabulary is fixed in
# admin_formatting.py precisely so a second copy cannot drift from it.
_EXPECTED_VERDICTS = [
    VERDICT_HELD,
    VERDICT_DENIED,
    VERDICT_FAULT,
    VERDICT_CLEARED,
    VERDICT_FAULT,
]


@pytest.mark.parametrize(
    "log,expected",
    list(zip(_VERDICT_LOGS, _EXPECTED_VERDICTS)),
    ids=[
        "duplicate-blocked",
        "suspicious-pattern",
        "failed",
        "plain",
        "failed-with-model",
    ],
)
def test_each_constructed_log_reaches_the_row_with_its_verdict(log, expected):
    """AC 4, at the projection the console actually uses."""
    assert to_audit_row(log, _NOW).verdict == expected


@pytest.mark.asyncio
async def test_the_loaded_register_carries_the_four_verdicts_in_order(
    configured_token, monkeypatch
):
    """AC 4, end to end: the same five logs read through `load()`.

    Asserted against the loaded rows rather than against `derive_verdict`, so a
    `load()` that stopped projecting through `to_audit_row` — and therefore
    stopped deriving a verdict at all — fails here rather than shipping a
    register whose every row reads as AuditRow's empty default.
    """
    state = _state()
    _authenticate(state, configured_token)
    _Reads(monkeypatch, logs=_VERDICT_LOGS).install()

    await _load(state)

    assert [row.verdict for row in state.rows] == _EXPECTED_VERDICTS
    assert [row.audit_id for row in state.rows] == [205, 204, 203, 202, 201]


def test_a_failed_row_that_recorded_a_model_is_still_fault():
    """PRD-006 Risk 3, as a regression guard rather than a comment.

    Both rows failed; one recorded a model and one did not. They must carry the
    same verdict — the distinction between an upstream failure and an internal
    one lives in `error_message` on disclosure, not in a fifth verdict.
    """
    without_model = to_audit_row(_VERDICT_LOGS[2], _NOW)
    with_model = to_audit_row(_VERDICT_LOGS[4], _NOW)

    assert with_model.model_used == "gpt-4"
    assert without_model.verdict == with_model.verdict == VERDICT_FAULT


# --- The projection drops both previews (AC 6, Risk 2) ---------------------

_SENTINELS = ("SENTINEL PROMPT TEXT", "SENTINEL RESPONSE TEXT")


def _seeded_log() -> AuditLog:
    """Every displayed column populated, and both previews with it.

    Fully populated deliberately: a no-leak test that walks the row's values
    proves nothing if most of those values are empty defaults.
    """
    return AuditLog(
        id=3181,
        timestamp="2026-08-28T14:00:00+00:00",
        user_id="a.torres",
        device="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
        prompt_hash="9f2c1b",
        prompt_preview=_SENTINELS[0],
        response_hash="4d8a7e",
        response_preview=_SENTINELS[1],
        model_used="gpt-4",
        tokens_used=512,
        was_duplicate_blocked=False,
        suspicious_pattern="ignore_instructions",
        success=False,
        error_message="output redaction failed",
        pii_detected_input=True,
        pii_detected_output=True,
        pii_entities="EMAIL_ADDRESS,PHONE_NUMBER",
    )


def test_a_row_built_from_a_seeded_log_carries_neither_preview():
    """AC 6. PRD-006 Risk 2: reading `AuditLog` in-process brings both preview
    columns into the process, one binding away from the screen.

    Asserted three ways, because each catches a different regression: the
    attribute is absent (a field added back), the *declared field* is absent (a
    field added back in a form that leaves `hasattr` ambiguous), and neither
    sentinel appears in any field VALUE (a preview smuggled into a differently
    named field — which the two structural checks would both pass).
    """
    row = to_audit_row(_seeded_log(), _NOW)

    assert not hasattr(row, "prompt_preview")
    assert not hasattr(row, "response_preview")
    # Class-level: pydantic 2.13 deprecates `model_fields` on the instance.
    assert "prompt_preview" not in type(row).model_fields
    assert "response_preview" not in type(row).model_fields

    dumped = row.model_dump()
    # The projection has to have produced something to walk, or the loop below
    # is vacuous and would pass against an empty row.
    assert dumped and dumped["audit_id"] == 3181
    for name, value in dumped.items():
        parts = value if isinstance(value, list) else [value]
        for part in parts:
            for sentinel in _SENTINELS:
                assert sentinel not in str(part), (name, part)


# --- Filtering narrows the loaded rows without a second read (AC 7) --------


@pytest.mark.asyncio
async def test_filtering_the_loaded_register_narrows_it_without_a_second_read(
    configured_token, monkeypatch
):
    """AC 7, as one claim rather than two.

    `test_the_two_filters_compose_as_and` asserts the narrowing against rows
    built by hand, and `test_evaluating_visible_rows_performs_no_database_read`
    asserts the negative against raising stubs. Neither states what PRD-006
    Section 6 actually promises: rows that *did* come from a read, narrowed,
    with the database not touched a second time.
    """
    state = _state()
    _authenticate(state, configured_token)
    reads = _Reads(monkeypatch, logs=_VERDICT_LOGS).install()

    await _load(state)

    assert len(reads.calls) == 13  # PRD-013 STORY-006: ten reads became thirteen.
    calls_after_load = list(reads.calls)

    state.selected_verdicts = [VERDICT_FAULT]
    state.search = "a.torres"

    # The two faults belonging to a.torres — not b.singh's denied row, not
    # a.torres' held row. AND, never OR.
    assert _visible(state) == [203, 201]
    # Compared as a list, not a length: a read appended while another vanished
    # would leave the count intact.
    assert reads.calls == calls_after_load


# ---------------------------------------------------------------------------
# register_scope — the window stated against the whole record (STORY-011)
# ---------------------------------------------------------------------------


def test_register_scope_states_the_cap_against_the_true_total():
    """PRD-006 Risk 4: all-time figures beside a 100-row window "invite a wrong
    reading", so the register names which of the two it is showing.

    Asserted against the template rather than against a hand-typed sentence, so
    a rewording in admin_copy stays a one-file change.
    """
    state = _state()
    state.rows = [AuditRow(audit_id=i) for i in range(100)]
    state.total_recorded = 3180

    assert state.register_scope == REGISTER_SCOPE_TEMPLATE.format(
        shown="100", total="3,180"
    )
    # The separator is the whole reason format_count exists.
    assert "3,180" in state.register_scope


def test_register_scope_does_not_claim_a_cap_that_did_not_bind():
    """A table of 12 rows must not read "100 most recent of 12".

    The loaded count is min(REGISTER_ROW_LIMIT, total) by construction, so the
    line states the cap when the cap binds and the truth when it does not — and
    a hard-coded 100 would make the one line whose job is to prevent a wrong
    reading into a false statement.
    """
    state = _state()
    state.rows = [AuditRow(audit_id=i) for i in range(12)]
    state.total_recorded = 12

    assert state.register_scope == REGISTER_SCOPE_TEMPLATE.format(
        shown="12", total="12"
    )
    assert "100" not in state.register_scope


def test_register_scope_counts_the_window_not_the_filtered_view(configured_token):
    """Filtering narrows the table, not the window.

    How much of the window survived a filter is a different statement with its
    own constant (REGISTER_FILTERED_TEMPLATE, STORY-013). If the scope line
    moved when an admin typed, it would be reporting a change the window did
    not make.
    """
    state = _state()
    state.rows = [
        AuditRow(audit_id=1, verdict=VERDICT_DENIED),
        AuditRow(audit_id=2, verdict=VERDICT_CLEARED),
        AuditRow(audit_id=3, verdict=VERDICT_CLEARED),
    ]
    state.total_recorded = 3

    before = state.register_scope
    state.selected_verdicts = [VERDICT_DENIED]

    assert len(state.visible_rows) == 1
    assert state.register_scope == before


def test_register_scope_is_computed_so_sign_out_empties_it(configured_token):
    """Why it is an @rx.var and not a declared field.

    `sign_out()` is `reset()`, which restores declared vars to their defaults —
    and every one of those defaults is falsy so that a filter or a row list
    cannot survive a session. This var returns a truthy string on a cleared
    state, so declaring it would have broken that guarantee; computed, it simply
    recomputes from the emptied fields.
    """
    state = _state()
    _authenticate(state, configured_token)
    _populate(state)

    _sign_out(state)

    assert state.rows == []
    assert state.register_scope == REGISTER_SCOPE_TEMPLATE.format(
        shown="0", total="0"
    )
    assert "register_scope" not in AdminState.base_vars


# ---------------------------------------------------------------------------
# STORY-014: the register's three states, and the failed read that is none of
# them
#
# This is where the story's hardest acceptance criterion is actually testable.
# `components/register.py` renders the states with `rx.match`, which compiles
# *every* arm into the output — so "a failed read never renders as emptiness" is
# unreadable off the compiled JavaScript. It is a claim about the precedence,
# the precedence is `AdminState.register_state`, and that is a plain Python
# function these tests call directly.
# ---------------------------------------------------------------------------


def test_register_state_resolves_the_three_states(configured_token):
    """AC 1, AC 2 and AC 3: the three states PRD-006 Section 4 names."""
    state = _loaded(configured_token)

    # Rows loaded and nothing filtering them: the table.
    assert state.register_state == REGISTER_STATE_ROWS

    # Rows loaded, filter matches none of them.
    _call(state, "set_search", "zzzz")
    assert state.visible_rows == []
    assert state.register_state == REGISTER_STATE_NO_MATCHES

    # Nothing recorded at all — and the filter is still set, which must not
    # matter: there is no filter to blame when there was never a row.
    state.rows = []
    assert state.register_state == REGISTER_STATE_EMPTY


def test_a_failed_read_is_never_reported_as_emptiness(configured_token):
    """AC 4, and the reason `register_state` exists at all.

    PRD-006 Section 4: "A failed read renders a fault panel naming what failed —
    never a silently empty table." A failed read very often *is* an empty
    `rows`: `load()` leaves previously loaded rows untouched, so a first read
    that raises leaves `rows == []` with `error` set — the exact state that
    would otherwise render "The register is empty."

    Both empty keys must be unreachable while `error` is set, whatever the rows
    and the filter say.
    """
    # The first-read failure: no rows, an error.
    state = _state()
    _authenticate(state, configured_token)
    state.error = "Could not read the audit rows."
    assert state.rows == []
    assert state.register_state == REGISTER_STATE_FAULT

    # The refresh failure over a stale window, with a filter matching nothing.
    state = _loaded(configured_token)
    _call(state, "set_search", "zzzz")
    state.error = "Could not read the audit rows."
    assert state.visible_rows == []
    assert state.register_state == REGISTER_STATE_FAULT

    # And with rows that do match: still the fault, never the table's own state.
    _call(state, "clear_filters")
    assert state.visible_rows
    assert state.register_state == REGISTER_STATE_FAULT


def test_clearing_the_error_returns_the_register_to_its_data(configured_token):
    """The precedence is a precedence, not a latch.

    STORY-017's retry clears `error` on a successful read, and the register must
    return to whichever of the three states its data describes rather than
    staying in the fault arm.
    """
    state = _loaded(configured_token)
    state.error = "Could not read the audit rows."
    assert state.register_state == REGISTER_STATE_FAULT

    state.error = ""

    assert state.register_state == REGISTER_STATE_ROWS


def test_register_state_is_computed_so_sign_out_keeps_its_guarantee(
    configured_token,
):
    """Computed, not declared — the reason `register_scope` is.

    `sign_out()` is `reset()`, and
    `test_sign_out_clears_every_declared_var` asserts every declared var
    restores to a falsy default. `register_state` returns a truthy string on a
    cleared state, so declaring it would have broken that test; computed, it
    simply recomputes — and a signed-out console reports the empty register it
    now has.
    """
    state = _loaded(configured_token)
    _sign_out(state)

    assert "register_state" in AdminState.computed_vars
    assert "register_state" not in AdminState.base_vars
    assert state.register_state == REGISTER_STATE_EMPTY


def test_every_verdict_has_a_label():
    """The sentence's label map is bound to the formatter's vocabulary.

    A fifth verdict must fail here — loudly, in a test — rather than drop
    silently out of the sentence that names the filter.
    """
    assert set(_admin_state_module._VERDICT_LABELS) == set(VERDICTS)
    for verdict, label in _admin_state_module._VERDICT_LABELS.items():
        assert isinstance(label, str) and label, verdict


def test_the_no_matches_sentence_names_the_filter_that_produced_it(
    configured_token,
):
    """AC 2's first half, and PRD-006 Section 6.1: "the no-matches state names
    the filter that produced it".

    Three shapes, because a filter can be either half or both: the sentence must
    name what is actually set and nothing else — naming a text filter that is
    empty would send an admin looking for a control they never touched.
    """
    # Text only.
    state = _loaded(configured_token)
    _call(state, "set_search", "zzzz")
    message = state.empty_matches_message
    assert 'text "zzzz"' in message
    assert "verdict" not in message
    assert format_count(len(_FILTER_ROWS)) in message

    # Verdict only.
    state = _loaded(configured_token)
    _call(state, "toggle_verdict", VERDICT_DENIED)
    message = state.empty_matches_message
    assert VERDICT_DENIED_LABEL in message
    assert "text" not in message

    # Both, joined as one sentence rather than two.
    _call(state, "set_search", "zzzz")
    message = state.empty_matches_message
    assert FILTER_DESCRIPTION_JOIN in message
    assert VERDICT_DENIED_LABEL in message
    assert 'text "zzzz"' in message
    assert message.endswith(".")


def test_the_verdict_list_is_ordered_and_labelled(configured_token):
    """One selection, one sentence.

    The verdicts are listed in `VERDICTS` order rather than click order, so the
    same filter cannot produce two different sentences — and the words are
    `admin_copy`'s labels, the same constants the chips carry, so the sentence
    can never disagree with the control that produced it.
    """
    state = _loaded(configured_token)
    _call(state, "toggle_verdict", VERDICT_DENIED)
    _call(state, "toggle_verdict", VERDICT_HELD)
    assert state.selected_verdicts == [VERDICT_DENIED, VERDICT_HELD]

    message = state.empty_matches_message

    expected = FILTER_DESCRIPTION_VERDICT_JOIN.join(
        [VERDICT_HELD_LABEL, VERDICT_DENIED_LABEL]
    )
    assert expected in message


def test_the_no_matches_sentence_states_the_loaded_window(configured_token):
    """"... matched none of the 100 rows loaded."

    The denominator is the loaded window, not the whole table: this sentence
    explains an empty *register*, and the register only ever held those rows.
    It is `register_filtered`'s denominator, for the same reason.
    """
    state = _loaded(configured_token)
    _call(state, "set_search", "zzzz")

    assert state.empty_matches_message == EMPTY_MATCHES_TEMPLATE.format(
        filters=FILTER_DESCRIPTION_SEARCH_TEMPLATE.format(search="zzzz"),
        loaded=format_count(len(_FILTER_ROWS)),
    )


def test_the_sentence_reads_the_trimmed_search(configured_token):
    """`filters_active` and `filter_rows` both trim, so the sentence must too —
    naming `text "  zzzz  "` would quote back whitespace the filter ignored."""
    state = _loaded(configured_token)
    _call(state, "set_search", "  zzzz  ")

    assert 'text "zzzz"' in state.empty_matches_message


def test_the_no_matches_state_implies_an_active_filter(configured_token):
    """`components/register.py:_no_matches` renders `_clear_control()`, which is
    `rx.cond(filters_active, ...)`. That guard is only ever true in this arm by
    construction — this is the construction, asserted rather than assumed, so
    the panel cannot render its sentence with no way out beneath it."""
    state = _loaded(configured_token)
    _call(state, "set_search", "zzzz")

    assert state.register_state == REGISTER_STATE_NO_MATCHES
    assert state.filters_active is True


# --- STORY-015: the summary's figures ------------------------------------
# The sheet's own invisible property is that its nine figures are *derived*, not
# rendered: `components/summary.py` reads fields off `SummaryFigure` objects and
# computes nothing, so the labels, the shares and the scopes are only ever
# assertable here. A component test can see that the sheet binds to
# `AdminState.who_figures`; only this file can see what is in it.


# The counts a fully loaded state holds, and the figures they must produce.
_SUMMARY_COUNTS = {
    "total_recorded": 3180,
    "blocked_duplicates": 412,
    "blocked_suspicious": 37,
    "unique_users": 24,
    "successful_queries": 3100,
    "pii_detected_queries": 412,
    "top_models": ["gpt-4", "claude-3"],
    "top_users": ["a.torres", "m.silva"],
    "top_pii_entities": ["EMAIL_ADDRESS", "PERSON"],
    # PRD-013 (STORY-015)
    "input_tokens": 1204331,
    "output_tokens": 188020,
    "blocked_usage_limits": 9,
}

# The twelve figures, as the labels the sheet gives them: PRD-006's nine
# `StatsResponse` fields and PRD-013's three. Driven from `admin_copy` by name
# rather than typed as literals, so a reworded label moves this assertion with it
# instead of breaking it.
_FIGURE_LABELS = {
    FIGURE_TOTAL_LABEL,
    FIGURE_BLOCKED_DUPLICATES_LABEL,
    FIGURE_BLOCKED_SUSPICIOUS_LABEL,
    FIGURE_COMPLETION_LABEL,
    FIGURE_UNIQUE_USERS_LABEL,
    FIGURE_TOP_MODELS_LABEL,
    FIGURE_TOP_USERS_LABEL,
    FIGURE_PII_QUERIES_LABEL,
    FIGURE_TOP_PII_LABEL,
    # PRD-013 (STORY-015)
    FIGURE_BLOCKED_USAGE_LIMITS_LABEL,
    FIGURE_INPUT_TOKENS_LABEL,
    FIGURE_OUTPUT_TOKENS_LABEL,
}

# The two figures that state a narrower scope than "every recorded row".
_TOKEN_FIGURE_LABELS = {FIGURE_INPUT_TOKENS_LABEL, FIGURE_OUTPUT_TOKENS_LABEL}


def _summarized(configured_token, **overrides) -> AdminState:
    """An authenticated state holding a full set of counts."""
    state = _state()
    _authenticate(state, configured_token)
    for name, value in {**_SUMMARY_COUNTS, **overrides}.items():
        setattr(state, name, value)
    return state


def _figures(state: AdminState) -> list[SummaryFigure]:
    """Every figure the sheet renders, in the order the three blocks render them."""
    return [
        state.total_figure,
        *state.blocked_figures,
        state.completion_figure,
        *state.token_figures,
        *state.who_figures,
        *state.pii_figures,
    ]


def test_the_sheet_carries_all_twelve_stats_response_figures(configured_token):
    """AC 1. Twelve figures, one per `StatsResponse` field (PRD-006's nine and
    PRD-013's three), and no thirteenth: an extra figure fails as loudly as a
    missing one, because a figure with no field behind it is a number the
    record cannot back."""
    state = _summarized(configured_token)

    labels = [figure.label for figure in _figures(state)]

    assert len(labels) == 12
    assert set(labels) == _FIGURE_LABELS


def test_every_figure_states_its_scope(configured_token):
    """AC 4, and PRD-006 Risk 4's stated mitigation: an all-time total beside the
    register's hundred-row window "invites a wrong reading", so the window is
    part of the figure rather than a note somewhere on the page."""
    state = _summarized(configured_token)

    for figure in _figures(state):
        # PRD-013 (STORY-015): the token sums read NULL as 0, so "every
        # recorded row" would be false for them; they state their own scope.
        if figure.label in _TOKEN_FIGURE_LABELS:
            assert figure.scope == SUMMARY_SCOPE_TOKENS, figure.label
        else:
            assert figure.scope == SUMMARY_SCOPE_ALL_TIME, figure.label


def test_the_blocked_figures_are_a_count_and_a_share(configured_token):
    """AC 2's second half. Both halves are required: the count alone does not say
    whether 412 is most of the traffic or a rounding error, and the share alone
    hides how many rows an investigation would have to read."""
    state = _summarized(configured_token)

    duplicates, suspicious, usage = state.blocked_figures

    assert duplicates.label == FIGURE_BLOCKED_DUPLICATES_LABEL
    assert duplicates.value == format_count(412)
    assert duplicates.share == SHARE_TEMPLATE.format(share=format_share(412, 3180))
    assert suspicious.label == FIGURE_BLOCKED_SUSPICIOUS_LABEL
    assert suspicious.value == format_count(37)
    assert suspicious.share == SHARE_TEMPLATE.format(share=format_share(37, 3180))
    # PRD-013 (STORY-015)
    assert usage.label == FIGURE_BLOCKED_USAGE_LIMITS_LABEL
    assert usage.value == format_count(9)
    assert usage.share == SHARE_TEMPLATE.format(share=format_share(9, 3180))


def test_the_blocked_figures_are_the_three_that_indent(configured_token):
    """AC 2's first half, as far as state can carry it: `blocked_figures` holds
    exactly the figures `components/summary.py` renders through
    `_indented_figure`, so the subset claim cannot pick up a member that is not a
    subset of the total. PRD-013's usage-limit count is one: each is one row."""
    state = _summarized(configured_token)

    assert [figure.label for figure in state.blocked_figures] == [
        FIGURE_BLOCKED_DUPLICATES_LABEL,
        FIGURE_BLOCKED_SUSPICIOUS_LABEL,
        FIGURE_BLOCKED_USAGE_LIMITS_LABEL,
    ]


def test_the_token_figures_are_thousands_separated_and_unshared(configured_token):
    """STORY-015 AC 5: the two totals, input first, each with its scope line and
    no share — a token sum is not a share of a query count."""
    state = _summarized(configured_token)

    input_figure, output_figure = state.token_figures

    assert (input_figure.label, input_figure.value) == (
        FIGURE_INPUT_TOKENS_LABEL,
        "1,204,331",
    )
    assert (output_figure.label, output_figure.value) == (
        FIGURE_OUTPUT_TOKENS_LABEL,
        "188,020",
    )
    for figure in state.token_figures:
        assert figure.share == "", figure.label
        assert figure.scope == SUMMARY_SCOPE_TOKENS, figure.label
        assert figure.items == [], figure.label


def test_the_completion_figure_is_success_rates_value_under_a_true_label(
    configured_token,
):
    """AC 3 and the ninth field. `app/routers/admin.py` computes `success_rate`
    as `successful / total` to one decimal; the figure's share is that number, at
    `format_share`'s deliberately identical rounding, and its value is the
    ratio's numerator. The label is what this story fixes — the computation is
    PRD-006 Section 13's."""
    state = _summarized(configured_token)

    figure = state.completion_figure
    router_success_rate = f"{(3100 / 3180 * 100):.1f}%"

    assert figure.label == FIGURE_COMPLETION_LABEL
    assert figure.value == format_count(3100)
    assert figure.share == SHARE_TEMPLATE.format(share=router_success_rate)


def test_the_completion_label_is_not_an_answer_rate(configured_token):
    """AC 3. STORY-016 pins the constant's wording; this pins that the constant is
    what the figure carries, so a component reaching for a friendlier string
    fails here."""
    state = _summarized(configured_token)

    assert "success rate" not in state.completion_figure.label.lower()
    assert "included" in state.completion_figure.label.lower()


@pytest.mark.parametrize(
    "attribute, label, source",
    [
        ("who_figures", FIGURE_TOP_MODELS_LABEL, "top_models"),
        ("who_figures", FIGURE_TOP_USERS_LABEL, "top_users"),
        ("pii_figures", FIGURE_TOP_PII_LABEL, "top_pii_entities"),
    ],
)
def test_each_ranked_figure_states_its_cut_and_carries_its_items(
    configured_token, attribute, label, source
):
    """AC 6. The cut is the figure's *value* because the ranked reads return names
    without tallies (`app/db/database.py`), so there is no honest number to put
    there — and PRD-006 Section 4 requires the "top 5" be stated on the surface
    rather than implied by the list's length."""
    state = _summarized(configured_token)

    figure = next(f for f in getattr(state, attribute) if f.label == label)

    assert figure.value == RANKED_CUT_TEMPLATE.format(n=RANKED_LIMIT)
    assert figure.items == _SUMMARY_COUNTS[source]


def test_the_ranked_reads_ask_for_the_number_the_surface_states(configured_token):
    """The other half of AC 6: the "top 5" on screen and the `LIMIT` in the query
    are the same 5. A read left on its own default would leave the copy claiming
    a cut nothing enforces."""
    reads = _admin_state_module._READS
    ranked = {
        field: kwargs
        for field, _, _, kwargs in reads
        if field in ("top_models", "top_users", "top_pii_entities")
    }

    assert ranked == {name: {"limit": RANKED_LIMIT} for name in ranked}
    assert RANKED_CUT_TEMPLATE.format(n=RANKED_LIMIT) == "top 5"


def test_the_pii_telemetry_reaches_the_sheet(configured_token):
    """AC 5. PRD-003 wrote these two counters and no UI has ever rendered them."""
    state = _summarized(configured_token)

    labels = [figure.label for figure in state.pii_figures]

    assert labels == [FIGURE_PII_QUERIES_LABEL, FIGURE_TOP_PII_LABEL]
    assert state.pii_figures[0].value == format_count(412)
    assert state.pii_figures[1].items == ["EMAIL_ADDRESS", "PERSON"]


def test_a_total_of_zero_renders_the_placeholder_rather_than_raising(
    configured_token,
):
    """AC 8. `format_share` refuses the division rather than performing it, and
    the placeholder is returned bare: "— of all queries" would claim a ratio
    exists and is merely unknown."""
    state = _state()
    _authenticate(state, configured_token)

    figures = _figures(state)

    assert len(figures) == 12
    for figure in figures:
        assert figure.share in ("", SHARE_UNDEFINED), figure.label
    assert state.completion_figure.share == SHARE_UNDEFINED
    assert [f.share for f in state.blocked_figures] == [
        SHARE_UNDEFINED,
        SHARE_UNDEFINED,
        SHARE_UNDEFINED,
    ]
    # PRD-013 (STORY-015): a zero token total is a count, not an absence.
    assert [f.value for f in state.token_figures] == ["0", "0"]


def test_an_unshared_figure_carries_no_share_rather_than_a_placeholder(
    configured_token,
):
    """`unique_users` is not a share of a query count, and a dash there would read
    as "unknown" rather than "not applicable". The sheet renders the slot only
    when the figure carries one."""
    state = _summarized(configured_token)

    users = next(f for f in state.who_figures if f.label == FIGURE_UNIQUE_USERS_LABEL)

    assert users.share == ""
    assert users.value == format_count(24)


def test_the_summary_state_reads_a_failed_read_before_an_empty_table(
    configured_token,
):
    """The ordering PRD-006 Section 4 turns on. A *first* read that raises leaves
    every count at 0 with `error` set, and "Nothing to summarize" would present a
    failure as a fact about the record."""
    state = _state()
    _authenticate(state, configured_token)
    state.error = "Could not read the recorded total."

    assert state.total_recorded == 0
    assert state.summary_state == SUMMARY_STATE_FAULT


def test_the_summary_state_is_empty_only_when_nothing_is_recorded(configured_token):
    """The sheet counts the whole table, so its emptiness is a zero total — not an
    empty `rows`, which is the register's hundred-row window."""
    state = _state()
    _authenticate(state, configured_token)

    assert state.summary_state == SUMMARY_STATE_EMPTY

    state.total_recorded = 3180
    assert state.summary_state == SUMMARY_STATE_FIGURES


def test_sign_out_empties_the_sheet(configured_token):
    """The figure vars are computed, so `test_sign_out_clears_every_declared_var`
    above cannot see them — it iterates `base_vars`. This is the same guarantee
    stated where it is visible: after a sign-out the sheet reports nothing, and
    every ranked list is empty."""
    state = _summarized(configured_token)
    assert state.total_figure.value == format_count(3180)

    _sign_out(state)

    assert state.summary_state == SUMMARY_STATE_EMPTY
    assert state.total_figure.value == format_count(0)
    for figure in _figures(state):
        assert figure.items == [], figure.label
