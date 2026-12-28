"""PRD-025 STORY-007: every exit after the upstream call writes a row (D8, F4, H3, T11).

    AC1  an unexpected exception at each exit leaves one failure row, naming the class only
    AC2  with an `open` row, that row is closed and no second one is added
    AC3  a chain's second attempt gets its own row
    AC4  a fault inside the arm is logged by class and the original exception leaves
    AC5  a path that already has its row, or refused the record, adds none

Exit numbers (E1-E18) are the inventory in the story's plan and report. Every injected
exception carries a canary message that must reach no row and no log. The fixtures are
`tests/test_query_pipeline_chain_stream.py`'s: `b/m` takes the single call, `a/m` walks
`a/m` then `b/m`.
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest

import app.services.audit_logger as audit_logger
import app.services.query_pipeline as query_pipeline
from app.config import settings
from app.db.errors import AuditUnavailableError, StorageError
from app.models.messages import Message, ToolCallSpec
from app.models.schemas import QueryBlockedDuplicateResponse
from app.services.openrouter_client import OpenRouterResult
from app.services.pii_redactor import PiiRedactorError
from app.services.query_pipeline import run_conversation
from app.services.upstream import (
    Finish,
    TextDelta,
    ToolCallDelta,
    ToolParams,
    UpstreamError,
)
from tests._providers import chains_file, provider_file  # noqa: F401  (fixtures)
from tests.test_audit_characterization import _audit_rows_since, _last_audit_id
from tests.test_query_pipeline_chain_stream import (  # noqa: F401  (fixtures)
    _503,
    _JUAN,
    _REGISTRY,
    _USAGE,
    _Recorder,
    _Streams,
    _health,
    setup,
    v1,
)

_CANARY = "CANARY-exception-text"
_PREFIX = "internal error after the upstream call: "
_ARGS = '{"path": "a"}'
_TOOLS = ToolParams(
    tools=({"type": "function", "function": {"name": "read"}},), tool_choice=None
)
# (model, streamed): single and chained, buffered and streamed.
_MODES = {
    "buffered-single": ("b/m", False),
    "buffered-chain": ("a/m", False),
    "stream-single": ("b/m", True),
    "stream-chain": ("a/m", True),
}


class _Boom(Exception):
    """A class no arm of the pipeline knows, as an unmapped client exception is."""


@pytest.fixture
def plain(setup, provider_file, monkeypatch):  # noqa: F811
    """No content gate, and candidates that can take a tool turn on a chain."""
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", False)
    provider_file(_REGISTRY.replace("reasoning: true}", "reasoning: true, tools: true}"))


def _go(mode, *, fail=None, scripts=None, rec=None, prompt="hello world", tools=True):
    """One request in `mode`. `fail` is raised by the upstream; else it answers."""
    model, streamed = _MODES[mode]
    calls = (ToolCallSpec("c1", "read", _ARGS),) if tools else ()

    def answer(messages, model="gpt-4", api_key=None, **kw):
        then = (scripts or {}).get(model, fail)
        if then is not None:
            raise then
        return OpenRouterResult(
            response="answer. ", model_used=model, tokens_used=7, tool_calls=calls
        )

    def stream(messages, model, api_key=None, **kw):
        then = (scripts or {}).get(model, fail)
        # A provider error arrives before any delta, so a chain can still fall back.
        if not isinstance(then, UpstreamError):
            yield TextDelta("answer. ")
        if then is not None:
            raise then
        if tools:
            yield ToolCallDelta(0, "c1", "read", _ARGS)
        yield Finish("tool_calls" if tools else "stop")
        yield _USAGE

    return run_conversation(
        _JUAN, [Message("user", prompt)], "pytest/last", model, None,
        call_openrouter=answer, stream_upstream=stream, ingress="chat", profile="chat",
        sink=(rec or _Recorder()) if streamed else None,
        tools=_TOOLS if tools else None,
    )


def _raiser(exc):
    def raise_(*args, **kwargs):
        raise exc

    return raise_


def _redact_raises_on_the_answer(monkeypatch, exc):
    """`_redact` also masks the input, before any call: only the answer's pass fails."""
    real = query_pipeline._redact

    def redact(text, policy):
        if text == "answer. ":
            raise exc
        return real(text, policy)

    monkeypatch.setattr(query_pipeline, "_redact", redact)


