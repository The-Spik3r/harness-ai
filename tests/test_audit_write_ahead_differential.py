"""PRD-025 STORY-006, AC3 and AC4: a closed row is the switch-off row (D2, D13).

Each script runs twice on an empty `audit_logs`, the switch off and then on. The
rows must be equal in every column except the three the write-ahead adds, the
row's own key and instant, and the two ids minted per request.
"""

import dataclasses
import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest

import app.services.query_pipeline as query_pipeline
from app.config import settings
from app.db.database import get_connection
from app.services.pii_redactor import PiiRedactorError
from app.services.stream_redaction import OutputGate
from app.services.upstream import Finish, TextDelta, health
from tests._providers import chains_file, provider_file  # noqa: F401  (fixtures)
from tests.test_audit_characterization import _audit_rows_since
from tests.test_query_pipeline_chain_stream import (  # noqa: F401  (fixtures)
    _503,
    _USAGE,
    _Recorder,
    _Streams,
    _health,
    _run,
    setup,
)

_DIFFERENT = frozenset({
    "id", "released_at", "stream_owner", "stream_state",
    "timestamp", "write_id", "request_id", "completion_id",
})
_RESPONSE = "alpha. beta. "
# Long enough for the content gate to let its first sentences out.
_SENTENCES = [TextDelta("This is one sentence of the answer. ")] * 12
_OK = ([TextDelta("alpha. "), TextDelta("beta. "), Finish("stop"), _USAGE], None)


def _success(monkeypatch):
    return {"b/m": _OK}, "b/m", None


def _provider_fault(monkeypatch):
    return {"b/m": ([TextDelta("partial ")], _503())}, "b/m", Exception


def _gate_fault(monkeypatch):
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", True)
    real = OutputGate.feed
    released = []

    def feed(gate, text):
        if released:
            raise PiiRedactorError("gate broke")
        out = real(gate, text)
        if out:
            released.append(out)
        return out

    monkeypatch.setattr(OutputGate, "feed", feed)
    # Each run starts with nothing released.
    _gate_fault.released = released
    return {"b/m": (_SENTENCES, None)}, "b/m", PiiRedactorError


def _step_8_fault(monkeypatch):
    real = query_pipeline._redact

    def redact(text, policy):
        if text == _RESPONSE:
            raise PiiRedactorError("redaction broke")
        return real(text, policy)

    monkeypatch.setattr(query_pipeline, "_redact", redact)
    return {"b/m": _OK}, "b/m", PiiRedactorError


def _chain_fallback(monkeypatch):
    return {"a/m": ([], _503()), "b/m": _OK}, "a/m", None


def _comparable(row) -> dict:
    return {
        f.name: getattr(row, f.name)
        for f in dataclasses.fields(row)
        if f.name not in _DIFFERENT
    }


@pytest.mark.parametrize(
    "script",
    [_success, _provider_fault, _gate_fault, _step_8_fault, _chain_fallback],
    ids=["success", "provider-fault", "gate-fault", "step-8-fault", "chain-fallback"],
)
def test_the_closed_row_equals_the_switch_off_row(setup, monkeypatch, script):
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", False)
    scripts, model, error = script(monkeypatch)

    def run(write_ahead):
        monkeypatch.setattr(settings, "AUDIT_STREAM_WRITE_AHEAD", write_ahead)
        with get_connection() as conn:
            conn.execute("DELETE FROM audit_logs")
        health.reset()
        getattr(script, "released", []).clear()
        rec = _Recorder()
        if error is None:
            _run(_Streams(scripts), model=model, rec=rec)
        else:
            with pytest.raises(error):
                _run(_Streams(scripts), model=model, rec=rec)
        assert rec.of("content"), "the script must release something"
        return _audit_rows_since(0)

    off = run(False)
    on = run(True)

    assert [_comparable(r) for r in on] == [_comparable(r) for r in off]
    assert [r.stream_state for r in off] == [None] * len(off)
    # The released attempt's row is closed; an earlier attempt's stays NULL.
    assert [r.stream_state for r in on] == [None] * (len(on) - 1) + ["closed"]
    assert on[-1].released_at and on[-1].stream_owner
