"""PRD-025 STORY-013: with every switch off, the request types issue `main`'s statements (D13, 9.2 I1).

Nine request types are replayed. For each, the ordered statement list and the audit
rows are compared with a pin **recorded from `origin/main` (e0ac8b3)**, never from
this branch: the file imports and patches only what `main` has, so it runs unchanged
in an extracted `main` tree (`git archive origin/main`), where `-s` prints what
`main` issues. A difference here is a change to the off path, to be reported and
never copied into the pin.

The one normalisation: this branch's audit INSERT names five more columns than
`main`'s (`_NEW_COLUMNS`). Exactly those names and as many `%s` are removed from it,
and whitespace is collapsed; the five stored values are asserted NULL instead. That
the switch-on and switch-off rows differ only in `id`, `released_at`, `stream_owner`
and `stream_state` is `tests/test_audit_write_ahead_differential.py`.
"""

import functools
import json
import os
import re

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.services.authz as authz
import app.services.query_pipeline as query_pipeline
from app.config import settings
from app.db import database
from app.db.database import get_connection, insert_user
from app.db.models import User
from app.main import app
from app.models.messages import Message, ToolCallSpec
from app.routers import mcp as mcp_router
from app.services import mcp_config, mcp_gateway, mcp_upstream
from app.services.identity import Identity, hash_token
from app.services.mcp_config import McpAuth, McpConfig, McpServer, Skill
from app.services.openrouter_client import OpenRouterError, OpenRouterResult
from app.services.pii_redactor import PiiRedactorError
from app.services.query_pipeline import run_conversation
from app.services.upstream import Finish, TextDelta, UsageReport
from tests._providers import provider_file  # noqa: F401  (fixture)

_USER_ID = "juan@empresa.com"
_TOKEN = "test-user-token"
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}
_PROMPT = "list the files of the project"
_ANSWER = "The project has two files. Nothing else is in it."
_MODEL = "openai/gpt-4o"

#: What this branch adds to `audit_logs` (PRD-025 D2, D9).
_NEW_COLUMNS = ("stream_state", "released_at", "stream_owner", "reasoning_hash", "reasoning_chars")
#: Minted per run (or by the database), so never part of a pin.
_VOLATILE = ("id", "timestamp", "write_id", "request_id", "completion_id", "session_id")

_REGISTRY = """
version: 1
default_model: a/m
providers:
  - name: a
    label: A
    type: openai_compatible
    base_url: http://127.0.0.1:9/v1
    insecure_http: true
    models:
      - id: a/m
        upstream: up-a
        capabilities: {streaming: true}
"""

_SKILLS = (
    Skill("open-pull-request", "1.0.0", "description", "instructions", ("stub__query", "stub__push_files"), ()),
    Skill("audit", "2.0.0", "description", "instructions", ("stub__query",), ()),
)


# --- the pin (recorded on origin/main, e0ac8b3) -------------------------------

