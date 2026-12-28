"""PRD-025 STORY-006: the write-ahead row before the first real-time release (D1-D3, F1).

    AC1  the `open` row is committed or journaled before the first release, once
    AC2  a row that cannot be recorded releases nothing, on `/v1` too
    AC4  a failure after the release closes the row; earlier attempts stay NULL
    AC5  every row written after the open one carries the closing fields
    AC6  off, buffered and progress-only write what they wrote before

The column-by-column comparison with the switch off (AC3) is
`tests/test_audit_write_ahead_differential.py`. The registry, chains and stubs are
`tests/test_query_pipeline_chain_stream.py`'s: `b/m` takes the single call, `a/m`
walks `a/m` then `b/m`.
"""

import ast
import asyncio
import functools
import inspect
import json
import os
import socket
import threading

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import httpx
import pytest

import app.services.action_audit as action_audit
import app.services.audit_logger as audit_logger
import app.services.authz as authz
import app.services.query_pipeline as query_pipeline
from app.config import settings
from app.db import audit_journal
from app.db.errors import (
    AuditUnavailableError,
    StorageError,
    StorageUnavailableError,
    WriteAheadError,
)
from app.db.journal_drainer import drain_once
from app.models.messages import Message
from app.models.schemas import QueryBlockedDuplicateResponse, QuerySuccessResponse
from app.services import provider_registry
from app.services.delivery import QueueSink
from app.services.openrouter_client import OpenRouterResult
from app.services.pii_redactor import PiiRedactorError
from app.services.query_pipeline import run_conversation
from app.services.upstream import (
    Finish,
    OpenAICompatibleAdapter,
    ReasoningDelta,
    TextDelta,
    ToolCallDelta,
    ToolParams,
    UpstreamError,
    UpstreamRequest,
)
from app.services.upstream.anthropic import AnthropicAdapter
from tests._providers import chains_file, provider_file  # noqa: F401  (fixtures)
from tests.test_anthropic_stream import _FakeClient, _end, _req, _start, _text_block
from tests.test_anthropic_stream import _provider as _anthropic_provider
from tests.test_audit_characterization import _audit_rows_since, _last_audit_id
from tests.test_query_pipeline_chain_stream import (  # noqa: F401  (fixtures)
    _503,
    _JUAN,
    _OK,
    _USAGE,
    _Recorder,
    _Streams,
    _health,
    _run,
    setup,
    v1,
)

_WAIT = 10.0
# Released on receipt when nothing gates it; held to the end when a gate does.
_SHORT = "hi"
_LONG = "This is one sentence of the answer. " * 12
_STATEMENT = "statement fault CANARY-driver-text"


@pytest.fixture
def on(setup, monkeypatch):
    monkeypatch.setattr(settings, "AUDIT_STREAM_WRITE_AHEAD", True)


@pytest.fixture
def raw(on, monkeypatch):
    """No content gate: a delta is released as it arrives."""
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", False)


@pytest.fixture
def journal(tmp_path):
    opened = audit_journal.open_journal(str(tmp_path / "buf"), 1 << 20, 2)
    yield opened
    audit_journal.close_journal()


def _fail_inserts(monkeypatch, exc, states=("open",)):
    """The insert of a row in one of `states` raises `exc`; every other row lands."""
    real = audit_logger.insert_audit_log

    def insert(entry):
        if entry.stream_state in states:
            raise exc
        return real(entry)

    monkeypatch.setattr(audit_logger, "insert_audit_log", insert)


def _count_inserts(monkeypatch):
    seen = []
    real = audit_logger.insert_audit_log

    def insert(entry):
        seen.append(entry)
        return real(entry)

    monkeypatch.setattr(audit_logger, "insert_audit_log", insert)
    return seen


class _Kept:
    """A `stream_upstream` stub that keeps its generators, so only a `close()` ends one."""

    def __init__(self, events):
        self.events, self.generators, self.models, self.exhausted = events, [], [], False

    def __call__(self, messages, model, api_key=None, **kw):
        def generate():
            yield from self.events
            self.exhausted = True

        self.models.append(model)
        self.generators.append(generate())
        return self.generators[-1]


# --- AC1: the order, the fields, once ---------------------------------------------------


