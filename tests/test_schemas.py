from typing import get_args

import pytest
from pydantic import ValidationError

from app.models.schemas import (
    ActionClassificationEntry,
    ActionDecisionEntry,
    ActionsResponse,
    AuditQueryEntry,
    AuditResponse,
    QueryBlockedContextLimitResponse,
    QueryBlockedDuplicateResponse,
    QueryBlockedForbiddenResponse,
    QueryBlockedSemanticDuplicateResponse,
    QueryBlockedSuspiciousResponse,
    QueryBlockedUsageLimitResponse,
    QueryRequest,
    QueryResponse,
    QuerySuccessResponse,
    StatsResponse,
)


def test_query_request_missing_user_id_defaults_to_none():
    request = QueryRequest(prompt="hi")
    assert request.user_id is None


def test_query_request_missing_prompt_raises():
    with pytest.raises(ValidationError):
        QueryRequest(user_id="juan@empresa.com")


def test_query_request_defaults():
    request = QueryRequest(user_id="juan@empresa.com", prompt="hi")
    # PRD-020 STORY-012 (D15): the schema no longer carries the default; the
    # /query router resolves None (registry default, or "gpt-4" in legacy mode).
    assert request.model is None
    assert request.openrouter_api_key is None
    assert request.device is None


def test_query_success_response_shape():
    response = QuerySuccessResponse(
        response="La respuesta del modelo",
        audit_id=1,
        audit_ref="a" * 32,  # PRD-018 D14: required on every success
        model_used="gpt-4",
        tokens_used=45,
    )
    assert response.model_dump() == {
        "status": "SUCCESS",
        "response": "La respuesta del modelo",
        "audit_id": 1,
        "audit_ref": "a" * 32,  # PRD-018 D14
        "model_used": "gpt-4",
        "tokens_used": 45,
        "pii_redacted": False,
        "pii_entities_masked": [],
    }


def test_query_blocked_duplicate_response_shape():
    response = QueryBlockedDuplicateResponse(
        reason="Duplicate query within 24 hours",
        first_query_at="2026-07-04T10:30:00Z",
    )
    assert response.model_dump() == {
        "status": "BLOCKED",
        "reason": "Duplicate query within 24 hours",
        "first_query_at": "2026-07-04T10:30:00Z",
    }


def test_query_blocked_semantic_duplicate_response_shape():
    """PRD-024 Section 10: the key order is status, reason, first_query_at, match."""
    response = QueryBlockedSemanticDuplicateResponse(
        reason="Similar query within 24 hours",
        first_query_at="2026-07-04T10:30:00Z",
    )
    assert list(response.model_dump()) == ["status", "reason", "first_query_at", "match"]
    assert response.model_dump() == {
        "status": "BLOCKED",
        "reason": "Similar query within 24 hours",
        "first_query_at": "2026-07-04T10:30:00Z",
        "match": "semantic",
    }


def test_the_semantic_hold_is_a_sibling_of_the_exact_hold_not_a_subclass():
    """D11: the exact hold's body is byte-identical, and it stays a union member."""
    assert not issubclass(QueryBlockedSemanticDuplicateResponse, QueryBlockedDuplicateResponse)
    assert "match" not in QueryBlockedDuplicateResponse.model_fields
    assert QueryBlockedSemanticDuplicateResponse in get_args(QueryResponse)


def test_query_blocked_suspicious_response_shape():
    response = QueryBlockedSuspiciousResponse(
        reason="Suspicious pattern detected",
        pattern="prompt_injection",
    )
    assert response.model_dump() == {
        "status": "BLOCKED",
        "reason": "Suspicious pattern detected",
        "pattern": "prompt_injection",
    }


def test_query_blocked_forbidden_response_shape():
    response = QueryBlockedForbiddenResponse(
        reason="Model not permitted for this role",
        required_permission="query:model:anthropic/claude-3.5-sonnet",
    )
    assert response.model_dump() == {
        "status": "BLOCKED",
        "reason": "Model not permitted for this role",
        "required_permission": "query:model:anthropic/claude-3.5-sonnet",
    }