_USER_BY_TOKEN = (
    "SELECT * FROM users WHERE token_hash = %s AND active = 1"
)
_ADMIT = (
    "INSERT INTO usage_daily (user_id, day, requests, window_start, window_requests) VALUES"
    " (%s, to_char(statement_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD'), 1,"
    " floor(extract(epoch FROM statement_timestamp()) / 60)::bigint, 1) ON CONFLICT(user_id,"
    " day) DO UPDATE SET requests = usage_daily.requests + 1, window_requests = CASE WHEN"
    " usage_daily.window_start >= excluded.window_start THEN usage_daily.window_requests + 1"
    " ELSE 1 END, window_start = GREATEST(usage_daily.window_start, excluded.window_start)"
    " RETURNING day, window_start, window_requests, input_tokens + output_tokens +"
    " unsplit_tokens AS tokens_today"
)
_PRIOR_QUERY = (
    "SELECT timestamp FROM audit_logs WHERE user_id = %s AND dedup_key = %s AND timestamp >="
    " %s AND success = 1 AND was_duplicate_blocked = 0 AND denied_permission IS NULL AND"
    " (pattern_action IS NULL OR pattern_action <> 'flag') AND limit_exceeded IS NULL ORDER"
    " BY timestamp ASC LIMIT 1"
)
_CHARGE = (
    "UPDATE usage_daily SET input_tokens = input_tokens + %s, output_tokens = output_tokens +"
    " %s, unsplit_tokens = unsplit_tokens + %s WHERE user_id = %s AND day = %s"
)
_AUDIT_INSERT = (
    "INSERT INTO audit_logs (timestamp, user_id, device, prompt_hash, prompt_preview,"
    " response_hash, response_preview, model_used, tokens_used, was_duplicate_blocked,"
    " suspicious_pattern, success, error_message, pii_detected_input, pii_detected_output,"
    " pii_entities, role, denied_permission, session_id, dedup_key, pattern_role,"
    " pattern_action, profile, ingress, message_count, input_tokens, output_tokens, streamed,"
    " has_tool_calls, conversation_key, limit_exceeded, ignored_params, write_id, provider,"
    " upstream_model, provider_trust, pii_input_relaxed, usage_estimated, streamed_realtime,"
    " reasoning_shown, stream_redaction_divergence, completion_id, request_id, attempt,"
    " route_model, fallback_reason, skipped_providers, cache_read_tokens, cache_write_tokens,"
    " semantic_outcome, semantic_match_id, semantic_similarity) VALUES (%s, %s, %s, %s, %s,"
    " %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
    " %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
    " %s, %s, %s) ON CONFLICT(write_id) DO NOTHING RETURNING id"
)
_ACTION_INSERT = (
    "INSERT INTO action_decisions (timestamp, audit_id, session_id, user_id, role,"
    " tool_call_id, tool_name, operation_kind, target_preview, arguments_hash,"
    " arguments_preview, decision, rule, reason, granted_by, classifications, policy_digest,"
    " write_id, surface, mcp_server, skills, arguments_canonical_hash, linked_decision_id,"
    " outcome, duration_ms, result_bytes, result_hash, result_flags, mcp_config_digest)"
    " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,"
    " %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT(write_id) DO NOTHING RETURNING id"
)

_PIN_STATEMENTS: dict = {
    "buffered": [
        _USER_BY_TOKEN, _ADMIT, _PRIOR_QUERY, _CHARGE, _AUDIT_INSERT,
    ],
    "duplicate": [
        _USER_BY_TOKEN, _ADMIT, _PRIOR_QUERY, _AUDIT_INSERT,
    ],
    "realtime": [
        _USER_BY_TOKEN, _ADMIT, _PRIOR_QUERY, _CHARGE, _AUDIT_INSERT,
    ],
    "progress-only": [
        _ADMIT, _PRIOR_QUERY, _CHARGE, _AUDIT_INSERT,
    ],
    "upstream-failure": [
        _USER_BY_TOKEN, _ADMIT, _PRIOR_QUERY, _AUDIT_INSERT,
    ],
    "step-8-failure": [
        _USER_BY_TOKEN, _ADMIT, _PRIOR_QUERY, _CHARGE, _AUDIT_INSERT,
    ],
    "tool-request": [
        _USER_BY_TOKEN, _ADMIT, _PRIOR_QUERY, _CHARGE, _AUDIT_INSERT, _ACTION_INSERT,
        _ACTION_INSERT,
    ],
    "tools/list": [
        _USER_BY_TOKEN,
    ],
    "prompts/get": [
        _USER_BY_TOKEN,
    ],
}