@pytest.mark.parametrize(
    "pii, events, first, after_stream",
    [
        (False, [TextDelta(_SHORT), TextDelta(" there")], "content", False),
        (False, [ReasoningDelta(_LONG), TextDelta(_SHORT)], "reasoning", False),
        (True, [ReasoningDelta(_SHORT), TextDelta(_SHORT)], "reasoning", True),
        (True, [TextDelta(_SHORT)], "content", True),
    ],
    ids=["content-delta", "reasoning-delta", "reasoning-remainder", "content-remainder"],
)
def test_the_open_row_is_committed_before_the_first_release(
    on, monkeypatch, pii, events, first, after_stream
):
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", pii)
    before = _last_audit_id()
    streams = _Kept([*events, Finish("stop"), _USAGE])
    inserts = _count_inserts(monkeypatch)
    seen = []

    class _Peek(_Recorder):
        def _peek(self, kind):
            if not seen:
                seen.append((kind, streams.exhausted, _audit_rows_since(before)))

        def content(self, text):
            self._peek("content")
            super().content(text)

        def reasoning(self, text):
            self._peek("reasoning")
            super().reasoning(text)

    result = _run(streams, model="b/m", rec=_Peek())

    ((kind, exhausted, rows),) = seen
    assert (kind, exhausted) == (first, after_stream)  # the release site under test
    (row,) = rows  # committed: read on another connection
    assert (row.stream_state, row.success) == ("open", False)
    assert row.streamed_realtime is True and row.reasoning_shown is (first == "reasoning")
    assert row.completion_id.startswith("chatcmpl-harness-rt-")
    assert (row.attempt, row.route_model, row.model_used) == (1, "b/m", "b/m")
    assert (row.user_id, row.device, row.ingress) == (_JUAN.user_id, "pytest/stream", "chat")
    assert row.prompt_preview == "hello world" and row.dedup_key and row.request_id
    assert row.provider == "b" and row.profile == "chat" and row.message_count == 1
    assert row.released_at == row.timestamp
    assert row.stream_owner == f"{socket.gethostname()}:{os.getpid()}"
    assert row.response_hash is None and row.tokens_used is None and row.fallback_reason is None
    # Written once, then closed under the same key.
    assert [e.stream_state for e in inserts] == ["open", "closed"]
    assert inserts[0].write_id == inserts[1].write_id == result.audit_ref
    (closed,) = _audit_rows_since(before)
    assert (closed.id, closed.stream_state, closed.success) == (result.audit_id, "closed", True)
    assert (closed.released_at, closed.stream_owner) == (row.released_at, row.stream_owner)


def test_many_deltas_write_one_open_row(raw, monkeypatch):
    inserts = _count_inserts(monkeypatch)
    events = [ReasoningDelta(_LONG), *[TextDelta("word ")] * 20, Finish("stop"), _USAGE]

    _run(_Kept(events), model="b/m")

    assert [e.stream_state for e in inserts] == ["open", "closed"]


def test_a_stream_that_releases_nothing_keeps_a_null_state(on):
    before, rec = _last_audit_id(), _Recorder()
    streams = _Kept([ToolCallDelta(0, "c1", "read", '{"path": "a"}'), Finish("tool_calls"), _USAGE])

    _run_tools(streams, rec)

    assert rec.of("content") == [] and rec.of("reasoning") == []
    (row,) = _audit_rows_since(before)
    assert (row.stream_state, row.released_at, row.stream_owner) == (None, None, None)


def _run_tools(streams, rec):
    return run_conversation(
        _JUAN, [Message("user", "hello world")], "pytest/stream", "b/m", None,
        stream_upstream=streams, ingress="chat", profile="chat", sink=rec,
        tools=ToolParams(
            tools=({"type": "function", "function": {"name": "read"}},), tool_choice=None
        ),
    )


# --- AC2: no record, no release ---------------------------------------------------------