def _inserts(monkeypatch, exc=None, *, times=None):
    """Record every insert; the first `times` of them (None: all) raise `exc`."""
    seen = []
    real = audit_logger.insert_audit_log

    def insert(entry):
        seen.append(entry)
        if exc is not None and (times is None or len(seen) <= times):
            raise exc
        return real(entry)

    monkeypatch.setattr(audit_logger, "insert_audit_log", insert)
    return seen


def _no_canary(rows, caplog):
    assert "CANARY" not in repr(rows) and "CANARY" not in caplog.text


# --- AC1: each exit leaves one row ----------------------------------------------------------

_EXITS = {
    "E5-upstream": (None, list(_MODES)),
    "E6-collect": ("collect", ["stream-single", "stream-chain"]),
    "E7-chain-health": ("health.record", ["buffered-chain", "stream-chain"]),
    "E9-charge": ("charge", list(_MODES)),
    "E10-evaluate": ("action_policy.evaluate_all", list(_MODES)),
    "E10-apply": ("tool_release.apply_decisions", list(_MODES)),
    "E12-output-redaction": ("_redact", list(_MODES)),
    "E12-notes": ("tool_release.content_with_notes", list(_MODES)),
    "E14-row-arguments": ("_merge_ignored_params", list(_MODES)),
}


@pytest.mark.parametrize(
    "exit_name, mode", [(name, mode) for name, (_, modes) in _EXITS.items() for mode in modes]
)
def test_each_exit_after_the_call_leaves_one_row(plain, monkeypatch, caplog, exit_name, mode):
    boom = _Boom(_CANARY)
    target = _EXITS[exit_name][0]
    if target == "_redact":
        _redact_raises_on_the_answer(monkeypatch, boom)
    elif target is not None:
        owner = query_pipeline
        *path, name = target.split(".")
        for part in path:
            owner = getattr(owner, part)
        monkeypatch.setattr(owner, name, _raiser(boom))
    before = _last_audit_id()

    with pytest.raises(_Boom) as caught:
        _go(mode, fail=boom if target is None else None)

    assert caught.value is boom
    rows = _audit_rows_since(before)
    (row,) = rows
    model, streamed = _MODES[mode]
    assert (row.success, row.error_message) == (False, _PREFIX + "_Boom")
    assert (row.attempt, row.route_model, row.model_used) == (1, model, model)
    assert row.request_id and row.user_id == _JUAN.user_id
    assert row.streamed_realtime is streamed and row.stream_state is None
    _no_canary(rows, caplog)


@pytest.mark.parametrize("error", [RuntimeError, StorageError], ids=["bug", "statement"])
@pytest.mark.parametrize("row", ["E13-failure-row", "E14-success-row"])
@pytest.mark.parametrize("mode", list(_MODES))
def test_a_final_row_write_that_fails_is_retried_as_the_last_resort_row(
    plain, monkeypatch, caplog, mode, row, error
):
    fault = error(_CANARY)
    inserts = _inserts(monkeypatch, fault, times=1)
    before = _last_audit_id()

    with pytest.raises(error) as caught:
        _go(mode, fail=_503() if row == "E13-failure-row" else None, tools=False)

    assert caught.value is fault and len(inserts) == 2
    rows = _audit_rows_since(before)
    (written,) = rows
    assert (written.success, written.error_message) == (False, _PREFIX + error.__name__)
    assert written.attempt == 1 and written.response_hash is None
    _no_canary(rows, caplog)


# --- AC5: a refused record, or a row already there ------------------------------------------


@pytest.mark.parametrize(
    "tools, fail, raised",
    [
        (False, None, AuditUnavailableError),
        (True, None, query_pipeline.ActionAuditError),  # E15
        (False, _503, AuditUnavailableError),
    ],
    ids=["success-row", "success-row-with-decisions", "failure-row"],
)
@pytest.mark.parametrize("mode", ["buffered-single", "stream-single"])
def test_a_refused_record_gets_no_second_row(plain, monkeypatch, mode, tools, fail, raised):
    inserts = _inserts(monkeypatch, AuditUnavailableError("journal full"))
    before = _last_audit_id()

    with pytest.raises(raised):
        _go(mode, fail=fail() if fail else None, tools=tools)

    assert len(inserts) == 1 and _audit_rows_since(before) == []