# The columns every recorded row has with the same value.
_ROW = {
    "conversation_key": "0fc30d959de65165192c736df36ca236fdc9907b97a7b629953fc101f1d724df",
    "dedup_key": "57c7a56b3b7a7bf1631d486d5d07316c7ed93dc34d6e3663e08edbbe8939d76a",
    "message_count": 1, "pii_detected_input": 0, "pii_detected_output": 0, "pii_input_relaxed": 0,
    "prompt_hash": "0cf3837776f1ac2fde40a7d3fa874bb5d312cfe36da3837e8a42d618fbe39ecd",
    "prompt_preview": "list the files of the project", "provider_trust": "external",
    "reasoning_shown": 0, "stream_redaction_divergence": 0, "usage_estimated": 0,
    "user_id": "juan@empresa.com",
}

# Every other non-NULL column of each audit row, oldest first.
_PIN_ROWS: dict = {
    "buffered": [
        {**_ROW,
         "attempt": 1, "has_tool_calls": 0, "ingress": "query", "model_used": "gpt-4",
         "profile": "chat", "provider": "openrouter",
         "response_hash": "fe1d7151f58faa6c080b6703b90e891cf3b0862e77e416b47a8c0b011f97f129",
         "response_preview": "The project has two files. Nothing else is in it.",
         "route_model": "gpt-4", "streamed": 0, "streamed_realtime": 0, "success": 1,
         "tokens_used": 12, "upstream_model": "gpt-4", "was_duplicate_blocked": 0,},
    ],
    "duplicate": [
        {**_ROW,
         "attempt": 1, "has_tool_calls": 0, "ingress": "query", "model_used": "gpt-4",
         "profile": "chat", "provider": "openrouter",
         "response_hash": "fe1d7151f58faa6c080b6703b90e891cf3b0862e77e416b47a8c0b011f97f129",
         "response_preview": "The project has two files. Nothing else is in it.",
         "route_model": "gpt-4", "streamed": 0, "streamed_realtime": 0, "success": 1,
         "tokens_used": 12, "upstream_model": "gpt-4", "was_duplicate_blocked": 0,},
        {**_ROW,
         "has_tool_calls": 0, "ingress": "query", "profile": "chat", "provider": "openrouter",
         "streamed": 0, "streamed_realtime": 0, "success": 1, "upstream_model": "gpt-4",
         "was_duplicate_blocked": 1,},
    ],
    "realtime": [
        {**_ROW,
         "attempt": 1, "has_tool_calls": 0, "ingress": "v1", "input_tokens": 3, "model_used": "a/m",
         "output_tokens": 4, "profile": "code", "provider": "a",
         "response_hash": "fe1d7151f58faa6c080b6703b90e891cf3b0862e77e416b47a8c0b011f97f129",
         "response_preview": "The project has two files. Nothing else is in it.",
         "route_model": "a/m", "streamed": 1, "streamed_realtime": 1, "success": 1,
         "tokens_used": 7, "upstream_model": "up-a", "was_duplicate_blocked": 0,},
    ],
    "progress-only": [
        {**_ROW,
         "attempt": 1, "device": "pytest/replay", "has_tool_calls": 0, "ingress": "chat",
         "input_tokens": 3, "model_used": "a/m", "output_tokens": 4, "profile": "chat",
         "provider": "a",
         "response_hash": "fe1d7151f58faa6c080b6703b90e891cf3b0862e77e416b47a8c0b011f97f129",
         "response_preview": "The project has two files. Nothing else is in it.",
         "route_model": "a/m", "streamed": 0, "streamed_realtime": 0, "success": 1,
         "tokens_used": 7, "upstream_model": "up-a", "was_duplicate_blocked": 0,},
    ],
    "upstream-failure": [
        {**_ROW,
         "attempt": 1, "error_message": "upstream unavailable", "has_tool_calls": 0,
         "ingress": "query", "model_used": "gpt-4", "profile": "chat", "provider": "openrouter",
         "route_model": "gpt-4", "streamed": 0, "streamed_realtime": 0, "success": 0,
         "upstream_model": "gpt-4", "was_duplicate_blocked": 0,},
    ],
    "step-8-failure": [
        {**_ROW,
         "attempt": 1, "error_message": "redaction of the answer failed", "has_tool_calls": 0,
         "ingress": "query", "model_used": "gpt-4", "profile": "chat", "provider": "openrouter",
         "response_hash": "fe1d7151f58faa6c080b6703b90e891cf3b0862e77e416b47a8c0b011f97f129",
         "response_preview": "The project has two files. Nothing else is in it.",
         "route_model": "gpt-4", "streamed": 0, "streamed_realtime": 0, "success": 0,
         "tokens_used": 12, "upstream_model": "gpt-4", "was_duplicate_blocked": 0,},
    ],
    "tool-request": [
        {**_ROW,
         "attempt": 1, "has_tool_calls": 1, "ingress": "v1", "model_used": "openai/gpt-4o",
         "profile": "code", "provider": "openrouter",
         "response_hash": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
         "response_preview": "", "route_model": "openai/gpt-4o", "streamed": 0,
         "streamed_realtime": 0, "success": 1, "tokens_used": 10, "upstream_model": "openai/gpt-4o",
         "was_duplicate_blocked": 0,},
    ],
    "tools/list": [],
    "prompts/get": [],
}