def test_query_blocked_context_limit_response_shape():
    """PRD-010 STORY-008 AC1: the body of PRD Section 10, field for field."""
    response = QueryBlockedContextLimitResponse(
        reason="Conversation exceeds context limit",
        limit="characters",
        maximum=200000,
        actual=250113,
    )
    assert response.model_dump() == {
        "status": "BLOCKED",
        "reason": "Conversation exceeds context limit",
        "limit": "characters",
        "maximum": 200000,
        "actual": 250113,
    }


def test_query_blocked_context_limit_response_is_a_member_of_query_response():
    """AC1: it is reachable through the union `POST /query` declares, which is
    what makes the router a passthrough rather than a place needing a new arm."""
    assert QueryBlockedContextLimitResponse in get_args(QueryResponse)


@pytest.mark.parametrize("value", ["tokens", "MESSAGES", "", "bytes"])
def test_query_blocked_context_limit_response_refuses_an_unknown_limit(value):
    """The `Literal` is the contract, not a hint: only the two configured
    maxima exist, and a third name would describe a check nobody runs."""
    with pytest.raises(ValidationError):
        QueryBlockedContextLimitResponse(
            reason="Conversation exceeds context limit",
            limit=value,
            maximum=10,
            actual=12,
        )


def test_audit_response_shape():
    entry = AuditQueryEntry(
        audit_id=1,
        user_id="juan@empresa.com",
        timestamp="2026-07-04T10:30:00Z",
        model="gpt-4",
        prompt_hash="abc123def456",
        was_duplicate_blocked=False,
        suspicious_pattern_detected=False,
        device="Chrome/Windows",
    )
    response = AuditResponse(total=250, queries=[entry])
    assert response.model_dump() == {
        "total": 250,
        "queries": [
            {
                "audit_id": 1,
                "user_id": "juan@empresa.com",
                "timestamp": "2026-07-04T10:30:00Z",
                "model": "gpt-4",
                "prompt_hash": "abc123def456",
                "was_duplicate_blocked": False,
                "suspicious_pattern_detected": False,
                "device": "Chrome/Windows",
                "pii_detected_input": False,
                "pii_detected_output": False,
                "pii_entities": [],
                "role": None,
                "denied_permission": None,
                # PRD-008 STORY-011. The entry above is constructed without
                # `session_id`, so `None` here is the default being asserted
                # rather than merely accommodated.
                "session_id": None,
                # PRD-011 D6 (STORY-010): additive, nullable, defaulted.
                "pattern_role": None,
                "pattern_action": None,
                # PRD-012 D9 (STORY-011): additive, nullable, defaulted.
                "profile": None,
                # PRD-013 6.10 (STORY-006): six nullable, two flags defaulted
                # to False.
                "ingress": None,
                "message_count": None,
                "input_tokens": None,
                "output_tokens": None,
                "streamed": False,
                "has_tool_calls": False,
                "conversation_key": None,
                "limit_exceeded": None,
                # PRD-015 Section 10 (STORY-007): additive, nullable, defaulted.
                "ignored_params": None,
                # PRD-020 D13 (STORY-006): five additive provider fields,
                # NULL / False by default.
                "provider": None,
                "upstream_model": None,
                "provider_trust": None,
                "pii_input_relaxed": False,
                "usage_estimated": False,
                # PRD-021 F7 (STORY-013): four additive real-time fields,
                # False / False / False / None by default.
                "streamed_realtime": False,
                "reasoning_shown": False,
                "stream_redaction_divergence": False,
                "completion_id": None,
                # PRD-022 F8 / D10 (STORY-003): seven additive fields, None by
                # default.
                "request_id": None,
                "attempt": None,
                "route_model": None,
                "fallback_reason": None,
                "skipped_providers": None,
                "cache_read_tokens": None,
                "cache_write_tokens": None,
                # PRD-025 STORY-012 (F8): four additive fields. `stream_owner`
                # was not passed, so its key is absent.
                "stream_state": None,
                "released_at": None,
                "reasoning_hash": None,
                "reasoning_chars": None,
            }
        ],
    }


