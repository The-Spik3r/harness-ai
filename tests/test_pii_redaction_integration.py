import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import json
import pathlib
import re
import subprocess

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db.database import get_audit_log, get_connection, insert_user
from app.db.models import User
from app.main import app
from app.services.duplicate_checker import hash_prompt
from app.services.identity import hash_token
from app.services.openrouter_client import OpenRouterResult

client = TestClient(app)

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]

# Every string below was measured against this branch's redactor with the shipped
# settings (en_core_web_lg, PII_SCORE_THRESHOLD=0.35).
# Three entity types in BOTH directions: a single-entity fixture cannot catch a
# regression that drops PERSON or PHONE_NUMBER from the union.
_PII_PROMPT = (
    "my name is Maria Gomez, my email is juan@empresa.com and my phone is 555-123-4567"
)
_REDACTED_PROMPT = (
    "my name is <PERSON>, my email is <EMAIL_ADDRESS> and my phone is <PHONE_NUMBER>"
)
_PII_RESPONSE = "Please contact John Smith at john.smith@acme.com or 212-555-0199."
_REDACTED_RESPONSE = "Please contact <PERSON> at <EMAIL_ADDRESS> or <PHONE_NUMBER>."

_PROMPT_PII_FRAGMENTS = ("Maria Gomez", "juan@empresa.com", "555-123-4567")
_RESPONSE_PII_FRAGMENTS = ("John Smith", "john.smith@acme.com", "212-555-0199")
_EXPECTED_ENTITIES = ["EMAIL_ADDRESS", "PERSON", "PHONE_NUMBER"]  # sorted(set(...)) union

_ADMIN_HEADERS = {"Authorization": f"Bearer {settings.ADMIN_TOKEN}"}


@pytest.fixture
def temp_db(temp_db):
    """conftest's initialized database, plus this suite's authenticated user."""
    insert_user(
        User(user_id=_USER_ID, role="user", token_hash=hash_token(_USER_TOKEN))
    )
    return temp_db


def _count_audit_rows() -> int:
    with get_connection() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM audit_logs").fetchone()
        return row["n"]


def _capturing_openrouter(seen: list, response: str = _PII_RESPONSE):
    """Records the outbound prompt, then answers with PII of its own."""

    def _call(prompt, model="gpt-4", api_key=None):
        seen.append(prompt[-1].content)  # PRD-010 STORY-004: upstream now receives list[Message]
        return OpenRouterResult(response=response, model_used=model, tokens_used=9)

    return _call


# Deliberately NOT the repo's usual "juan@empresa.com": that address is embedded in
# _PII_PROMPT as PII, and user_id is legitimately stored and exposed by /audit
# (PRD-001 Section 10 -- the audit trail's whole job is "who did what"). Keeping the
# caller's identity disjoint from the prompt's PII is what lets the leak assertions
# below distinguish "leaked from the prompt" from "recorded as the requester".
_USER_ID = "analyst-7"
_USER_TOKEN = "analyst-7-token"
_USER_HEADERS = {"Authorization": f"Bearer {_USER_TOKEN}"}


def _post_pii_query(monkeypatch, seen=None, user_id=_USER_ID):
    """One full POST /query with PII in BOTH directions. Returns (response, seen)."""
    seen = [] if seen is None else seen
    monkeypatch.setattr(
        "app.routers.query.call_openrouter", _capturing_openrouter(seen)
    )
    response = client.post(
        "/query",
        json={"user_id": user_id, "prompt": _PII_PROMPT, "device": "Chrome/Windows"},
        headers=_USER_HEADERS,
    )
    return response, seen


def test_openrouter_receives_only_the_masked_prompt(temp_db, monkeypatch):
    """AC1: the mock's recorded call args contain only redacted text."""
    response, seen = _post_pii_query(monkeypatch)

    assert response.status_code == 200
    assert seen == [_REDACTED_PROMPT]


@pytest.mark.parametrize("fragment", _PROMPT_PII_FRAGMENTS)
def test_no_raw_pii_fragment_reaches_openrouter(temp_db, monkeypatch, fragment):
    """AC1, per entity: name, email and phone are each individually absent."""
    response, seen = _post_pii_query(monkeypatch)

    assert response.status_code == 200
    assert fragment in _PII_PROMPT          # the fragment really was in what the user sent
    assert fragment not in seen[0]          # ...and is not in what left the building