@pytest.mark.parametrize("path", ["single", "chain", "remainder"])
@pytest.mark.parametrize("failure", ["journal-full", "statement"])
def test_a_row_that_cannot_be_recorded_releases_nothing(
    on, monkeypatch, tmp_path, caplog, failure, path
):
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", path == "remainder")
    charges = []
    monkeypatch.setattr(query_pipeline, "charge", lambda *a: charges.append(a))
    exc = (
        StorageUnavailableError("outage", 7) if failure == "journal-full"
        else StorageError(_STATEMENT)
    )
    _fail_inserts(monkeypatch, exc)
    if failure == "journal-full":
        # Admission (PRD-018 D10) would refuse a journal this small before step 2.
        monkeypatch.setattr(audit_journal, "check_admission_headroom", lambda: None)
        audit_journal.open_journal(str(tmp_path / "tiny"), 1, 2)
    before, rec = _last_audit_id(), _Recorder()
    streams = _Kept([TextDelta(_SHORT), TextDelta(" there"), Finish("stop"), _USAGE])

    try:
        with pytest.raises(WriteAheadError):
            _run(streams, model="a/m" if path == "chain" else "b/m", rec=rec)
    finally:
        audit_journal.close_journal()

    assert rec.of("content") == [] and rec.of("reasoning") == []
    assert charges == [] and _audit_rows_since(before) == []
    assert len(streams.models) == 1  # no fallback
    assert streams.generators[0].gi_frame is None  # closed, though still referenced
    assert "write-ahead row not recorded" in caplog.text
    assert "CANARY" not in caplog.text


def test_a_journaled_open_row_releases_and_drains_to_one_closed_row(raw, monkeypatch, journal):
    """The second identical prompt during the stream is not held by the pending
    entry, and the close supersedes it (D4, D6)."""
    real = audit_logger.insert_audit_log
    _fail_inserts(monkeypatch, StorageUnavailableError("outage", 7), ("open", "closed"))
    released, resume = threading.Event(), threading.Event()
    outcome = []

    def streams(messages, model, api_key=None, **kw):
        yield TextDelta("first. ")
        released.set()
        assert resume.wait(_WAIT)
        yield Finish("stop")
        yield _USAGE

    before = _last_audit_id()
    thread = threading.Thread(target=lambda: outcome.append(_run(streams, model="b/m")))
    thread.start()
    try:
        assert released.wait(_WAIT)
        (pending,) = journal.pending()
        assert pending.audit.stream_state == "open"

        second = _buffered(model="b/m")

        assert isinstance(second, QuerySuccessResponse)
    finally:
        resume.set()
        thread.join(_WAIT)

    (first,) = outcome
    assert first.audit_id is None
    (entry,) = journal.pending()
    assert entry.write_id == pending.write_id and entry.audit.stream_state == "closed"

    monkeypatch.setattr(audit_logger, "insert_audit_log", real)
    drain_once(journal)

    assert journal.pending() == []
    rows = [r for r in _audit_rows_since(before) if r.write_id == pending.write_id]
    assert [(r.stream_state, r.success) for r in rows] == [("closed", True)]


def _buffered(*, model, upstream=None):
    def answer(messages, model="gpt-4", api_key=None, **kw):
        return OpenRouterResult(response="buffered", model_used=model, tokens_used=3)

    return run_conversation(
        _JUAN, [Message("user", "hello world")], "pytest/second", model, None,
        call_openrouter=upstream or answer, ingress="chat", profile="chat",
    )


def test_an_open_row_is_never_a_prior_query_and_its_close_is(raw):
    released, resume = threading.Event(), threading.Event()
    outcome, asked = [], []

    def streams(messages, model, api_key=None, **kw):
        yield TextDelta("first. ")
        released.set()
        assert resume.wait(_WAIT)
        yield Finish("stop")
        yield _USAGE

    def failing(messages, model="gpt-4", api_key=None, **kw):
        asked.append(model)
        raise _503()

    thread = threading.Thread(target=lambda: outcome.append(_run(streams, model="b/m")))
    thread.start()
    try:
        assert released.wait(_WAIT)
        with pytest.raises(UpstreamError):
            _buffered(model="b/m", upstream=failing)
        assert asked == ["b/m"]  # not held: it reached the model
    finally:
        resume.set()
        thread.join(_WAIT)

    assert isinstance(outcome[0], QuerySuccessResponse)
    assert isinstance(_buffered(model="b/m"), QueryBlockedDuplicateResponse)


class _Bytes(httpx.SyncByteStream):
    def __init__(self):
        self.closed = False

    def __iter__(self):
        for text in ("one ", "two "):
            chunk = {"choices": [{"index": 0, "delta": {"content": text}, "finish_reason": None}]}
            yield f"data: {json.dumps(chunk)}\n\n".encode()

    def close(self):
        self.closed = True