def test_actions_response_shape():
    """PRD-016 Section 10 (STORY-016): the example entry, field for field, and
    `entries` as the only key -- no `total`, no `arguments_*`, no `session_id`."""
    entry = ActionDecisionEntry(
        id=41,
        timestamp="2026-11-20T14:02:11Z",
        user_id="dev-1",
        role="user",
        tool_call_id="call_9",
        tool_name="query",
        operation_kind="sql",
        target_preview="DROP TABLE users",
        decision="deny",
        rule="sql.ddl",
        reason="destructive SQL is not permitted: DROP",
        classifications=[
            ActionClassificationEntry(rule="sql.ddl", kind="sql", detail="DROP")
        ],
        policy_digest="sha256:3f1c",
    )
    assert ActionsResponse(entries=[entry]).model_dump() == {
        "entries": [
            {
                "id": 41,
                "timestamp": "2026-11-20T14:02:11Z",
                # Constructed without either, so `None` is the default asserted.
                "audit_id": None,
                "user_id": "dev-1",
                "role": "user",
                "tool_call_id": "call_9",
                "tool_name": "query",
                "operation_kind": "sql",
                "target_preview": "DROP TABLE users",
                "decision": "deny",
                "rule": "sql.ddl",
                "reason": "destructive SQL is not permitted: DROP",
                "granted_by": None,
                "classifications": [
                    {"rule": "sql.ddl", "kind": "sql", "detail": "DROP"}
                ],
                "policy_digest": "sha256:3f1c",
                # PRD-023 D21 / STORY-017: the gateway fields, at their /v1 defaults.
                "surface": "v1",
                "mcp_server": None,
                "skills": None,
                "linked_decision_id": None,
                "outcome": None,
                "duration_ms": None,
                "result_bytes": None,
                "result_flags": None,
            }
        ]
    }


def test_action_classification_entry_kind_defaults_to_none():
    """PRD-016 6.10: `tool.unknown` / `tool.malformed` carry no operation kind."""
    assert ActionClassificationEntry(rule="tool.unknown", detail="x").kind is None


def test_audit_query_entry_session_id_is_optional_with_a_none_default():
    """STORY-011 AC 6, asserted on the field rather than on a serialized row.

    `test_audit_response_shape` above shows what an omitted `session_id`
    serializes to; this shows *why* omitting it is allowed at all. A required
    field here would break every existing constructor -- the one in that test,
    and the projection in `app/routers/admin.py` for as long as any row
    predates the column.
    """
    field = AuditQueryEntry.model_fields["session_id"]

    assert field.is_required() is False
    assert field.default is None


def test_stats_response_shape():
    response = StatsResponse(
        total_queries=250,
        blocked_duplicates=12,
        blocked_suspicious=3,
        unique_users=8,
        success_rate="98.4%",
        top_models=["gpt-4", "claude-3-sonnet"],
        top_users=["juan@empresa.com", "maria@empresa.com"],
    )
    assert response.model_dump() == {
        "total_queries": 250,
        "blocked_duplicates": 12,
        "blocked_suspicious": 3,
        "unique_users": 8,
        "success_rate": "98.4%",
        "top_models": ["gpt-4", "claude-3-sonnet"],
        "top_users": ["juan@empresa.com", "maria@empresa.com"],
        "pii_detected_queries": 0,
        "top_pii_entities": [],
        # PRD-013 6.10 (STORY-006): additive, defaulted to 0.
        "input_tokens": 0,
        "output_tokens": 0,
        "blocked_usage_limits": 0,
        # PRD-016 F11 / Section 10 (STORY-016): additive, defaulted to 0.
        "actions_denied": 0,
        "actions_flagged": 0,
        "actions_allowed": 0,
        # PRD-022 F9 (STORY-015): additive /stats-only fallback figures,
        # defaulted to 0 / [].
        "fallback_answers": 0,
        "failed_attempts": 0,
        "answers_by_provider": [],
    }