def test_response_body_matches_prd_section_10_shape(temp_db, monkeypatch):
    """AC2: masked response + pii_redacted/pii_entities_masked, exact field set."""
    response, _ = _post_pii_query(monkeypatch)
    body = response.json()

    assert response.status_code == 200
    assert body == {
        "status": "SUCCESS",
        "response": _REDACTED_RESPONSE,
        "audit_id": body["audit_id"],
        "audit_ref": body["audit_ref"],  # PRD-018 D14: the healthy body plus audit_ref
        "model_used": "gpt-4",
        "tokens_used": 9,
        "pii_redacted": True,
        "pii_entities_masked": _EXPECTED_ENTITIES,
    }
    assert isinstance(body["audit_id"], int)


@pytest.mark.parametrize("fragment", _RESPONSE_PII_FRAGMENTS)
def test_no_raw_pii_fragment_reaches_the_caller(temp_db, monkeypatch, fragment):
    """AC2, per entity: nothing raw survives anywhere in the serialized body."""
    response, _ = _post_pii_query(monkeypatch)

    assert response.status_code == 200
    assert fragment in _PII_RESPONSE
    assert fragment not in json.dumps(response.json())


def test_audit_row_keeps_both_raw_previews_and_raw_hashes(temp_db, monkeypatch):
    """AC3 (the actual promise, PRD RF-7): the persisted row is never masked."""
    response, _ = _post_pii_query(monkeypatch)
    entry = get_audit_log(response.json()["audit_id"])

    assert entry.prompt_preview == _PII_PROMPT
    assert entry.response_preview == _PII_RESPONSE
    assert entry.prompt_hash == hash_prompt(_PII_PROMPT)
    assert entry.response_hash == hash_prompt(_PII_RESPONSE)
    assert "<" not in entry.prompt_preview
    assert "<" not in entry.response_preview
    assert _count_audit_rows() == 1


def test_audit_endpoint_reports_telemetry_and_leaks_no_masked_values(temp_db, monkeypatch):
    """AC3 (the endpoint half): telemetry is exposed, placeholders are not."""
    _post_pii_query(monkeypatch)

    audit = client.get("/audit", headers=_ADMIN_HEADERS)
    payload = audit.json()

    assert audit.status_code == 200
    assert payload["total"] == 1
    entry = payload["queries"][0]
    assert entry["pii_detected_input"] is True
    assert entry["pii_detected_output"] is True
    assert entry["pii_entities"] == _EXPECTED_ENTITIES
    assert entry["was_duplicate_blocked"] is False
    assert entry["suspicious_pattern_detected"] is False
    # No masking placeholder anywhere in the admin payload...
    assert "<" not in json.dumps(payload)
    # ...and no raw PII either -- /audit reports ABOUT the PII, never the PII itself.
    for fragment in _PROMPT_PII_FRAGMENTS + _RESPONSE_PII_FRAGMENTS:
        assert fragment not in json.dumps(payload)


def test_audit_endpoint_contract_has_no_preview_fields(temp_db, monkeypatch):
    """Pins the deliberate decision to keep previews OUT of the admin API.

    PRD Section 11 requires telemetry "without exposing masked values as a distinct
    new leak surface", and PRD-001 Section 10's /audit contract never carried
    previews. If a future story adds them, this test fails -- forcing that to be a
    deliberate, reviewed decision rather than a drift.

    PRD-008 STORY-011 is one such decision, made in the open: `session_id` joins
    the list below so `GET /audit` can report which conversation a row came from.
    What this test defends is unchanged -- no `prompt_preview`, no
    `response_preview`, no `response_hash` -- and an opaque UUID is not prompt
    text, so the leak surface the PRD-003 assertion guards is no wider.
    """
    _post_pii_query(monkeypatch)

    entry = client.get("/audit", headers=_ADMIN_HEADERS).json()["queries"][0]

    assert sorted(entry) == [
        # PRD-022 F8 / D10 (STORY-003): seven additive fields -- attempt,
        # cache_read_tokens, cache_write_tokens, fallback_reason, request_id,
        # route_model, skipped_providers. An id, two counts, an attempt number
        # and labels (a model id, a closed reason kind, provider names), never
        # prompt text: the leak surface is no wider.
        "attempt",
        "audit_id",
        "cache_read_tokens",
        "cache_write_tokens",
        # PRD-021 F7 (STORY-013): four additive fields -- completion_id,
        # reasoning_shown, stream_redaction_divergence, streamed_realtime. An
        # opaque stream id and three booleans, not prompt text: the leak surface
        # is no wider.
        "completion_id",
        # PRD-013 6.10: eight additive fields, interleaved alphabetically
        # (STORY-006): conversation_key, has_tool_calls, ingress, input_tokens,
        # limit_exceeded, message_count, output_tokens, streamed.
        "conversation_key",
        "denied_permission",
        "device",
        "fallback_reason",
        "has_tool_calls",
        # PRD-015 Section 10: additive, nullable (STORY-007).
        "ignored_params",
        "ingress",
        "input_tokens",
        "limit_exceeded",
        "message_count",
        "model",
        "output_tokens",
        # PRD-011 D6: two additive, nullable fields (STORY-010).
        "pattern_action",
        "pattern_role",
        "pii_detected_input",
        "pii_detected_output",
        "pii_entities",
        # PRD-020 D13 (STORY-006): two additive flags, defaulted to False.
        "pii_input_relaxed",
        # PRD-012 D9: additive, nullable (STORY-011).
        "profile",
        "prompt_hash",
        # PRD-020 D13 (STORY-006): additive, nullable. A registry name and a
        # trust label, not prompt text: the leak surface is no wider.
        "provider",
        "provider_trust",
        # PRD-025 STORY-012 (F8): a hash, a count, a time, a state and a process
        # name (read:all only), never the reasoning or the prompt.
        "reasoning_chars",
        "reasoning_hash",
        "reasoning_shown",
        "released_at",
        "request_id",
        "role",
        "route_model",
        "session_id",
        "skipped_providers",
        # PRD-025 STORY-012 (F8).
        "stream_owner",
        "stream_redaction_divergence",
        # PRD-025 STORY-012 (F8).
        "stream_state",
        "streamed",
        "streamed_realtime",
        "suspicious_pattern_detected",
        "timestamp",
        # PRD-020 D13 (STORY-006): additive, nullable/defaulted.
        "upstream_model",
        "usage_estimated",
        "user_id",
        "was_duplicate_blocked",
    ]