# --- recording ----------------------------------------------------------------


def _normalise(sql: str) -> str:
    """One statement as pinned: whitespace collapsed, the five new columns gone."""
    sql = " ".join(sql.split())
    sql = sql.replace("( ", "(").replace(" )", ")")
    match = re.match(r"INSERT INTO audit_logs \(([^)]*)\) VALUES \(([^)]*)\)(.*)$", sql)
    if match is None:
        return sql
    columns, values, tail = match.group(1).split(", "), match.group(2).split(", "), match.group(3)
    assert len(columns) == len(values) and set(values) == {"%s"}
    kept = [column for column in columns if column not in _NEW_COLUMNS]
    return (
        f"INSERT INTO audit_logs ({', '.join(kept)}) "
        f"VALUES ({', '.join(['%s'] * len(kept))}){tail}"
    )


def _arm(monkeypatch) -> list:
    """Record every statement from here on; returns the list it is appended to."""
    seen: list = []
    real = database._Connection.execute

    def execute(self, sql, *parameters):
        seen.append(_normalise(sql))
        return real(self, sql, *parameters)

    monkeypatch.setattr(database._Connection, "execute", execute)
    return seen


def _audit_rows() -> list:
    with get_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM audit_logs ORDER BY id").fetchall()]


def _pinned_form(row: dict) -> dict:
    return {
        name: value
        for name, value in row.items()
        if value is not None and name not in _VOLATILE and name not in _NEW_COLUMNS
    }


# --- the request types --------------------------------------------------------


@pytest.fixture
def user(temp_db):
    insert_user(User(user_id=_USER_ID, role="user", token_hash=hash_token(_TOKEN)))


def _answers(monkeypatch, result=None, error=None):
    """`/query`'s upstream: `result`, or `error` raised."""

    def call(messages, model="gpt-4", api_key=None, **kwargs):
        if error is not None:
            raise error
        return result or OpenRouterResult(response=_ANSWER, model_used=model, tokens_used=12)

    monkeypatch.setattr("app.routers.query.call_openrouter", call)
    return call


def _query():
    return TestClient(app, headers=_HEADERS).post("/query", json={"prompt": _PROMPT})


def _buffered(monkeypatch, request):
    _answers(monkeypatch)
    seen = _arm(monkeypatch)
    response = _query()
    assert response.status_code == 200 and response.json()["response"] == _ANSWER, response.text
    return seen


def _duplicate(monkeypatch, request):
    _answers(monkeypatch)
    assert _query().status_code == 200  # the first send, not recorded
    seen = _arm(monkeypatch)
    response = _query()
    assert response.status_code == 200 and response.json()["status"] == "BLOCKED", response.text
    return seen


def _streaming(monkeypatch, request, *permissions):
    request.getfixturevalue("provider_file")(_REGISTRY)
    monkeypatch.setattr(settings, "STREAMING_ENABLED", True)
    monkeypatch.setattr(settings, "STREAM_COALESCE_MS", 0)
    monkeypatch.setattr(
        authz, "ROLE_PERMISSIONS", {"user": {authz.PERMISSION_QUERY_SUBMIT, *permissions}}
    )


