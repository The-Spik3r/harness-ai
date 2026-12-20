"""PRD-024 STORY-010 (F8): the chat's semantic hold bubble and its reload.

The exact hold keeps its kind, copy and bytes; the semantic hold is a second
kind (`semantic_duplicate`) so a reload can tell them apart with no schema
change (`chat_messages.kind` is open text).
"""

import inspect
import json
import os
import subprocess
import sys
from pathlib import Path
from datetime import datetime, timedelta, timezone

import pytest

from app.db.models import StoredMessage
from app.db.database import append_chat_message, create_chat_session, list_chat_messages
from app.models.schemas import (
    QueryBlockedDuplicateResponse,
    QueryBlockedSemanticDuplicateResponse,
)
from chat_ui.chat_ui import copy as chat_copy
from chat_ui.chat_ui.formatting import format_duplicate_info
from chat_ui.chat_ui.state import ChatState
import chat_ui.chat_ui.state as chat_state_mod

# Borrowed helpers and fixtures; `temp_db` brings the authenticated user.
from tests.test_chat_state import (  # noqa: F401
    _AUTH_USER_ID,
    _TIMESTAMP_FORMAT,
    _capturing_run_query,
    _fields,
    _make_state,
    _restore,
    _send,
    _stub_pipeline,
    temp_db,
)


