"""PRD-024 STORY-002: `dedup_parts` and `dedup_context_hash` (PRD-024 6.2, D3).

`dedup_key` is now the composition of `dedup_parts` and a hash; its bytes must not
move (the pinned digests live in tests/test_dedup_key.py and are never edited).
Framing is rebuilt here independently of the module, as test_dedup_key.py does.
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import dataclasses
import inspect

import pytest

import app.services.duplicate_checker as duplicate_checker
from app.models.messages import Message
from app.services.duplicate_checker import (
    DEDUP_KEY_VERSION,
    SEMANTIC_CONTEXT_VERSION,
    DedupParts,
    dedup_context_hash,
    dedup_key,
    dedup_parts,
    hash_prompt,
)
from tests.test_dedup_key import (
    _FRAMES,
    _JUAN,
    _LS_OUT,
    _MARIA,
    _TOOL_FREE_PINS,
    _Turn,
    _a_calls,
    _call,
    _framed_sha256,
    _loop_turns,
    _npm_test_loop,
    _tool,
)


def _cases():
    cases = []
    for param in _TOOL_FREE_PINS:
        pairs = param.values[0]
        cases.append(pytest.param([_Turn(r, c) for r, c in pairs], id=f"turn-{param.id}"))
        cases.append(pytest.param([Message(r, c) for r, c in pairs], id=f"msg-{param.id}"))
    cases.append(pytest.param(_loop_turns(), id="tool-final"))
    cases.append(
        pytest.param(_loop_turns() + [Message("user", "now run the tests")], id="tool-anchor-last")
    )
    for i, request in enumerate(_npm_test_loop()):
        cases.append(pytest.param(request, id=f"npm-loop-{i + 1}"))
    cases.append(pytest.param([_Turn("tool", "ls output"), _Turn("user", "x")], id="tool-in-prefix"))
    cases.append(
        pytest.param(
            [Message("user", "x"), Message("assistant", "y", ()), Message("user", "z")],
            id="assistant-empty-tool-calls",
        )
    )
    return cases


CASES = _cases()


@pytest.mark.parametrize("user_id", [_JUAN, _MARIA])
@pytest.mark.parametrize("turns", CASES)
def test_dedup_key_is_the_composition_for_every_pinned_case(turns, user_id):
    parts = dedup_parts(user_id, turns)

    assert dedup_key(user_id, turns) == _framed_sha256(
        [DEDUP_KEY_VERSION, user_id, hash_prompt(parts.anchor_text), parts.prefix_hash]
    )


@pytest.mark.parametrize("pairs, expected", _TOOL_FREE_PINS)
def test_pinned_digests_still_equal_the_composition(pairs, expected):
    turns = [_Turn(r, c) for r, c in pairs]
    parts = dedup_parts(_JUAN, turns)

    assert expected == _framed_sha256(
        [DEDUP_KEY_VERSION, _JUAN, hash_prompt(parts.anchor_text), parts.prefix_hash]
    )
    assert dedup_key(_JUAN, turns) == expected


def test_the_two_literal_single_and_multi_turn_pins_hold():
    assert (
        dedup_key(_JUAN, [_Turn("user", "summarise this week's incidents")])
        == "0b206c744aa7f9f63562d512657e199713e403130a76a0eda9f75c0743484652"
    )
    assert (
        dedup_key(
            _JUAN,
            [_Turn("user", "list files"), _Turn("assistant", "README.md app tests"), _Turn("user", "yes")],
        )
        == "c63baa9722eff55aed5b2e29db3316b4972843bb43dfb7f7f38cc7068ada4705"
    )


# --- AC2: anchor and prefix_hash per branch ---


def test_tool_free_single_turn():
    assert dedup_parts(_JUAN, [_Turn("user", "x")]) == DedupParts("x", "")


def test_tool_free_multi_turn_prefix_is_the_role_content_pairs():
    parts = dedup_parts(_JUAN, [_Turn("user", "y"), _Turn("assistant", "z"), _Turn("user", "x")])

    assert parts.anchor_text == "x"
    assert parts.prefix_hash == _framed_sha256([["user", "y"], ["assistant", "z"]])


def test_tool_shaped_with_a_trailing_user_anchors_on_it():
    parts = dedup_parts(_JUAN, _loop_turns() + [Message("user", "now run the tests")])

    assert parts.anchor_text == "now run the tests"
    assert parts.prefix_hash == _framed_sha256([["user", "list files"], *_FRAMES, None])


def test_tool_final_anchors_on_the_last_user_turn_never_the_tool_turn():
    parts = dedup_parts(_JUAN, _loop_turns())

    assert parts.anchor_text == "list files"
    assert parts.anchor_text != _LS_OUT
    assert parts.prefix_hash == _framed_sha256([None, *_FRAMES])


# --- AC3: dedup_context_hash ---


def test_context_hash_is_the_s1_framing():
    parts = dedup_parts(_JUAN, [_Turn("user", "y"), _Turn("assistant", "z"), _Turn("user", "x")])

    assert SEMANTIC_CONTEXT_VERSION == "s1"
    assert dedup_context_hash(_JUAN, parts) == _framed_sha256(["s1", _JUAN, parts.prefix_hash])


def test_context_hash_ignores_the_anchor_tool_free():
    a = dedup_parts(_JUAN, [_Turn("user", "y"), _Turn("assistant", "z"), _Turn("user", "first")])
    b = dedup_parts(_JUAN, [_Turn("user", "y"), _Turn("assistant", "z"), _Turn("user", "second")])

    assert a.anchor_text != b.anchor_text
    assert dedup_context_hash(_JUAN, a) == dedup_context_hash(_JUAN, b)


def test_context_hash_ignores_the_anchor_tool_shaped():
    a = dedup_parts(_JUAN, _loop_turns() + [Message("user", "run the tests")])
    b = dedup_parts(_JUAN, _loop_turns() + [Message("user", "run the linter")])

    assert dedup_context_hash(_JUAN, a) == dedup_context_hash(_JUAN, b)


def test_context_hash_differs_across_users():
    parts = dedup_parts(_JUAN, [_Turn("user", "y"), _Turn("user", "x")])

    assert dedup_context_hash(_JUAN, parts) != dedup_context_hash(_MARIA, parts)


def _ctx(turns):
    return dedup_context_hash(_JUAN, dedup_parts(_JUAN, turns))


@pytest.mark.parametrize(
    "changed",
    [
        [_Turn("assistant", "y"), _Turn("user", "x")],  # role
        [_Turn("user", "other"), _Turn("user", "x")],  # content
        [_Turn("system", "s"), _Turn("user", "y"), _Turn("user", "x")],  # an added turn
    ],
    ids=["role", "content", "added-turn"],
)
def test_context_hash_differs_when_a_prefix_turn_changes(changed):
    assert _ctx(changed) != _ctx([_Turn("user", "y"), _Turn("user", "x")])


def test_context_hash_differs_when_a_tool_call_argument_changes():
    def ctx(arguments):
        return _ctx(
            [Message("user", "x"), _a_calls(_call("c1", "ls", arguments)), _tool("c1", "o")]
        )

    assert ctx("{}") != ctx("{ }")


def test_context_hash_differs_from_the_dedup_key():
    turns = [_Turn("user", "y"), _Turn("user", "x")]

    assert _ctx(turns) != dedup_key(_JUAN, turns)


# --- AC4: the same refusals, the same messages ---

_REFUSALS = [
    pytest.param([], "at least one turn", id="empty"),
    pytest.param([_Turn("function", "x"), _Turn("user", "x")], "no rule for this role", id="function"),
    pytest.param([_Turn("User", "x"), _Turn("user", "x")], "no rule for this role", id="User"),
    pytest.param([_Turn("", "x"), _Turn("user", "x")], "no rule for this role", id="empty-role"),
    pytest.param([_Turn("user", "x"), _Turn("assistant", "done")], "final user turn", id="final-assistant"),
    pytest.param([_Turn("user", "x"), _Turn("system", "be brief")], "final user turn", id="final-system"),
    pytest.param([_a_calls(_call()), _tool("c1", "out")], "needs a user turn", id="no-user-turn"),
]


@pytest.mark.parametrize("turns, message", _REFUSALS)
def test_refusals_match_dedup_key_exactly(turns, message):
    with pytest.raises(ValueError, match=message) as from_parts:
        dedup_parts(_JUAN, turns)
    with pytest.raises(ValueError, match=message) as from_key:
        dedup_key(_JUAN, turns)

    assert str(from_parts.value) == str(from_key.value)


# --- contract ---


def test_dedup_parts_contract():
    assert [f.name for f in dataclasses.fields(DedupParts)] == ["anchor_text", "prefix_hash"]
    parts = DedupParts("a", "b")
    with pytest.raises(dataclasses.FrozenInstanceError):
        parts.anchor_text = "c"
    assert list(inspect.signature(dedup_parts).parameters) == ["user_id", "turns"]
    assert list(inspect.signature(dedup_context_hash).parameters) == ["user_id", "parts"]


@pytest.mark.parametrize("turns", CASES)
def test_user_id_does_not_change_the_parts(turns):
    assert dedup_parts(_JUAN, turns) == dedup_parts(_MARIA, turns)


class _Untouchable:
    def __getattr__(self, name):
        raise AssertionError(f"touched the clock: {name}")


def test_new_functions_are_pure(monkeypatch):
    def _no_storage(*args, **kwargs):
        raise AssertionError("touched storage")

    monkeypatch.setattr(duplicate_checker, "find_duplicate_timestamp", _no_storage)
    monkeypatch.setattr(duplicate_checker, "datetime", _Untouchable())

    parts = dedup_parts(_JUAN, [_Turn("user", "y"), _Turn("user", "x")])
    assert dedup_context_hash(_JUAN, parts)
    assert dedup_key(_JUAN, [_Turn("user", "x")])

    for fn in (dedup_parts, dedup_context_hash):
        source = inspect.getsource(fn)
        assert "settings" not in source
        assert "datetime" not in source