def test_query_success_response_with_pii_signal_shape():
    response = QuerySuccessResponse(
        response="Sure, I'll draft a reply to <EMAIL_ADDRESS>.",
        audit_id=1,
        audit_ref="a" * 32,  # PRD-018 D14
        model_used="gpt-4",
        tokens_used=45,
        pii_redacted=True,
        pii_entities_masked=["EMAIL_ADDRESS"],
    )
    assert response.model_dump() == {
        "status": "SUCCESS",
        "response": "Sure, I'll draft a reply to <EMAIL_ADDRESS>.",
        "audit_id": 1,
        "audit_ref": "a" * 32,  # PRD-018 D14
        "model_used": "gpt-4",
        "tokens_used": 45,
        "pii_redacted": True,
        "pii_entities_masked": ["EMAIL_ADDRESS"],
    }


def test_query_success_response_pii_defaults_are_not_shared_between_instances():
    first = QuerySuccessResponse(
        response="a", audit_id=1, audit_ref="a" * 32, model_used="gpt-4", tokens_used=1
    )
    second = QuerySuccessResponse(
        response="b", audit_id=2, audit_ref="b" * 32, model_used="gpt-4", tokens_used=1
    )
    first.pii_entities_masked.append("PERSON")

    assert second.pii_entities_masked == []


def test_query_request_contract_is_unchanged():
    """`session_id` joined the contract in PRD-008 STORY-010.

    The name still reads "unchanged" because what it guards is unchanged: the
    field list is enumerated so that adding one is a decision somebody makes
    here, in a test, rather than a thing that happens. STORY-010 made it, and
    the two clauses below say what the new field promises -- optional and
    defaulted, so a client written against the previous release is unaffected.
    """
    assert sorted(QueryRequest.model_fields) == [
        "device",
        "model",
        "openrouter_api_key",
        "prompt",
        "session_id",
        "user_id",
    ]
    assert not QueryRequest.model_fields["user_id"].is_required()
    assert QueryRequest.model_fields["user_id"].default is None
    assert QueryRequest.model_fields["prompt"].is_required()
    assert not QueryRequest.model_fields["session_id"].is_required()
    assert QueryRequest.model_fields["session_id"].default is None


def test_query_request_accepts_a_uuid4_session_id_unchanged():
    """PRD-008 STORY-010 AC 1. Returned verbatim, not normalized or re-parsed:
    the value is written to the audit column as supplied."""
    session_id = "0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34"

    request = QueryRequest(prompt="hi", session_id=session_id)

    assert request.session_id == session_id


def test_query_request_omitting_session_id_is_none():
    """AC 2 at the model level. Absence is not something the validator has an
    opinion about."""
    assert QueryRequest(prompt="hi").session_id is None


@pytest.mark.parametrize(
    "value",
    [
        "not-a-uuid",
        "",
        "0f6c2e5a9b3d4c81a7f21d5e8c9b0a34",
        "{0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34}",
        "urn:uuid:0f6c2e5a-9b3d-4c81-a7f2-1d5e8c9b0a34",
        "0F6C2E5A-9B3D-4C81-A7F2-1D5E8C9B0A34",
        "d2b8f1e4-5c3a-11ee-9b0a-0242ac120002",
    ],
    ids=[
        "not-a-uuid",
        "empty",
        "unhyphenated",
        "braced",
        "urn",
        "uppercase",
        "version-1",
    ],
)
def test_query_request_refuses_anything_but_a_canonical_uuid4(value):
    """AC 3, and AC 1's "UUID4" taken literally.

    The last four cases all parse as UUIDs. They are refused because each is a
    *second representation of the same id*, and the id is a database key
    compared with `=` -- a value the harness never minted is one no `WHERE`
    clause will ever match.
    """
    with pytest.raises(ValidationError):
        QueryRequest(prompt="hi", session_id=value)