@pytest.mark.parametrize("kind", ["openai_compatible", "anthropic"])
def test_a_refused_write_ahead_closes_the_adapters_response(raw, monkeypatch, kind):
    _fail_inserts(monkeypatch, StorageError(_STATEMENT))
    if kind == "anthropic":
        client = _FakeClient([_start(), *_text_block(0, "one ", "two "), *_end()])
        adapter = AnthropicAdapter(_anthropic_provider(), sdk_client=client)
        request = _req()
    else:
        body = _Bytes()
        adapter = OpenAICompatibleAdapter(
            provider_registry.current().providers[1],
            httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=body))),
        )
        request = UpstreamRequest([Message("user", "hi")], "up-b")
    kept = []

    def streams(messages, model, api_key=None, **kw):
        kept.append(adapter.stream(request, "k"))
        return kept[-1]

    rec = _Recorder()
    with pytest.raises(WriteAheadError):
        _run(streams, model="b/m", rec=rec)

    assert rec.of("content") == []
    assert client.stream.closed if kind == "anthropic" else body.closed


def test_a_close_that_fails_does_not_replace_the_error(raw, monkeypatch, caplog):
    _fail_inserts(monkeypatch, StorageError(_STATEMENT))

    class _Unclosable:
        def __iter__(self):
            yield TextDelta("one ")

        def close(self):
            raise RuntimeError("CANARY-close")

    with pytest.raises(WriteAheadError):
        _run(lambda *a, **k: _Unclosable(), model="b/m")

    assert "upstream stream close failed: error=RuntimeError" in caplog.text
    assert "CANARY" not in caplog.text


def _data(response):
    return [l[len("data: "):] for l in response.text.splitlines() if l.startswith("data: ")]


def test_v1_sends_the_role_chunk_storage_unavailable_and_done(on, v1, monkeypatch):
    _fail_inserts(monkeypatch, StorageError(_STATEMENT))

    response = v1(_Streams({"a/m": _OK}))

    role, error, done = _data(response)
    assert response.status_code == 200
    assert json.loads(role)["choices"][0]["delta"] == {"role": "assistant", "content": ""}
    assert json.loads(error)["error"]["code"] == "storage_unavailable"
    assert done == "[DONE]" and "CANARY" not in response.text


def test_v1_a_refused_close_still_sends_no_done(on, v1, monkeypatch):
    _fail_inserts(monkeypatch, StorageUnavailableError("outage", 7), ("closed",))

    response = v1(_Streams({"a/m": _OK}))

    assert "clean answer" in response.text
    assert json.loads(_data(response)[-1])["error"]["code"] == "storage_unavailable"
    assert "[DONE]" not in response.text


def test_v1_a_stream_leaves_one_closed_row(on, v1):
    before = _last_audit_id()

    response = v1(_Streams({"a/m": _OK}))

    assert _data(response)[-1] == "[DONE]"
    (row,) = _audit_rows_since(before)
    assert (row.stream_state, row.success, row.ingress) == ("closed", True, "v1")


# --- AC4: every failure after the release closes the row ----------------------------------


def _states(before):
    return [(r.attempt, r.success, r.stream_state) for r in _audit_rows_since(before)]


def test_a_chain_keeps_an_earlier_attempts_row_outside_the_stream_states(raw):
    before = _last_audit_id()

    _run(_Streams({"a/m": ([], _503()), "b/m": _OK}))

    assert _states(before) == [(1, False, None), (2, True, "closed")]


@pytest.mark.parametrize("error", [_503(), PiiRedactorError("gate")], ids=["provider", "gate"])
def test_a_chain_fault_after_the_release_closes_the_row(raw, error):
    before = _last_audit_id()
    streams = _Streams({"a/m": ([TextDelta("partial ")], error)})

    with pytest.raises(type(error)):
        _run(streams)

    assert streams.models == ["a/m"]
    assert _states(before) == [(1, False, "closed")]