def test_stats_endpoint_counts_the_pii_query(temp_db, monkeypatch):
    """AC3 sibling: /stats telemetry produced by a real pipeline run."""
    _post_pii_query(monkeypatch)

    stats = client.get("/stats", headers=_ADMIN_HEADERS).json()

    assert stats["total_queries"] == 1
    assert stats["pii_detected_queries"] == 1
    assert sorted(stats["top_pii_entities"]) == _EXPECTED_ENTITIES
    assert stats["blocked_duplicates"] == 0
    assert stats["blocked_suspicious"] == 0
    assert stats["success_rate"] == "100.0%"


def test_all_four_surfaces_agree_about_one_request(temp_db, monkeypatch):
    """The story in one test: outbound masked, caller masked, audit raw, /audit tells."""
    response, seen = _post_pii_query(monkeypatch)
    body = response.json()
    entry = get_audit_log(body["audit_id"])
    reported = client.get("/audit", headers=_ADMIN_HEADERS).json()["queries"][0]

    assert seen == [_REDACTED_PROMPT]                       # 1. outbound  -> masked
    assert body["response"] == _REDACTED_RESPONSE           # 2. caller    -> masked
    assert entry.prompt_preview == _PII_PROMPT              # 3. audit     -> raw
    assert entry.response_preview == _PII_RESPONSE          # 3. audit     -> raw
    assert reported["audit_id"] == body["audit_id"]         # 4. same row, and it agrees:
    assert reported["pii_entities"] == body["pii_entities_masked"] == _EXPECTED_ENTITIES
    assert body["pii_redacted"] is (
        reported["pii_detected_input"] or reported["pii_detected_output"]
    )


def test_redaction_disabled_passes_both_directions_through_unmasked(temp_db, monkeypatch):
    """AC5: the config toggle from STORY-001, proven on every surface at once."""
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", False)

    response, seen = _post_pii_query(monkeypatch)
    body = response.json()
    entry = get_audit_log(body["audit_id"])
    reported = client.get("/audit", headers=_ADMIN_HEADERS).json()["queries"][0]
    stats = client.get("/stats", headers=_ADMIN_HEADERS).json()

    assert response.status_code == 200
    assert seen == [_PII_PROMPT]                  # outbound: raw, nothing masked
    assert body["response"] == _PII_RESPONSE      # caller:   raw
    assert body["pii_redacted"] is False
    assert body["pii_entities_masked"] == []
    assert entry.prompt_preview == _PII_PROMPT    # audit:    unchanged either way
    assert entry.response_preview == _PII_RESPONSE
    assert entry.pii_detected_input is False
    assert entry.pii_detected_output is False
    assert entry.pii_entities is None
    assert reported["pii_detected_input"] is False
    assert reported["pii_entities"] == []
    assert stats["pii_detected_queries"] == 0
    assert stats["top_pii_entities"] == []


