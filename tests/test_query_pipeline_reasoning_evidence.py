"""PRD-025 STORY-008: the reasoning hash and length on the row (F5, D9).

    AC1  real time: the SHA-256 and length of the concatenated text the sink received
    AC2  buffered: both describe the redacted reasoning that is returned
    AC3  nothing delivered: both NULL
    AC4  a fault after a release: what was delivered, on the releasing attempt only
    AC5  the text is in no row, journal line or log

Every expected value is computed from what the recorder received, never from the
input. The registry, chains and stubs are
`tests/test_query_pipeline_chain_stream.py`'s: `b/m` takes the single call, `a/m`
walks `a/m` then `b/m`.
"""

import asyncio
import functools
import hashlib
import json
import logging
import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest
from fastapi.testclient import TestClient

import app.services.authz as authz
import app.services.query_pipeline as query_pipeline
from app.config import settings
from app.db.database import get_connection
from app.db.errors import StorageUnavailableError
from app.main import app
from app.services.delivery import QueueSink
from app.services.openrouter_client import OpenRouterError
from app.services.pii_redactor import PiiRedactorError
from app.services.query_pipeline import run_conversation
from app.services.upstream import Finish, ReasoningDelta, TextDelta
from tests._providers import chains_file, provider_file  # noqa: F401  (fixtures)
from tests.test_audit_characterization import _audit_rows_since, _last_audit_id
from tests.test_query_pipeline_chain_stream import (  # noqa: F401  (fixtures)
    _503,
    _RT,
    _RV,
    _SUBMIT,
    _TOKEN,
    _USAGE,
    _Recorder,
    _Streams,
    _health,
    _run,
    setup,
)
from tests.test_query_pipeline_write_ahead import (  # noqa: F401  (fixtures)
    _count_inserts,
    _fail_inserts,
    journal,
)

_DONE = [Finish("stop"), _USAGE]
_THINK = [
    ReasoningDelta("First I write to ana@example.com. "),
    ReasoningDelta("Then I check the second point. "),
    ReasoningDelta("Then a third one. "),
    ReasoningDelta("and a tail with no sentence break"),
]
_ANSWER = [TextDelta("The answer. ")]
_MARKER = "ZEBRAQUARTZ"


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _evidence(row):
    return row.reasoning_hash, row.reasoning_chars


def _delivered(rec):
    """What the row must say for a sink that received these reasoning texts."""
    text = "".join(rec.of("reasoning"))
    assert text, "the test needs reasoning to have been delivered"
    return _sha(text), len(text)


def _one_row(before):
    (row,) = _audit_rows_since(before)
    return row


def _grant(monkeypatch, *permissions):
    monkeypatch.setattr(authz, "ROLE_PERMISSIONS", {"user": set(permissions)})


def _script(events, then=None):
    return _Streams({"a/m": (events, then), "b/m": (events, then)})


def _fail_response_redaction(monkeypatch):
    """Step 8's redaction of the reply fails; step 6's, on the prompt, does not."""
    real = query_pipeline._redact

    def redact(text, policy):
        if text == "hello world":
            return real(text, policy)
        raise PiiRedactorError("output redaction failed")

    monkeypatch.setattr(query_pipeline, "_redact", redact)


# --- AC1: real time ----------------------------------------------------------------------


def test_realtime_row_hashes_what_the_sink_received(setup):
    before, rec = _last_audit_id(), _Recorder()

    _run(_script([*_THINK, *_ANSWER, *_DONE]), model="b/m", rec=rec)

    row = _one_row(before)
    assert _evidence(row) == _delivered(rec)
    assert len(rec.of("reasoning")) >= 2  # released as it went, then the gate's remainder
    assert rec.of("reasoning")[-1].endswith("no sentence break")
    raw = "".join(e.text for e in _THINK)
    assert "ana@example.com" not in "".join(rec.of("reasoning"))
    assert row.reasoning_hash != _sha(raw)
    assert row.reasoning_shown is True


def test_the_close_fills_the_open_rows_evidence(setup, monkeypatch):
    monkeypatch.setattr(settings, "AUDIT_STREAM_WRITE_AHEAD", True)
    inserts = _count_inserts(monkeypatch)
    before, rec = _last_audit_id(), _Recorder()

    _run(_script([*_THINK, *_ANSWER, *_DONE]), model="b/m", rec=rec)

    assert [(e.stream_state, e.reasoning_hash is None) for e in inserts] == [
        ("open", True), ("closed", False),
    ]
    row = _one_row(before)
    assert row.stream_state == "closed" and _evidence(row) == _delivered(rec)