def _ago(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime(
        _TIMESTAMP_FORMAT
    )


_SEMANTIC_REASON = "Similar query within 24 hours"


def _semantic(ts: str) -> QueryBlockedSemanticDuplicateResponse:
    return QueryBlockedSemanticDuplicateResponse(reason=_SEMANTIC_REASON, first_query_at=ts)


@pytest.mark.asyncio
async def test_a_semantic_hold_builds_the_semantic_bubble(temp_db, monkeypatch):
    """AC1: own kind, the F8 relative line, the shared release line."""
    ts = _ago(2)
    _stub_pipeline(monkeypatch, _capturing_run_query(_semantic(ts)))
    state = _make_state()
    await _send(state, "a near duplicate")

    bubble = state.messages[-1]
    assert bubble.kind == "semantic_duplicate"
    assert bubble.content == _SEMANTIC_REASON
    assert bubble.prompt == "a near duplicate"
    assert bubble.duplicate_relative_info == (
        f"Very close to a question you asked 2 hours ago ({ts})."
    )
    assert bubble.duplicate_release_info.startswith("24h window releases at")


@pytest.mark.asyncio
async def test_the_exact_hold_is_unchanged(temp_db, monkeypatch):
    """AC2: the exact hold keeps kind, copy and notice."""
    ts = _ago(2)
    _stub_pipeline(
        monkeypatch,
        _capturing_run_query(
            QueryBlockedDuplicateResponse(reason="Duplicate", first_query_at=ts)
        ),
    )
    state = _make_state()
    await _send(state, "exact again")

    bubble = state.messages[-1]
    assert bubble.kind == "duplicate"
    assert bubble.duplicate_relative_info == f"Already sent 2 hours ago ({ts})"
    assert chat_copy.DUPLICATE_CHANGE_NOTICE == "Change the wording before you send it again."


def test_the_new_copy_is_the_f8_wording():
    assert chat_copy.SEMANTIC_DUPLICATE_RELATIVE_TIME_TEMPLATE.format(
        relative="2 hours ago", absolute="T"
    ) == "Very close to a question you asked 2 hours ago (T)."
    assert chat_copy.SEMANTIC_DUPLICATE_CHANGE_NOTICE == (
        "If you're asking something different, say what's different \u2014 a name, a number, a file."
    )


def test_semantic_formatting_matches_the_exact_one_except_for_the_template():
    ts = _ago(5)
    exact_main, exact_release = format_duplicate_info(ts)
    sem_main, sem_release = format_duplicate_info(ts, semantic=True)
    assert sem_release == exact_release
    assert exact_main.removeprefix("Already sent ") == sem_main.removeprefix(
        "Very close to a question you asked "
    ).removesuffix(".")
    # Fallbacks follow the exact pair.
    assert format_duplicate_info("", semantic=True) == (
        chat_copy.SEMANTIC_DUPLICATE_FALLBACK_TEXT,
        "",
    )
    assert format_duplicate_info("not-a-date", semantic=True) == (
        "Very close to a question you asked at not-a-date.",
        "",
    )
    # The default is untouched.
    assert format_duplicate_info("") == (chat_copy.DUPLICATE_FALLBACK_TEXT, "")


@pytest.mark.asyncio
async def test_a_semantic_hold_survives_a_reload(temp_db, monkeypatch):
    """AC3: stored with its own kind, restored with the semantic copy,
    recomputed from the stored timestamp; a mixed session restores each kind."""
    ts = _ago(2)
    results = iter(
        [
            _semantic(ts),
            QueryBlockedDuplicateResponse(reason="Duplicate", first_query_at=ts),
        ]
    )

    def _fake(*args, **kwargs):
        return next(results)

    _stub_pipeline(monkeypatch, _fake)
    state = _make_state()
    await _send(state, "one")
    await _send(state, "two")

    live = [m for m in state.messages if m.kind in ("semantic_duplicate", "duplicate")]
    assert [m.kind for m in live] == ["semantic_duplicate", "duplicate"]

    stored = list_chat_messages(state.active_session_id, _AUTH_USER_ID)
    assert [r.kind for r in stored if "duplicate" in r.kind] == [
        "semantic_duplicate",
        "duplicate",
    ]

    restored = [
        m
        for m in (await _restore(state.active_session_id)).messages
        if "duplicate" in m.kind
    ]
    assert [m.kind for m in restored] == ["semantic_duplicate", "duplicate"]
    for before, after in zip(live, restored):
        assert _fields(before) == _fields(after)
        assert before.duplicate_relative_info == after.duplicate_relative_info
        assert before.duplicate_release_info == after.duplicate_release_info
    assert restored[0].duplicate_relative_info.startswith("Very close to")
    assert restored[1].duplicate_relative_info.startswith("Already sent")
    # Recomputed, not a stored constant.
    assert (
        format_duplicate_info(_ago(20), semantic=True)[0]
        != restored[0].duplicate_relative_info
    )


@pytest.mark.asyncio
async def test_legacy_and_unknown_kinds_still_restore(temp_db):
    """An older build's exact hold reloads as before; an unknown kind keeps
    its kind with empty derived lines and does not raise (render_fallback)."""
    sid = create_chat_session(_AUTH_USER_ID, "legacy")
    ts = _ago(3)
    append_chat_message(
        StoredMessage(
            session_id=sid, kind="duplicate", content="Duplicate", prompt="p", first_query_at=ts
        ),
        sid,
        _AUTH_USER_ID,
    )
    append_chat_message(
        StoredMessage(session_id=sid, kind="something_new", content="x"),
        sid,
        _AUTH_USER_ID,
    )
    msgs = (await _restore(sid)).messages
    legacy = [m for m in msgs if m.kind == "duplicate"][0]
    assert (legacy.duplicate_relative_info, legacy.duplicate_release_info) == (
        format_duplicate_info(ts)
    )
    unknown = [m for m in msgs if m.kind == "something_new"][0]
    assert unknown.duplicate_relative_info == "" and unknown.duplicate_release_info == ""


def test_the_semantic_arm_precedes_the_exact_arm_in_do_send():
    """AC4: the semantic type is tested directly before the exact one."""
    src = inspect.getsource(ChatState)
    semantic = src.index("isinstance(result, QueryBlockedSemanticDuplicateResponse)")
    exact = src.index("isinstance(result, QueryBlockedDuplicateResponse)")
    assert semantic < exact


_REPO_ROOT = Path(__file__).resolve().parents[1]

# Components import as `chat_ui.copy` (the chat_ui package dir on the path), so
# they compile in a subprocess, the way test_chat_components_import.py does.
_RENDER_SCRIPT = r"""
import json
from chat_ui import copy
from chat_ui.components.bubbles import render_duplicate, render_semantic_duplicate
from chat_ui.components.chat import message_bubble
from chat_ui.state import ChatState

var = ChatState.messages[0]
# The compiled tree spells non-ASCII as a JS escape (the em dash is \\u2014).
def js(text):
    return json.dumps(text)[1:-1]
sem, exact = str(render_semantic_duplicate(var)), str(render_duplicate(var))
bubble = str(message_bubble(var))
print(json.dumps({
    "sem_has_sem": js(copy.SEMANTIC_DUPLICATE_CHANGE_NOTICE) in sem,
    "sem_has_exact": js(copy.DUPLICATE_CHANGE_NOTICE) in sem,
    "exact_has_exact": js(copy.DUPLICATE_CHANGE_NOTICE) in exact,
    "exact_has_sem": js(copy.SEMANTIC_DUPLICATE_CHANGE_NOTICE) in exact,
    "sem_tag": copy.TAG_DUPLICATE in sem,
    "match_arm": "semantic_duplicate" in bubble,
}))
"""


def test_each_hold_renders_its_own_notice():
    """The two cards share one body and differ only in notice and fallback;
    message_bubble dispatches the new kind."""
    proc = subprocess.run(
        [sys.executable, "-c", _RENDER_SCRIPT],
        cwd=str(_REPO_ROOT / "chat_ui"),
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join([str(_REPO_ROOT / "chat_ui"), str(_REPO_ROOT)]),
        },
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    assert out == {
        "sem_has_sem": True,
        "sem_has_exact": False,
        "exact_has_exact": True,
        "exact_has_sem": False,
        "sem_tag": True,
        "match_arm": True,
    }