@pytest.mark.parametrize(
    "target",
    ["action_audit.record", "_store_embedding", "QuerySuccessResponse"],
    ids=["E17-decisions", "E18-embedding", "E18-response"],
)
@pytest.mark.parametrize("mode", list(_MODES))
def test_exits_after_the_success_row_add_nothing(plain, monkeypatch, mode, target):
    boom = _Boom(_CANARY)
    owner = query_pipeline
    *path, name = target.split(".")
    for part in path:
        owner = getattr(owner, part)
    monkeypatch.setattr(owner, name, _raiser(boom))
    before = _last_audit_id()

    with pytest.raises(_Boom) as caught:
        _go(mode)

    assert caught.value is boom
    (row,) = _audit_rows_since(before)
    assert (row.success, row.error_message) == (True, None)


@pytest.mark.parametrize("mode", list(_MODES))
def test_handled_paths_write_no_second_row(plain, monkeypatch, mode):
    model = _MODES[mode][0]
    attempts = [(1, False), (2, False)] if model == "a/m" else [(1, False)]

    before = _last_audit_id()
    with pytest.raises(UpstreamError):  # E1, E2
        _go(mode, fail=_503(), tools=False)
    rows = _audit_rows_since(before)
    assert [(r.attempt, r.success) for r in rows] == attempts
    assert all(r.error_message == "unavailable" for r in rows[:1])

    with monkeypatch.context() as patch:  # E11
        _redact_raises_on_the_answer(patch, PiiRedactorError("redactor"))
        before = _last_audit_id()
        with pytest.raises(PiiRedactorError):
            _go(mode, prompt="another", tools=False)
        (row,) = _audit_rows_since(before)
        assert (row.attempt, row.success, row.error_message) == (1, False, "redactor")

    _go(mode, prompt="asked twice", tools=False)
    before = _last_audit_id()
    held = _go(mode, prompt="asked twice", tools=False)  # a refusal: no call was made
    assert isinstance(held, QueryBlockedDuplicateResponse)
    assert len(_audit_rows_since(before)) == 1


@pytest.mark.parametrize("target", ["_prepare_input", "get_pii_policy"])
@pytest.mark.parametrize("mode", list(_MODES))
def test_no_row_before_the_first_call(plain, monkeypatch, mode, target):
    boom = _Boom(_CANARY)
    monkeypatch.setattr(query_pipeline, target, _raiser(boom))
    before = _last_audit_id()

    with pytest.raises(_Boom):
        _go(mode)

    assert _audit_rows_since(before) == []


# --- AC2: the open row is closed ------------------------------------------------------------


@pytest.mark.parametrize("write_ahead", [True, False], ids=["switch-on", "switch-off"])
@pytest.mark.parametrize("mode", ["stream-single", "stream-chain"])
def test_unmapped_mid_stream_error_closes_the_open_row(
    plain, monkeypatch, caplog, mode, write_ahead
):
    monkeypatch.setattr(settings, "AUDIT_STREAM_WRITE_AHEAD", write_ahead)
    charges = []
    monkeypatch.setattr(query_pipeline, "charge", lambda *a: charges.append(a))
    inserts = _inserts(monkeypatch)
    boom, rec, before = _Boom(_CANARY), _Recorder(), _last_audit_id()

    with pytest.raises(_Boom) as caught:
        _go(mode, fail=boom, rec=rec)

    assert caught.value is boom and rec.of("content") == ["answer. "]
    rows = _audit_rows_since(before)
    (row,) = rows
    assert (row.success, row.error_message) == (False, _PREFIX + "_Boom")
    assert row.stream_state == ("closed" if write_ahead else None)
    assert [e.stream_state for e in inserts] == (
        ["open", "closed"] if write_ahead else [None]
    )
    assert len({e.write_id for e in inserts}) == 1
    assert len(charges) == 1 and charges[0][4] > 0  # the released text, once
    _no_canary(rows, caplog)