# PRD-010 STORY-003 deliberately extends tests/test_openrouter_client.py with
# characterization tests pinning today's payload shape, headers/URL and default
# timeout -- the guardrail STORY-004/005 must keep green when call_openrouter's
# signature changes (PRD-010 Section 6.8 lists it "extended", same as this file
# lists tests/test_integration.py's STORY-013 breaking change above). It moves
# out of layer 1 (byte-unmodified) and stays covered by layer 2 below
# (`test_no_pre_epic_test_function_was_removed_or_renamed`): additions are fine,
# no existing test function may be removed or renamed.
#
# PRD-011 STORY-008 does the same for tests/test_pattern_detector.py. PRD-011
# Section 10 removes the pre-PRD-011 substring detector outright ("removed, not
# deprecated") and rewrites that file around `inspect(messages, profile)` in the
# same story, so a byte pin on it cannot survive the epic. It moves out of
# layer 1 and stays covered by layer 2: all four of its test function names are
# kept, each rewritten against the new API with a comment citing PRD-011.
#
# PRD-015 STORY-009 does the same for tests/test_route_reservations.py: its AC 4
# requires that file to assert the `/v1` paths beside the existing routes, so it
# gains one test function. Both existing functions are unchanged, and layer 2
# still holds them.
_PRE_EPIC_UNTOUCHED_TESTS = [
    "tests/test_admin_auth.py",
]

# PRD-007 STORY-003 centralizes every test's DATABASE_URL behind one conftest fixture,
# so `tests/test_duplicate_checker.py` -- which held two of the 29 hand-rolled
# DATABASE_URL sites, one of them the `uninitialized_db` fixture the STORY-002
# characterization test depends on -- left this list rather than keep a fixture the
# libSQL swap would have to edit while the suite is red. Only its two fixtures were
# deleted; not one assertion, docstring or test function in it changed, which is what
# `test_no_pre_epic_test_function_was_removed_or_renamed` below still holds it to.
#
# STORY-013 (PRD-005 Section 9/10) makes POST /query require a bearer credential and
# refuses a body user_id that doesn't match it -- a deliberate, documented breaking
# change to the pre-RBAC contract. tests/test_integration.py posts as two different
# users in a single test (PRD-001 Section 5's happy-path/dup/pattern coverage), so it
# had to gain per-request Authorization headers rather than staying untouched.
# `async def` counts: most of tests/test_chat_state.py is async, and a
# regex that only saw `def` was blind to those cases entirely -- it could
# not have caught their deletion, and it read a sync test converted to
# async as a removal. PRD-008 STORY-013 converted the five login tests
# when ChatState.login() became a coroutine.
_TEST_DEF = re.compile(r"^(?:async )?def (test_\w+)", re.MULTILINE)


def _git(*args):
    """Run a git command at the repo root; None when git/history is unavailable.

    Decoded as UTF-8 explicitly: `text=True` alone uses the locale encoding, which
    is cp1252 on Windows, and `git show` of a UTF-8 test file (`tests/reports_fixture.py`'s
    `❌` carries byte 0x9d, undefined in cp1252) then dies in subprocess's reader
    thread, leaving stdout None -- read
    below as "git show failed" for a file git served perfectly well.
    """
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def _epic_base():
    base = _git("merge-base", "main", "HEAD")
    return base.strip() if base and base.strip() else None


@pytest.mark.parametrize("path", _PRE_EPIC_UNTOUCHED_TESTS)
def test_pre_epic_test_files_are_unmodified_by_this_epic(path):
    """AC4, layer 1: the PRD-001 suites this epic never needed to open."""
    base = _epic_base()
    if base is None:
        pytest.skip("git history unavailable; the census pin below still applies")

    changed = _git("diff", "--name-only", base, "--", path)
    assert changed is not None, f"git diff failed for {path}"
    assert [line for line in changed.splitlines() if line.strip()] == []