def _upstream_stream(calls):
    """A `stream_upstream` stub answering `_ANSWER`; appends the model to `calls`."""

    def stream(messages, model, api_key=None, **kwargs):
        calls.append(model)
        yield TextDelta(_ANSWER)
        yield Finish("stop")
        yield UsageReport(prompt_tokens=3, completion_tokens=4, total_tokens=7)

    return stream


def _realtime(monkeypatch, request):
    _streaming(monkeypatch, request, authz.PERMISSION_STREAM_REALTIME)
    calls = []
    stream = _upstream_stream(calls)
    monkeypatch.setattr(
        "app.routers.v1.run_conversation",
        functools.partial(run_conversation, stream_upstream=stream),
    )
    seen = _arm(monkeypatch)
    response = TestClient(app, headers=_HEADERS).post(
        "/v1/chat/completions",
        json={"model": "a/m", "stream": True, "messages": [{"role": "user", "content": _PROMPT}]},
    )
    assert response.status_code == 200 and "data: [DONE]" in response.text, response.text
    assert calls == ["a/m"] and "chatcmpl-harness-rt-" in response.text  # real time, not buffered
    return seen


class _Sink:
    def __init__(self):
        self.committed_ids = []

    def stage(self, name):
        pass

    def phase(self, name, action_kind=None):
        pass

    def content(self, text):
        pytest.fail("a role without stream:realtime received content")

    def reasoning(self, text):
        pytest.fail("a role without stream:realtime received reasoning")

    def committed(self, completion_id):
        self.committed_ids.append(completion_id)


def _progress_only(monkeypatch, request):
    """A chat sink and a role without `stream:realtime`: the upstream streams, phases leave."""
    _streaming(monkeypatch, request)
    calls = []
    seen = _arm(monkeypatch)
    result = run_conversation(
        Identity(user_id=_USER_ID, role="user"), [Message("user", _PROMPT)], "pytest/replay",
        "a/m", None, call_openrouter=lambda *a, **k: pytest.fail("the buffered call ran"),
        stream_upstream=_upstream_stream(calls), ingress="chat", profile="chat", sink=_Sink(),
    )
    assert result.response == _ANSWER and calls == ["a/m"]
    return seen


def _upstream_failure(monkeypatch, request):
    _answers(monkeypatch, error=OpenRouterError("upstream unavailable"))
    seen = _arm(monkeypatch)
    response = _query()
    assert response.status_code == 502, response.text
    return seen


def _step_8_failure(monkeypatch, request):
    _answers(monkeypatch)
    real = query_pipeline._redact

    def redact(text, policy):
        if text == _ANSWER:
            raise PiiRedactorError("redaction of the answer failed")
        return real(text, policy)

    monkeypatch.setattr(query_pipeline, "_redact", redact)
    seen = _arm(monkeypatch)
    response = _query()
    assert response.status_code == 500, response.text
    return seen


def _tool_request(monkeypatch, request):
    monkeypatch.setattr(settings, "V1_TOOLS_ENABLED", True)
    monkeypatch.setattr(settings, "V1_TOOL_MODELS", "")
    calls = (
        ToolCallSpec("call_r", "read", '{"path":"src/a.py"}'),
        ToolCallSpec("call_1", "shell", json.dumps({"command": 'sqlite3 app.db "DROP TABLE users"'})),
    )

    def upstream(messages, model="gpt-4", api_key=None, **kwargs):
        return OpenRouterResult(
            response="", model_used=model, tokens_used=10, tool_calls=calls, finish_reason="tool_calls"
        )

    monkeypatch.setattr("app.routers.v1.call_openrouter", upstream)
    seen = _arm(monkeypatch)
    response = TestClient(app, headers=_HEADERS).post(
        "/v1/chat/completions",
        json={
            "model": _MODEL,
            "messages": [{"role": "user", "content": _PROMPT}],
            "tools": [{"type": "function", "function": {"name": "shell", "parameters": {"type": "object"}}}],
        },
    )
    assert response.status_code == 200, response.text
    return seen