# --- AC2: buffered -----------------------------------------------------------------------


def test_buffered_row_hashes_the_returned_reasoning(setup, monkeypatch):
    _grant(monkeypatch, _SUBMIT, _RV)
    before, rec = _last_audit_id(), _Recorder()

    result = _run(_script([*_THINK, *_ANSWER, *_DONE]), model="b/m", rec=rec)

    assert rec.of("reasoning") == []
    assert result.reasoning and "ana@example.com" not in result.reasoning
    row = _one_row(before)
    assert _evidence(row) == (_sha(result.reasoning), len(result.reasoning))
    assert row.streamed_realtime is False and row.reasoning_shown is True


# --- AC3: nothing delivered ----------------------------------------------------------------


@pytest.mark.parametrize("case", ["no-reasoning", "no-view", "buffered-step-8-failure"])
def test_no_delivery_is_null(setup, monkeypatch, case):
    events = [*_THINK, *_ANSWER, *_DONE]
    if case == "no-reasoning":
        events = [*_ANSWER, *_DONE]
    elif case == "no-view":
        _grant(monkeypatch, _SUBMIT, _RT)
    else:
        _grant(monkeypatch, _SUBMIT, _RV)  # collected, but the response never leaves
        _fail_response_redaction(monkeypatch)
    before, rec = _last_audit_id(), _Recorder()

    if case == "buffered-step-8-failure":
        with pytest.raises(PiiRedactorError):
            _run(_script(events), model="b/m", rec=rec)
    else:
        _run(_script(events), model="b/m", rec=rec)

    assert rec.of("reasoning") == []
    row = _one_row(before)
    assert _evidence(row) == (None, None)
    assert row.reasoning_shown is False


# --- AC4: a fault after a release ------------------------------------------------------------


@pytest.mark.parametrize(
    "case, model",
    [("provider-single", "b/m"), ("provider-chain", "a/m"), ("gate-chain", "a/m")],
)
def test_a_fault_after_release_records_what_was_delivered(setup, monkeypatch, case, model):
    events, then, raised = list(_THINK), _503(), OpenRouterError
    if case == "gate-chain":
        real_feed = query_pipeline.OutputGate.feed

        def feed(self, text):
            if "BOOM" in text:
                raise PiiRedactorError("redactor down")
            return real_feed(self, text)

        monkeypatch.setattr(query_pipeline.OutputGate, "feed", feed)
        events, then, raised = [*_THINK, TextDelta("BOOM. "), *_DONE], None, PiiRedactorError
    before, rec = _last_audit_id(), _Recorder()
    streams = _script(events, then)

    with pytest.raises(raised):
        _run(streams, model=model, rec=rec)

    assert len(streams.models) == 1
    row = _one_row(before)
    assert row.success is False and row.reasoning_shown is True
    assert _evidence(row) == _delivered(rec)


def test_a_realtime_step_8_failure_records_what_was_delivered(setup, monkeypatch):
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", False)  # no gate: step 8 redacts
    _fail_response_redaction(monkeypatch)
    before, rec = _last_audit_id(), _Recorder()

    with pytest.raises(PiiRedactorError):
        _run(_script([*_THINK, *_ANSWER, *_DONE]), model="b/m", rec=rec)

    row = _one_row(before)
    assert row.success is False and _evidence(row) == _delivered(rec)


def test_an_earlier_attempt_has_no_evidence(setup):
    # Without a sentence break the gate holds the primary's reasoning: nothing released.
    streams = _Streams({
        "a/m": ([ReasoningDelta("the primary thought with no boundary")], _503()),
        "b/m": ([*_THINK, *_ANSWER, *_DONE], None),
    })
    before, rec = _last_audit_id(), _Recorder()

    _run(streams, rec=rec)

    failed, answered = _audit_rows_since(before)
    assert _evidence(failed) == (None, None)
    assert _evidence(answered) == _delivered(rec)
    assert "primary" not in "".join(rec.of("reasoning"))


# --- what was handed over, whatever the sink did with it ----------------------------------------


class _Raising(_Recorder):
    def reasoning(self, text):
        super().reasoning(text)
        raise RuntimeError("sink down")


class _Closed(QueueSink):
    def __init__(self, loop):
        super().__init__(loop)
        self.handed = []
        self.close()

    def reasoning(self, text):
        self.handed.append(text)
        super().reasoning(text)