# Test functions whose entire premise was the pre-RBAC contract and that STORY-013
# deliberately superseded (not an accidental deletion -- see the comment above
# _PRE_EPIC_UNTOUCHED_TESTS). Each was replaced by a same-file test asserting the new,
# PRD-005-documented behavior:
#   - QueryRequest.user_id is now Optional[str] = None (app/models/schemas.py), so a
#     request without it no longer raises ValidationError -- replaced by
#     test_query_request_missing_user_id_defaults_to_none.
#   - POST /query without a body user_id is no longer a 422/400 validation error --
#     it's now the AC4 "proceeds using the credential's user_id" case, replaced by
#     test_body_user_id_absent_proceeds_with_credential_user_id and
#     test_missing_authorization_header_returns_401_and_no_audit_row.
#
# STORY-014 (PRD-005 Section 6/9, Risk 5) replaces the free-text user_id prompt with a
# real token login: ChatState.submit_user_id()/reset_user_id() become login()/logout().
# Each superseded test was replaced by a same-file test asserting the new,
# token-based behavior:
#   - test_chat_state_submit_empty_or_whitespace_user_id_shows_error ->
#     test_chat_state_login_empty_token_shows_error
#   - test_chat_state_submit_valid_user_id_clears_error_and_sets_user ->
#     test_chat_state_login_valid_token_sets_user_id_and_clears_error
#   - test_chat_state_reset_user_id_clears_error -> folded into
#     test_chat_state_logout_clears_session_and_credential
#   - test_reset_user_id_clears_the_transcript -> test_logout_clears_the_transcript
#
# PRD-008 STORY-023 retires the four provenance guards in
# `tests/test_untouched_app.py` that diffed a pinned baseline against the *working
# tree*. That comparison answered "what changed since PRD-006 began", never "what
# did PRD-006 change", and the two stopped being the same question at the `main`
# merge `0f77203` -- so the guards had been unmeasurable since before PRD-007 and
# were failing CI on every branch cut from `main`. PRD-006's containment claim was
# verified true before they were removed (40 commits, `577a285`..`99afc9f`, touched
# nothing under any pinned path) and is preserved in STORY-023's report; what was
# discarded is the broken instrument, not the claim. The fifth name is a rename,
# not a deletion: the byte-equality pin became a name census that permits extending
# a suite and still fails on deleting a case.
#   - test_no_file_under_app_changed_since_prd_006_began -> retired
#   - test_no_new_dependency_in_either_requirements_file -> retired
#   - test_the_caddyfile_and_rxconfig_are_unchanged -> retired
#   - test_the_chat_modules_are_unchanged_since_prd_006_began -> retired
#   - test_the_pinned_suites_are_byte_unmodified ->
#     test_no_test_was_removed_from_the_six_pinned_suites
#
# PRD-010 STORY-012 renames one `tests/test_chat_state.py` guard, and the rename
# is the record of a rule that was deliberately narrowed rather than dropped.
# PRD-008 said "no caller branches on the flag", and the test asserted
# `ChatState` names CHAT_HISTORY_ENABLED zero times. PRD-010 F8 grants this one
# caller exactly one read, to select the pipeline *input* rather than
# persistence: "reading the flag keeps the off path provably identical: same
# function, same arguments, no extra read." The replacement asserts the grant
# and its limit -- one reference, and only inside `_do_send` -- in the shape
# `tests/test_session_rail.py::test_the_flag_is_named_once_and_only_at_the_surface`
# already uses for the rail's own exemption. Nothing stopped being checked; what
# the flag may not do (reach persistence, or any other method here) still fails.
#   - test_chat_state_never_names_the_history_flag ->
#     test_chat_state_names_the_history_flag_once_and_only_in_do_send
#
# PRD-011 STORY-008 deletes `query_pipeline._inspection_target`, the function
# PRD-010 D6 marked PROVISIONAL, and replaces it with `inspect(messages,
# profile)` over every inspected turn. Four PRD-010 tests pinned the provisional
# function or its last-user-turn-only policy. Two of them said in their own
# docstrings that PRD-011 would flip them, and they were rewritten to assert
# the reverse: the earlier-turn injection is now blocked. That is a rename,
# because the old names state a policy that no longer exists. The other two
# pinned the function's marker, and now assert that it is gone.
#   - test_query_pipeline_multiturn.py:
#       test_provisional_policy_inspects_last_user_turn_only ->
#         test_an_injection_in_an_earlier_user_turn_is_blocked
#       test_inspection_target_still_carries_its_provisional_marker ->
#         test_inspection_target_is_deleted
#   - test_query_pipeline_run_conversation.py:
#       test_provisional_policy_inspects_last_user_turn_only ->
#         test_an_earlier_user_turn_injection_is_now_blocked
#       test_inspection_target_is_marked_provisional_and_returns_the_last_user_turn ->
#         test_inspection_target_is_deleted_and_every_user_turn_is_inspected
# Both files are newer than `merge-base main HEAD` while local `main` stands at
# PRD-009, so today the census does not see them. The entries are here for
# the day PRD-010 lands on `main` and moves the base past them.
#
# PRD-013 STORY-015 renders three more summary figures (the usage-limit count,
# indented as a third blocked figure, and a Tokens block). Three console tests
# named the old counts and were renamed, each asserting the new count in its
# place. The renames exist because the old names would now state false counts:
#   - test_admin_state.py:
#       test_the_sheet_carries_all_nine_stats_response_figures ->
#         test_the_sheet_carries_all_twelve_stats_response_figures
#       test_the_blocked_figures_are_the_two_that_indent ->
#         test_the_blocked_figures_are_the_three_that_indent
#   - test_summary.py:
#       test_the_three_blocks_are_headed -> test_the_four_blocks_are_headed
#
# PRD-016 STORY-002 (D14) retargets the tool-calling runtime strings from
# `(PRD-016)` to `(PRD-017)`: tool calling moved to PRD-017 when the endpoint
# took PRD-015. Three tests named the old PRD in their names and now assert
# the new one. The old names would state the wrong PRD, so they were renamed:
#   - test_openrouter_client.py:
#       test_null_content_with_tool_calls_names_prd_016 ->
#         test_null_content_with_tool_calls_names_prd_017
#       test_null_content_without_tool_calls_omits_prd_016_note ->
#         test_null_content_without_tool_calls_omits_prd_017_note
#   - test_dedup_key.py:
#       test_tool_turn_anywhere_is_refused_naming_prd_016 ->
#         test_tool_turn_anywhere_is_refused_naming_prd_017
#
# PRD-017 STORY-006 (D4): dedup_key keys tool turns instead of refusing them.
#   - test_dedup_key.py:
#       test_tool_turn_anywhere_is_refused_naming_prd_017 ->
#         test_tool_turns_are_keyed_not_refused
#
# PRD-018 STORY-010 (F7): log_query returns an AuditRef, not an int.
#   - test_db_resilience_write_id.py:
#       test_log_query_mints_a_hex_write_id_and_still_returns_int ->
#         test_log_query_mints_a_hex_write_id_and_returns_its_ref
#
# PRD-022 STORY-005 (D4): a `type: anthropic` route dispatches to the native adapter.
#   - test_stream_upstream_seam.py:
#       test_call_upstream_on_an_anthropic_model_is_incompatible_until_story_005 ->
#         test_call_upstream_dispatches_to_the_anthropic_adapter
#
# PRD-022 STORY-007 (D4): AnthropicAdapter.stream() is real; the placeholder refusals go.
#   - test_anthropic_adapter.py:
#       test_stream_raises_incompatible_at_call_time ->
#         test_stream_raises_incompatible_at_call_time_for_a_request_it_cannot_carry
#   - test_stream_upstream_seam.py:
#       test_stream_upstream_on_an_anthropic_model_is_incompatible_at_call_time ->
#         test_stream_upstream_on_an_anthropic_model_streams_through_the_adapter
_DELIBERATELY_SUPERSEDED_TESTS = {
    # PRD-024 STORY-009: `enforce` now holds a match (D11); replaced by test_enforce_holds_a_match.
    "tests/test_semantic_pipeline.py": {"test_enforce_behaves_as_shadow_in_this_story"},
    "tests/test_stream_upstream_seam.py": {
        "test_call_upstream_on_an_anthropic_model_is_incompatible_until_story_005",
        "test_stream_upstream_on_an_anthropic_model_is_incompatible_at_call_time",
    },
    "tests/test_anthropic_adapter.py": {"test_stream_raises_incompatible_at_call_time"},
    "tests/test_db_resilience_write_id.py": {
        "test_log_query_mints_a_hex_write_id_and_still_returns_int",
    },
    "tests/test_admin_state.py": {
        "test_the_sheet_carries_all_nine_stats_response_figures",
        "test_the_blocked_figures_are_the_two_that_indent",
    },
    # PRD-022 STORY-014: a streamed request on a chained model now walks the chain (6.6);
    # STORY-012 had pinned it to a single candidate.
    "tests/test_query_pipeline_chain.py": {
        "test_streamed_request_on_chained_model_stays_single_candidate",
    },
    "tests/test_summary.py": {"test_the_three_blocks_are_headed"},
    # PRD-025 D8 (STORY-007): an unexpected error now closes the open row; replaced by
    # test_an_unexpected_error_after_the_release_closes_the_row.
    "tests/test_query_pipeline_write_ahead.py": {
        "test_an_unexpected_error_after_the_release_leaves_the_row_open",
    },
    "tests/test_openrouter_client.py": {
        "test_null_content_with_tool_calls_names_prd_016",
        "test_null_content_without_tool_calls_omits_prd_016_note",
    },
    "tests/test_dedup_key.py": {
        "test_tool_turn_anywhere_is_refused_naming_prd_016",
        "test_tool_turn_anywhere_is_refused_naming_prd_017",
    },
    "tests/test_query_pipeline_multiturn.py": {
        "test_provisional_policy_inspects_last_user_turn_only",
        "test_inspection_target_still_carries_its_provisional_marker",
    },
    "tests/test_query_pipeline_run_conversation.py": {
        "test_provisional_policy_inspects_last_user_turn_only",
        "test_inspection_target_is_marked_provisional_and_returns_the_last_user_turn",
    },
    "tests/test_schemas.py": {"test_query_request_missing_user_id_raises"},
    "tests/test_query_router.py": {
        "test_missing_user_id_returns_422",
        "test_empty_user_id_returns_400_before_any_side_effect",
    },
    "tests/test_chat_state.py": {
        "test_chat_state_submit_empty_or_whitespace_user_id_shows_error",
        "test_chat_state_submit_valid_user_id_clears_error_and_sets_user",
        "test_chat_state_reset_user_id_clears_error",
        "test_reset_user_id_clears_the_transcript",
        "test_chat_state_never_names_the_history_flag",
    },
    "tests/test_untouched_app.py": {
        "test_no_file_under_app_changed_since_prd_006_began",
        "test_no_new_dependency_in_either_requirements_file",
        "test_the_caddyfile_and_rxconfig_are_unchanged",
        "test_the_chat_modules_are_unchanged_since_prd_006_began",
        "test_the_pinned_suites_are_byte_unmodified",
    },
    # The move to PostgreSQL. Each entry pinned something only libSQL or its driver did.
    # The Turso URL and token rules; replaced by the PostgreSQL URL, TLS and password rules.
    "tests/test_config.py": {
        "test_a_token_carried_inside_the_url_is_not_echoed_either",
        "test_a_valid_remote_pair_constructs",
        "test_env_example_carries_no_sqlite_url",
        "test_env_example_documents_both_turso_vars_with_a_comment",
        "test_env_example_turso_vars_appear_in_settings_field_order",
        "test_https_is_remote_even_though_it_starts_like_http",
        "test_local_dev_server_without_a_token_is_accepted",
        "test_no_failure_message_ever_echoes_the_token",
        "test_remote_endpoint_without_a_token_is_a_startup_error",
        "test_unsupported_scheme_names_the_accepted_ones",
    },
    # The Hrana stream expiry; replaced by a lost connection and a refused statement.
    "tests/test_conftest_fixtures.py": {
        "test_reset_recovers_from_a_stream_expired_between_probe_and_statement",
        "test_reset_still_raises_a_failure_that_is_not_a_dead_stream",
    },
    # One shared client and its dead stream; replaced by the pool (reuse, idle probe, rebuild, terminated connection, exhaustion) and password redaction.
    "tests/test_db.py": {
        "test_a_busy_client_is_not_probed",
        "test_a_constraint_violation_does_not_discard_the_client",
        "test_a_dead_stream_is_discarded_and_the_call_is_served",
        "test_a_dead_stream_mid_statement_invalidates_without_retrying",
        "test_a_missing_table_does_not_discard_the_client",
        "test_a_second_connection_failure_surfaces_rather_than_looping",
        "test_classify_names_the_token_setting_for_an_auth_failure",
        "test_many_threads_finding_the_stream_dead_together_build_one_client",
        "test_no_guard_message_ever_echoes_the_token",
        "test_redacted_removes_a_token_carried_in_driver_text",
        "test_the_captured_dead_stream_messages_are_told_from_statement_failures",
        "test_the_shared_client_is_rebuilt_when_the_database_url_changes",
        "test_the_shared_client_is_reused_across_calls",
    },
    # Renamed for the server and the credential they now use.
    "tests/test_db_check_ready.py": {
        "test_happy_path_against_the_libsql_dev_server",
        "test_the_warning_never_carries_the_token",
    },
    # The libsql patch points and error texts; replaced by the psycopg ones.
    "tests/test_db_isolation_harness.py": {
        "test_a_client_cached_by_an_earlier_test_is_not_lent",
        "test_a_direct_libsql_connect_is_refused_and_names_the_test",
        "test_a_failing_db_test_reports_libsql_diagnostics",
        "test_a_test_that_is_not_db_has_both_patch_points_refused",
        "test_the_infra_markers_are_labelled_as_spelled",
        "test_the_section_carries_neither_the_token_nor_sql",
        "test_the_verdict_on_os_error_10060",
    },
    # The cached client and its lock; replaced by the pooled connection the probe leaves behind.
    "tests/test_db_resilience_breaker.py": {
        "test_a_failed_probe_keeps_the_cache_and_a_foreign_error_propagates",
        "test_the_probe_caches_the_new_client_on_success",
        "test_the_probe_holds_the_client_lock_and_nobody_waits_on_the_breaker",
        "test_the_real_probe_closes_the_breaker_and_its_client_is_kept",
    },
    # Renamed: a restart is now absorbed as lost pooled connections.
    "tests/test_db_resilience_chaos.py": {
        "test_a_server_restart_under_a_live_client_is_absorbed_as_a_dead_stream",
    },
    # Driver texts and phase labels; replaced by SQLSTATE x phase.
    "tests/test_db_resilience_classify.py": {
        "test_a_commit_phase_baton_is_a_storage_error_classified_not_sent",
        "test_a_non_value_error_passes_through_unlabelled",
        "test_an_unrecognised_hrana_text_is_never_not_sent",
        "test_connection_execute_labels_and_reraises_the_same_object",
        "test_cursor_execute_labels_and_reraises_the_same_object",
        "test_cursor_fetches_label_and_reraise_the_same_object",
        "test_every_other_commit_failure_stays_outcome_unknown",
        "test_get_connection_labels_a_client_failure_connect",
        "test_only_commit_turns_a_dead_stream_into_not_sent",
        "test_phase_of_is_none_without_a_label",
        "test_phase_of_reads_through_the_cause",
        "test_statement_failures_are_statement_at_every_phase",
        "test_the_commit_on_exit_is_labelled_commit",
        "test_the_first_mark_wins",
        "test_the_healthy_path_is_untouched",
        "test_the_rollback_on_exit_is_labelled_rollback_and_keeps_the_body_as_context",
        "test_translated_keeps_the_client_on_a_constraint_failure",
        "test_translated_lets_a_non_hrana_value_error_through_untouched",
        "test_translated_reraises_without_a_second_execute",
    },
    # LibSQL proved a dead stream on COMMIT was not sent. PostgreSQL cannot, so it is OUTCOME_UNKNOWN and a counter is not retried.
    "tests/test_db_resilience_faults.py": {
        "test_a_dead_stream_on_commit_is_not_sent_so_a_counter_is_retried",
    },
    # A rollback that raises, and the fresh client; `_Connection.rollback()` never raises.
    "tests/test_db_resilience_retry.py": {
        "test_a_non_driver_body_error_behind_a_dead_rollback_is_outcome_unknown",
        "test_a_rollback_that_masks_the_body_is_judged_pessimistically",
        "test_every_infrastructure_class_gets_a_fresh_client",
        "test_failure_of_reads_the_nested_translated_shape",
        "test_failure_of_takes_the_more_pessimistic_and_ties_go_to_the_body",
        "test_failure_of_without_a_body_or_off_the_rollback_phase_is_plain",
    },
    # The embedded libSQL launcher, which is gone; the E2E takes a database URL.
    "tests/test_e2e_mcp_clients_script.py": {
        "test_start_harness_without_a_launcher_keeps_its_argv",
        "test_the_launcher_parses_its_three_modes_and_demands_the_database_file",
    },
    # The script is gone; replaced by tests/test_migrate_to_postgres_cli.py.
    "tests/test_migrate_to_turso_cli.py": {
        "test_a_hot_journal_is_refused_rather_than_recovered",
        "test_a_missing_source_file_is_refused",
        "test_a_source_with_an_unknown_column_is_refused",
        "test_a_source_with_no_users_table_is_migrated_not_refused",
        "test_added_columns_role_and_denied_permission_read_back_through_get_audit_log",
        "test_batch_size_controls_the_number_of_insert_statements",
        "test_clean_copy_copies_every_row_and_column",
        "test_content_mismatch_with_matching_counts_exits_nonzero_and_names_the_column",
        "test_content_verification_holds_when_read_through_a_fresh_client",
        "test_count_mismatch_exits_nonzero_and_names_the_table",
        "test_dest_columns_match_the_ddl",
        "test_dry_run_writes_nothing",
        "test_empty_source_succeeds_and_says_nothing_to_migrate",
        "test_ids_are_preserved_not_regenerated",
        "test_next_natural_insert_does_not_collide_with_preserved_ids",
        "test_non_empty_destination_is_refused_without_writing",
        "test_older_schema_source_copies_and_applies_destination_defaults",
        "test_source_is_unmodified_after_a_failed_run_and_nothing_is_committed",
        "test_source_is_unmodified_after_a_successful_run",
        "test_the_source_connection_cannot_write",
        "test_token_hashes_transfer_intact_and_the_unique_index_still_holds",
    },
    # The client lock is gone; replaced by an exhausted pool.
    "tests/test_storage_status.py": {
        "test_storage_status_answers_while_the_client_lock_is_held",
    },
}


def test_no_pre_epic_test_function_was_removed_or_renamed():
    """AC4, layer 2: catches a deletion inside a file the epic legitimately extended."""
    base = _epic_base()
    if base is None:
        pytest.skip("git history unavailable")

    listing = _git("ls-tree", "-r", "--name-only", base, "tests/")
    assert listing is not None, "git ls-tree failed"

    missing = {}
    for path in listing.split():
        if not path.endswith(".py"):
            continue
        base_source = _git("show", f"{base}:{path}")
        assert base_source is not None, f"git show failed for {path}"
        current = _REPO_ROOT / path
        current_source = current.read_text(encoding="utf-8") if current.exists() else ""
        gone = set(_TEST_DEF.findall(base_source)) - set(_TEST_DEF.findall(current_source))
        gone -= _DELIBERATELY_SUPERSEDED_TESTS.get(path, set())
        if gone:
            missing[path] = sorted(gone)

    assert missing == {}