def test_query_request_session_id_error_names_the_field():
    """An integrating developer is told which field, not merely that something
    failed -- the error travels to them inside Pydantic's 422 body."""
    with pytest.raises(ValidationError) as caught:
        QueryRequest(prompt="hi", session_id="not-a-uuid")

    assert caught.value.errors()[0]["loc"] == ("session_id",)


def test_query_blocked_context_limit_response_accepts_redaction_characters():
    """PRD-012 STORY-010 AC 4: the third maximum, and the body of PRD-012
    Section 6.7, field for field. Additive: the two existing values and the
    rejected ones above are unchanged."""
    response = QueryBlockedContextLimitResponse(
        reason="Conversation exceeds redaction limit",
        limit="redaction_characters",
        maximum=200000,
        actual=231554,
    )
    assert response.model_dump() == {
        "status": "BLOCKED",
        "reason": "Conversation exceeds redaction limit",
        "limit": "redaction_characters",
        "maximum": 200000,
        "actual": 231554,
    }
    assert get_args(QueryBlockedContextLimitResponse.model_fields["limit"].annotation) == (
        "messages",
        "characters",
        "redaction_characters",
        # PRD-020 D9 (STORY-010): estimated_tokens added; the first three unchanged
        "estimated_tokens",
    )


# --- PRD-013 STORY-011: QueryBlockedUsageLimitResponse (Sections 6.7, 10) ----


def test_query_blocked_usage_limit_response_dumps_the_prd_body():
    """The PRD Section 10 example, field for field."""
    response = QueryBlockedUsageLimitResponse(
        reason="Usage limit reached",
        limit="tokens",
        maximum=1000000,
        actual=1003412,
        resets_at="2026-10-05T00:00:00Z",
    )
    assert response.model_dump() == {
        "status": "BLOCKED",
        "reason": "Usage limit reached",
        "limit": "tokens",
        "maximum": 1000000,
        "actual": 1003412,
        "resets_at": "2026-10-05T00:00:00Z",
    }


def test_query_blocked_usage_limit_response_is_the_last_member_of_query_response():
    """Reachable through the union `POST /query` declares, so the router passes
    it through as 200, and appended last so no existing member moves."""
    assert get_args(QueryResponse)[-1] is QueryBlockedUsageLimitResponse


@pytest.mark.parametrize("value", ["messages", "REQUESTS", "", "characters"])
def test_query_blocked_usage_limit_response_refuses_an_unknown_limit(value):
    """Only the two limits the gate checks exist."""
    with pytest.raises(ValidationError):
        QueryBlockedUsageLimitResponse(
            reason="Usage limit reached",
            limit=value,
            maximum=60,
            actual=61,
            resets_at="2026-10-05T00:00:00Z",
        )


def test_query_request_carries_no_limit_field():
    """PRD-013 Section 9.2: no request schema accepts a limit; limits come only
    from the credential-resolved identity."""
    assert not {"limit", "limits", "token_budget_daily", "requests_per_minute"} & set(
        QueryRequest.model_fields
    )


# --- PRD-020 STORY-010: the estimated_tokens maximum (D9) --------------------


def test_query_blocked_context_limit_response_accepts_estimated_tokens():
    """PRD-020 STORY-010 AC5: the fourth `limit` value, field for field."""
    response = QueryBlockedContextLimitResponse(
        reason="Conversation exceeds context limit",
        limit="estimated_tokens",
        maximum=8192,
        actual=31000,
    )
    assert response.model_dump() == {
        "status": "BLOCKED",
        "reason": "Conversation exceeds context limit",
        "limit": "estimated_tokens",
        "maximum": 8192,
        "actual": 31000,
    }