@pytest.mark.parametrize("mode", list(_MODES))
def test_an_unexpected_error_with_nothing_released_charges_nothing(plain, monkeypatch, mode):
    charges = []
    monkeypatch.setattr(query_pipeline, "charge", lambda *a: charges.append(a))
    model, streamed = _MODES[mode]
    boom = _Boom(_CANARY)

    def stream(messages, model, api_key=None, **kw):
        raise boom
        yield  # a generator that fails before its first event

    with pytest.raises(_Boom):
        run_conversation(
            _JUAN, [Message("user", "hello world")], "pytest/last", model, None,
            call_openrouter=_raiser(boom), stream_upstream=stream,
            ingress="chat", profile="chat", sink=_Recorder() if streamed else None,
        )

    assert charges == []


def test_a_charge_that_fails_does_not_replace_the_error(plain, monkeypatch, caplog):
    monkeypatch.setattr(query_pipeline, "charge", _raiser(RuntimeError("CANARY-charge")))
    boom, before = _Boom(_CANARY), _last_audit_id()

    with pytest.raises(_Boom) as caught:
        _go("stream-single", fail=boom)

    assert caught.value is boom
    (row,) = _audit_rows_since(before)
    assert row.error_message == _PREFIX + "_Boom"
    assert "charge of a released stream failed" in caplog.text
    assert "CANARY" not in caplog.text


# --- AC3: the second attempt of a chain -----------------------------------------------------


@pytest.mark.parametrize("mode", ["buffered-chain", "stream-chain"])
def test_chain_second_attempt_gets_its_own_row(plain, monkeypatch, caplog, mode):
    boom, before = _Boom(_CANARY), _last_audit_id()

    def stream(messages, model, api_key=None, **kw):
        raise _503() if model == "a/m" else boom
        yield

    def answer(messages, model="gpt-4", api_key=None, **kw):
        raise _503() if model == "a/m" else boom

    with pytest.raises(_Boom) as caught:
        run_conversation(
            _JUAN, [Message("user", "hello world")], "pytest/last", "a/m", None,
            call_openrouter=answer, stream_upstream=stream, ingress="chat",
            profile="chat", sink=_Recorder() if _MODES[mode][1] else None,
        )

    assert caught.value is boom
    rows = _audit_rows_since(before)
    assert [(r.attempt, r.success, r.route_model, r.error_message) for r in rows] == [
        (1, False, "a/m", "unavailable"),
        (2, False, "b/m", _PREFIX + "_Boom"),
    ]
    assert rows[0].request_id == rows[1].request_id
    _no_canary(rows, caplog)


# --- AC4: a fault inside the arm ------------------------------------------------------------


@pytest.mark.parametrize("mode", list(_MODES))
def test_a_failure_in_the_arm_is_logged_and_the_original_leaves(
    plain, monkeypatch, caplog, mode
):
    inserts = _inserts(monkeypatch, RuntimeError("CANARY-arm"))
    cause = ValueError("CANARY-cause")
    boom = _Boom(_CANARY)
    boom.__cause__ = cause
    before = _last_audit_id()

    with pytest.raises(_Boom) as caught:
        _go(mode, fail=boom)

    assert caught.value is boom and boom.__cause__ is cause
    assert len(inserts) == 1 and _audit_rows_since(before) == []
    (record,) = [r for r in caplog.records if "last-resort" in r.getMessage()]
    assert record.levelname == "ERROR" and record.exc_info is None
    assert record.getMessage().endswith("error=RuntimeError")
    assert "CANARY" not in caplog.text


@pytest.mark.parametrize("error", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("mode", list(_MODES))
def test_base_exception_gets_a_row(plain, mode, error):
    stop, before = error(), _last_audit_id()

    with pytest.raises(error) as caught:
        _go(mode, fail=stop)

    assert caught.value is stop
    (row,) = _audit_rows_since(before)
    assert (row.success, row.error_message) == (False, _PREFIX + error.__name__)


# --- end to end -----------------------------------------------------------------------------


def test_v1_an_unmapped_mid_stream_error_is_an_sse_error_and_one_row(setup, v1, caplog):
    before = _last_audit_id()

    response = v1(_Streams({"a/m": ([TextDelta("partial ")], _Boom(_CANARY))}))

    assert response.status_code == 200
    assert "partial" in response.text and "internal_error" in response.text
    assert "CANARY" not in response.text
    rows = _audit_rows_since(before)
    (row,) = rows
    assert (row.success, row.ingress, row.error_message) == (False, "v1", _PREFIX + "_Boom")