def test_mark_audit_log_failed_keeps_a_closed_row_closed(raw, monkeypatch):
    def refuse(*args, **kwargs):
        raise StorageError(_STATEMENT)

    monkeypatch.setattr(action_audit, "record", refuse)
    before = _last_audit_id()
    streams = _Kept(
        [TextDelta("text "), ToolCallDelta(0, "c1", "read", '{"path": "a"}'),
         Finish("tool_calls"), _USAGE]
    )

    with pytest.raises(query_pipeline.ActionAuditError):
        _run_tools(streams, _Recorder())

    (row,) = _audit_rows_since(before)
    assert (row.success, row.stream_state) == (False, "closed")
    assert row.error_message == query_pipeline._ACTION_AUDIT_FAILED


def test_a_sink_closed_mid_stream_still_closes_the_row(raw):
    loop = asyncio.new_event_loop()
    sink = QueueSink(loop)

    def streams(messages, model, api_key=None, **kw):
        yield TextDelta("first ")
        sink.close()
        yield TextDelta("second")
        yield Finish("stop")
        yield _USAGE

    before = _last_audit_id()
    try:
        _run(streams, model="b/m", rec=sink)
    finally:
        loop.close()

    assert _states(before) == [(1, True, "closed")]


def test_an_unexpected_error_after_the_release_closes_the_row(raw):
    before = _last_audit_id()

    with pytest.raises(RuntimeError):
        _run(_Streams({"b/m": ([TextDelta("partial ")], RuntimeError("bug"))}), model="b/m")

    # PRD-025 D8 (STORY-007): the last-resort arm closes the row STORY-006 left open.
    assert _states(before) == [(1, False, "closed")]


# --- AC6: nothing new when the row is not asked for ---------------------------------------


@pytest.mark.parametrize("case", ["switch-off", "buffered", "progress-only"])
def test_no_extra_statement_and_null_columns(setup, monkeypatch, case):
    monkeypatch.setattr(settings, "AUDIT_STREAM_WRITE_AHEAD", case != "switch-off")
    if case == "progress-only":
        monkeypatch.setattr(authz, "ROLE_PERMISSIONS", {"user": {authz.PERMISSION_QUERY_SUBMIT}})
    inserts = _count_inserts(monkeypatch)
    threads = set(threading.enumerate())
    before = _last_audit_id()

    if case == "buffered":
        _buffered(model="b/m")
    else:
        _run(_Kept([TextDelta("answer. "), Finish("stop"), _USAGE]), model="b/m")

    assert len(inserts) == 1
    (row,) = _audit_rows_since(before)
    assert (row.stream_state, row.released_at, row.stream_owner) == (None, None, None)
    assert set(threading.enumerate()) <= threads


# --- AC5: the source guard ----------------------------------------------------------------


def _check_closing_fields(source: str) -> None:
    tree = ast.parse("def _wrap():\n" + "\n".join("    " + line for line in source.splitlines()))
    boundary = next(
        n.lineno for n in ast.walk(tree)
        if isinstance(n, ast.FunctionDef) and n.name == "_log_failed_attempt"
    )
    sites = [
        n for n in ast.walk(tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
        and n.func.id == "log_query" and n.lineno > boundary
    ]
    opening = [
        c for c in sites
        if any(k.arg == "stream_state" and ast.unparse(k.value) == "'open'" for k in c.keywords)
    ]
    assert len(opening) == 1, "exactly one site writes the open row"
    closing = [c for c in sites if c is not opening[0]]
    assert len(closing) == 3
    for call in closing:
        spread = [ast.unparse(k.value) for k in call.keywords if k.arg is None]
        assert "_closing_fields()" in spread, (
            f"log_query at line {call.lineno}: a row written after the open one must "
            "spread `**_closing_fields()` (PRD-025 D2)"
        )


def test_every_row_after_the_open_one_carries_the_closing_fields():
    _check_closing_fields(inspect.getsource(query_pipeline.run_conversation))


@pytest.mark.parametrize("index", [0, 1, 2])
def test_the_guard_fails_when_one_site_drops_the_closing_fields(index):
    parts = inspect.getsource(query_pipeline.run_conversation).split("**_closing_fields(),")
    assert len(parts) == 4
    mutated = parts[0]
    for i, part in enumerate(parts[1:]):
        mutated += ("" if i == index else "**_closing_fields(),") + part

    with pytest.raises(AssertionError, match="_closing_fields"):
        _check_closing_fields(mutated)