@pytest.mark.parametrize("kind", ["raising", "closed"])
def test_a_sink_that_fails_or_is_closed_still_counts(setup, kind):
    loop = asyncio.new_event_loop()
    try:
        sink = _Raising() if kind == "raising" else _Closed(loop)
        before = _last_audit_id()

        _run(_script([*_THINK, *_ANSWER, *_DONE]), model="b/m", rec=sink)
    finally:
        loop.close()

    text = "".join(sink.of("reasoning") if kind == "raising" else sink.handed)
    assert text
    row = _one_row(before)
    assert _evidence(row) == (_sha(text), len(text)) and row.reasoning_shown is True


def test_a_split_or_lone_surrogate_keeps_the_row(setup, monkeypatch):
    evidence = query_pipeline._reasoning_evidence
    assert evidence("a\ud83d" + "\ude00b") == evidence("a\U0001f600b")
    assert evidence("a\U0001f600b") == {
        "reasoning_hash": _sha("a\U0001f600b"), "reasoning_chars": 3,
    }
    assert evidence("\ud83d")["reasoning_hash"] == _sha("\ufffd")

    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", False)  # released delta by delta
    before = _last_audit_id()
    events = [ReasoningDelta("a \ud83d"), ReasoningDelta("\ude00 b."), *_ANSWER, *_DONE]

    _run(_script(events), model="b/m")

    whole = "a \U0001f600 b."
    assert _evidence(_one_row(before)) == (_sha(whole), len(whole))


# --- AC5: the text is nowhere -------------------------------------------------------------------


def _all_cells():
    with get_connection() as conn:
        return [str(v) for row in conn.execute("SELECT * FROM audit_logs") for v in dict(row).values()]


@pytest.mark.parametrize("realtime", [True, False], ids=["realtime", "buffered"])
def test_the_reasoning_text_is_nowhere(setup, monkeypatch, caplog, journal, tmp_path, realtime):
    monkeypatch.setattr(settings, "AUDIT_STREAM_WRITE_AHEAD", True)
    if not realtime:
        _grant(monkeypatch, _SUBMIT, _RV)
    caplog.set_level(logging.DEBUG)
    events = [ReasoningDelta(f"I think about {_MARKER}. "), *_ANSWER, *_DONE]

    def run(prompt):
        rec = _Recorder()
        result = _run(_script(events), model="b/m", rec=rec, prompt=prompt)
        text = "".join(rec.of("reasoning")) if realtime else result.reasoning
        assert _MARKER in text  # it was delivered, so there was something to leak
        return _sha(text)

    run("first question")
    # A second request with the closing insert failing: it is journaled.
    _fail_inserts(monkeypatch, StorageUnavailableError("outage", 7), (None, "closed"))
    expected = run("second question")  # another prompt: not a duplicate of the first

    (entry,) = journal.pending()
    assert entry.audit.reasoning_hash == expected
    files = [p.read_bytes() for p in (tmp_path / "buf").rglob("*") if p.is_file()]
    assert any(expected.encode() in data for data in files)
    assert not any(_MARKER.encode() in data for data in files)
    cells = _all_cells()
    assert cells and not any(_MARKER in cell for cell in cells)
    assert _MARKER not in caplog.text


# --- end to end over /v1 --------------------------------------------------------------------


@pytest.mark.parametrize("stream", [True, False], ids=["stream", "whole"])
def test_v1_row_hashes_the_reasoning_the_client_received(setup, monkeypatch, stream):
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", False)
    monkeypatch.setattr(settings, "STREAM_COALESCE_MS", 0)
    monkeypatch.setattr(
        "app.routers.v1.run_conversation",
        functools.partial(run_conversation, stream_upstream=_script([*_THINK, *_ANSWER, *_DONE])),
    )
    before = _last_audit_id()

    response = TestClient(app, headers={"Authorization": f"Bearer {_TOKEN}"}).post(
        "/v1/chat/completions",
        json={"model": "a/m", "stream": stream, "messages": [{"role": "user", "content": "hi"}]},
    )

    assert response.status_code == 200, response.text
    if stream:
        chunks = [
            json.loads(line[len("data: "):])
            for line in response.text.splitlines()
            if line.startswith("data: ") and line != "data: [DONE]"
        ]
        received = "".join(
            choice["delta"].get("reasoning_content") or ""
            for c in chunks
            for choice in c.get("choices", [])
        )
    else:
        received = response.json()["choices"][0]["message"]["reasoning_content"]
    assert received
    assert _evidence(_one_row(before)) == (_sha(received), len(received))