def _mcp(monkeypatch, request, method, params=None):
    """`/mcp` with a real user token, so the identity statements are in the list."""
    stub = request.getfixturevalue("mcp_stub")
    monkeypatch.setattr(
        authz, "ROLE_PERMISSIONS",
        {"user": {"skill:open-pull-request", "skill:audit", "mcp:connect"}},
    )
    server = McpServer("stub", stub.url, True, McpAuth(type="none"), 30, 1_048_576)
    monkeypatch.setattr(mcp_config, "_config", McpConfig(servers={"stub": server}, skills=_SKILLS))
    monkeypatch.setattr(mcp_upstream, "_state", None)
    mcp_upstream.invalidate_tools_cache()
    mcp_gateway._unlisted_logged.clear()
    mcp_app = FastAPI()
    mcp_app.include_router(mcp_router.router)
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    with TestClient(mcp_app, headers=_HEADERS) as client:
        try:
            seen = _arm(monkeypatch)
            response = client.post("/mcp", json=body)
            assert response.status_code == 200 and "result" in response.json(), response.text
        finally:
            client.portal.call(mcp_upstream.aclose_all)
            mcp_upstream.invalidate_tools_cache()
            mcp_gateway._unlisted_logged.clear()
    return seen


_SCENARIOS = {
    "buffered": _buffered,
    "duplicate": _duplicate,
    "realtime": _realtime,
    "progress-only": _progress_only,
    "upstream-failure": _upstream_failure,
    "step-8-failure": _step_8_failure,
    "tool-request": _tool_request,
    "tools/list": functools.partial(_mcp, method="tools/list"),
    "prompts/get": functools.partial(_mcp, method="prompts/get", params={"name": "skill-audit"}),
}


# --- the replay ---------------------------------------------------------------


@pytest.mark.parametrize("name", _SCENARIOS)
def test_with_every_switch_off_the_statements_and_rows_are_mains(name, user, monkeypatch, request):
    seen = list(_SCENARIOS[name](monkeypatch, request=request))  # before the reads below
    rows = _audit_rows()
    recorded = [_pinned_form(row) for row in rows]
    print("\nPIN " + json.dumps({"name": name, "statements": seen, "rows": recorded}, sort_keys=True))

    assert seen == _PIN_STATEMENTS[name]
    assert recorded == _PIN_ROWS[name]
    if name == "duplicate":
        assert any(s.startswith("SELECT timestamp FROM audit_logs WHERE user_id = %s AND dedup_key") for s in seen)
    if hasattr(settings, "MCP_AUDIT_DISCOVERY"):  # this branch: `main` has neither
        for row in rows:
            assert [row[column] for column in _NEW_COLUMNS] == [None] * len(_NEW_COLUMNS)
        with get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) AS n FROM mcp_discovery").fetchone()["n"] == 0


def test_the_switches_default_to_off():
    """Unguarded, so the replay's `hasattr` guard cannot hide a check here (PRD-025 D13).

    Fails in a `main` tree, which has none of them. PRD-025 counts four switches;
    Section 9.3 names these three and the age `AUDIT_STREAM_STALE_SECONDS`, which only
    the first one reads. Reasoning evidence has no switch (D9): a request that delivers
    reasoning writes `reasoning_hash` with all of these off. None replayed here does.
    """
    off = {
        "AUDIT_STREAM_WRITE_AHEAD": False,
        "AUDIT_WRITE_DEADLINE_SECONDS": 0,
        "MCP_AUDIT_DISCOVERY": False,
    }
    fields = type(settings).model_fields
    assert {name: fields[name].default for name in off} == off
    assert {name: getattr(settings, name) for name in off} == off
