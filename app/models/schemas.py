import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, List, Literal, Optional, Union

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    field_validator,
    model_serializer,
)

if TYPE_CHECKING:
    from app.services.tool_release import ToolOutcome


@dataclass(frozen=True)
class AnsweredBy:
    """Who answered a request (PRD-022 D17, F10): provider name, the answering
    catalogue id and the number of upstream calls made. Carried privately on
    `QuerySuccessResponse`; `/v1` surfaces it, `/query` does not.
    """

    provider: str
    model: str
    attempts: int


class QueryRequest(BaseModel):
    # Deprecated (PRD-005 Section 10): accepted for backward compatibility
    # only. Never trusted as identity -- the audited user id always comes
    # from the authenticated credential. A value that doesn't match the
    # credential is refused with 403 rather than silently overridden.
    user_id: Optional[str] = None
    prompt: str
    device: Optional[str] = None
    # PRD-020 D15: no default here. The router resolves None to the registry
    # default (file mode) or to the legacy "gpt-4"; an explicit value wins.
    model: Optional[str] = None
    openrouter_api_key: Optional[str] = None
    # The conversation this send belongs to (PRD-008 Section 10). Optional and
    # defaulted, so a client written against the previous release is unaffected:
    # omitting it writes NULL to the audit column and behaves exactly as before.
    #
    # A `str` and deliberately not `uuid.UUID`. The value round-trips to a TEXT
    # audit column and travels to ChatState as a string, and a type that
    # serializes differently on the way out would be a second representation of
    # the same id (STORY-010 Technical Notes).
    session_id: Optional[str] = None

    @field_validator("session_id")
    @classmethod
    def _validate_session_id(cls, value: Optional[str]) -> Optional[str]:
        """A canonical UUID4 string when present, or a 422 (PRD-008 STORY-010).

        Three properties, each deliberate:

        **`None` passes through untouched.** A request that omits the field must
        behave exactly as the current release does, so absence is not a case
        this validator has an opinion about.

        **Version 4.** `database.create_chat_session` mints `str(uuid.uuid4())`
        and takes no caller-supplied id, so a v1 id -- which carries a MAC
        address and a timestamp -- is not one this system ever issued.

        **The canonical spelling, via `str(parsed) == value`.** `{braces}`,
        `urn:uuid:` and uppercase hex all parse, and all are a *second
        representation of the same id*. That matters most in the one case
        nothing downstream would catch: with transcript persistence off the
        ownership check is a no-op and this value goes straight into the audit
        column, so an uppercase id would be filed under a spelling no
        `WHERE session_id = ?` will ever match. The alternative -- normalizing
        to `str(parsed)` -- is rejected because the id is written *as supplied*,
        and normalizing would edit the caller's value on the way past.
        """
        if value is None:
            return None

        try:
            parsed = uuid.UUID(value)
        except (ValueError, AttributeError, TypeError) as exc:
            raise ValueError(
                f"session_id must be a canonical lowercase UUID4 string, got {value!r}. "
                "Session ids are minted by the harness and echoed back unchanged; "
                "omit the field entirely to send without a session."
            ) from exc

        if parsed.version != 4 or str(parsed) != value:
            raise ValueError(
                f"session_id must be a canonical lowercase UUID4 string, got {value!r}. "
                "Session ids are minted by the harness and echoed back unchanged; "
                "omit the field entirely to send without a session."
            )

        return value


class QuerySuccessResponse(BaseModel):
    status: Literal["SUCCESS"] = "SUCCESS"
    response: str
    # PRD-018 D14 / O2: `audit_id` is an int whenever the row committed and
    # null when it was only journaled; `audit_ref` is the row's `write_id` on
    # every success. Both stay required (no default), so a forgotten arm is a
    # validation error, not a silent null.
    audit_id: Optional[int]
    audit_ref: str
    model_used: str
    tokens_used: int
    pii_redacted: bool = False
    pii_entities_masked: List[str] = []

    # PRD-017 STORY-010 DD-1: step 7c's `tool_release.ToolOutcome`, set by the
    # pipeline only when the upstream returned tool calls; `None` means no call
    # was evaluated. A private attribute, not a field: never serialized and
    # absent from the JSON schema, so `/query`'s body and OpenAPI do not move
    # (D17). Typed `Any` so this module imports nothing from `app`. Pydantic's
    # `__eq__` compares private attributes too, so two results are equal only
    # when both carry the same outcome (or neither does).
    _tool_outcome: Any = PrivateAttr(default=None)

    @property
    def tool_outcome(self) -> "Optional[ToolOutcome]":
        return self._tool_outcome

    # PRD-021 D8 / STORY-008: the model's reasoning, redacted whole, set by the
    # pipeline only when the caller holds `reasoning.view` and the answer is not
    # streamed in real time (otherwise it went to the sink per segment). Private
    # like `_tool_outcome`: never serialized, never persisted.
    _reasoning: Any = PrivateAttr(default=None)

    @property
    def reasoning(self) -> Optional[str]:
        return self._reasoning

    # PRD-021 STORY-010 (D-C): the collected upstream result, set only when step 7
    # streamed (the `/v1` router's `_Upstream` wrapper is not called then, and
    # `translate_result` needs the finish reason and token split). Private like
    # `_tool_outcome`; typed `Any` so this module imports nothing from `app`.
    _upstream_result: Any = PrivateAttr(default=None)

    @property
    def upstream_result(self) -> Any:
        return self._upstream_result

    # PRD-022 D17 / F10 / STORY-013: the answering provider, catalogue id and call
    # count, set on every real success. Private like `_tool_outcome`: never
    # serialized, so `/query`'s body and OpenAPI do not move. `None` on a result
    # built without the pipeline (a stub).
    _answered_by: Optional[AnsweredBy] = PrivateAttr(default=None)

    @property
    def answered_by(self) -> Optional[AnsweredBy]:
        return self._answered_by


class QueryBlockedDuplicateResponse(BaseModel):
    status: Literal["BLOCKED"] = "BLOCKED"
    reason: str
    first_query_at: str


class QueryBlockedSemanticDuplicateResponse(BaseModel):
    """The semantic duplicate hold (PRD-024 D11, Section 10).

    Deliberately not a subclass of `QueryBlockedDuplicateResponse`: the exact
    hold's body stays byte-identical, and every consumer that dispatches on the
    exact type must not catch this one by inheritance. `match` tells a client
    which tier held the request.
    """

    status: Literal["BLOCKED"] = "BLOCKED"
    reason: str
    first_query_at: str
    match: Literal["semantic"] = "semantic"


class QueryBlockedSuspiciousResponse(BaseModel):
    status: Literal["BLOCKED"] = "BLOCKED"
    reason: str
    pattern: str


class QueryBlockedForbiddenResponse(BaseModel):
    status: Literal["BLOCKED"] = "BLOCKED"
    reason: str
    required_permission: str


class QueryBlockedContextLimitResponse(BaseModel):
    """A conversation refused for being over a configured context limit (PRD-010 D2).

    `limit` names *which* configured maximum was hit, and only ever one is
    reported: `run_conversation` checks messages first and returns on the
    first breach, so a conversation over both is reported as `messages`. That is
    deliberate -- a caller shortening a conversation to fit the message count
    will be told about the character count on the next attempt, and a body that
    named both would imply the two were measured independently when the second
    was never reached.

    `maximum` is the configured limit as read for *that call*
    (`CONTEXT_MAX_MESSAGES` / `CONTEXT_MAX_CHARACTERS`), not a constant: it is
    echoed back so a client can see the bound it broke without reading the
    server's configuration.

    `redaction_characters` is the third maximum, PII redaction's (PRD-012
    Section 6.7, D4). Only a PII policy with `max_characters` set (`code`)
    reports it, from step 6, after both context limits have passed, so it is
    never reported alongside them. Its `maximum` is that policy's
    `max_characters` (`PII_MAX_CHARACTERS_CODE`) for that call, and `actual`
    counts only what the analyzer would process: covered roles, fenced blocks
    blanked, newlines not counted.

    `estimated_tokens` is PRD-020 D9's maximum: a model's `max_context_tokens`.
    It is reported from step 3 after the two character limits, so never beside
    them, and only for a model that declares one. `actual` is the D8 estimate of
    the conversation (and its tools), not a measured token count.
    """

    status: Literal["BLOCKED"] = "BLOCKED"
    reason: str
    limit: Literal["messages", "characters", "redaction_characters", "estimated_tokens"]
    maximum: int
    actual: int


class QueryBlockedUsageLimitResponse(BaseModel):
    """An authorized attempt refused for being over a usage limit (PRD-013 Section 6.7).

    `200` with a `BLOCKED` body on `/query`, like every other block there, and
    never `429` (D5): the `403` the brief mentions is the `/v1` mapping, and
    PRD-014 owns it. The body distinguishes the two limits and carries
    `resets_at` so that mapping can choose per limit.

    Only one limit is reported: the rate is checked first and the budget only
    if the rate passed, the rule `QueryBlockedContextLimitResponse` follows.
    `maximum` is the limit the identity was held to for that call (its
    override, else its role's entry, else `*`). `actual` is the count in the
    current minute's window for `requests` and the tokens used today for
    `tokens`. `resets_at` is UTC in the audit timestamp format: the end of the
    minute for `requests`, the next 00:00 UTC for `tokens`, both derived from
    the database's clock, never the instance's.
    """

    status: Literal["BLOCKED"] = "BLOCKED"
    reason: str
    limit: Literal["requests", "tokens"]
    maximum: int
    actual: int
    resets_at: str


QueryResponse = Union[
    QuerySuccessResponse,
    QueryBlockedDuplicateResponse,
    QueryBlockedSuspiciousResponse,
    QueryBlockedForbiddenResponse,
    QueryBlockedContextLimitResponse,
    # PRD-024 D11: before the usage-limit member, which stays last (a PRD-019
    # guard pins that position); no other member moves.
    QueryBlockedSemanticDuplicateResponse,
    # Last, so every existing member keeps its position in this plain union.
    QueryBlockedUsageLimitResponse,
]


class AuditQueryEntry(BaseModel):
    audit_id: int
    user_id: str
    timestamp: str
    model: Optional[str] = None
    prompt_hash: str
    was_duplicate_blocked: bool
    suspicious_pattern_detected: bool
    device: Optional[str] = None
    pii_detected_input: bool = False
    pii_detected_output: bool = False
    pii_entities: List[str] = []
    role: Optional[str] = None
    denied_permission: Optional[str] = None
    # The conversation this row came from (PRD-008 Section 5, story 8). The
    # column has been written since STORY-008 and threaded since STORY-009;
    # this is where it becomes readable, so that three rows that were one
    # conversation are visibly one conversation instead of a guess.
    #
    # Optional and defaulted because `None` is the honest answer for two whole
    # classes of row: everything written before this PRD, and every send that
    # carried no session (`POST /query` without the field, which PRD Section 3
    # promises keeps working). A required field here would break every existing
    # constructor, this file's tests included.
    #
    # No validator, deliberately. This is a *read* model: the value was already
    # checked as a canonical UUID4 at the write end by `QueryRequest`
    # (STORY-010), and revalidating on the way out would refuse to report rows
    # the database legitimately holds.
    session_id: Optional[str] = None
    # PRD-011 D6: which role the matched message had (`user`, `tool`, `system`,
    # `assistant`) and what the policy did with it (`block` or `flag`).
    # `suspicious_pattern_detected` above keeps its meaning -- "a pattern was
    # matched" -- and is therefore true for a flag too; `pattern_action` is the
    # field that tells the two cases apart.
    #
    # Optional, defaulted and unvalidated for `session_id`'s reasons: both are
    # NULL on every row without a pattern and on every row written before
    # PRD-011. A NULL action on a row that has a pattern means a block, which
    # is how the `blocked_suspicious` counters read it.
    pattern_role: Optional[str] = None
    pattern_action: Optional[str] = None
    # PRD-012 D9: the profile that ran (`chat`, `code`, or a custom name).
    # Under `code`, `pii_detected_output = False` means the response was not
    # analyzed, not that it was clean; this field is what says so. Optional,
    # defaulted and unvalidated for `session_id`'s reasons: NULL on every row
    # written before PRD-012 and on /query's foreign-session refusal.
    profile: Optional[str] = None
    # PRD-013 Sections 6.2 and 6.10: which door the request came through, how
    # big it was, what it cost, whether it was streamed or carried tool calls,
    # which conversation it belongs to, and which usage limit refused it.
    #
    # Optional, defaulted and unvalidated for `session_id`'s reasons. The six
    # nullable ones are NULL on every row written before PRD-013, and the two
    # token fields are also NULL when no upstream call was made or the
    # provider omitted the split. The two flags default to `False` rather than
    # `None` because the columns are `NOT NULL DEFAULT 0`: 0 is true of every
    # older row, since neither was possible then.
    #
    # `conversation_key` is a grouping aid; `session_id` stays authoritative
    # for chat rows. `dedup_key` is still not exposed (PRD-009 D5). A row with
    # `limit_exceeded` set is `success=true`, as a duplicate block is.
    ingress: Optional[str] = None
    message_count: Optional[int] = None
    input_tokens: Optional[int] = None
    output_tokens: Optional[int] = None
    streamed: bool = False
    has_tool_calls: bool = False
    conversation_key: Optional[str] = None
    limit_exceeded: Optional[str] = None
    # PRD-015 Section 10: the client parameter names `/v1` did not forward,
    # sorted and comma-joined. Optional, defaulted and unvalidated for
    # `session_id`'s reasons: NULL on every `/query` and chat row and on every
    # row written before PRD-015.
    ignored_params: Optional[str] = None
    # PRD-020 D13: verbatim passthrough of the five provider columns. NULL /
    # NULL / NULL / False / False on every row written before PRD-020 (and on
    # any row no PRD-020 caller wrote).
    provider: Optional[str] = None
    upstream_model: Optional[str] = None
    provider_trust: Optional[str] = None
    pii_input_relaxed: bool = False
    usage_estimated: bool = False
    # PRD-021 F7 / D14: verbatim passthrough of the four real-time columns.
    # False / False / False / None on every row written before PRD-021.
    streamed_realtime: bool = False
    reasoning_shown: bool = False
    stream_redaction_divergence: bool = False
    completion_id: Optional[str] = None
    # PRD-022 F8 / D10: ids, counts and labels only, never prompt text.
    request_id: Optional[str] = None
    attempt: Optional[int] = None
    route_model: Optional[str] = None
    fallback_reason: Optional[str] = None
    skipped_providers: Optional[str] = None
    cache_read_tokens: Optional[int] = None
    cache_write_tokens: Optional[int] = None
    # PRD-025 F8: the real-time stream's state (`open`, `closed`, `incomplete`),
    # when it was first released and the hash and length of the delivered
    # reasoning. Never the reasoning itself (D9). NULL on every other row (OD6).
    stream_state: Optional[str] = None
    released_at: Optional[str] = None
    reasoning_hash: Optional[str] = None
    reasoning_chars: Optional[int] = None
    stream_owner: Optional[str] = Field(
        None,
        description=(
            "Process holding the stream. Present only for a caller with "
            "audit:read:all; the key is absent otherwise."
        ),
    )

    # PRD-025 F8: the one field whose key can be absent. A field that was not
    # passed is dropped; every other field serialises as before. No return
    # annotation: `-> dict` would replace this model's OpenAPI schema.
    @model_serializer(mode="wrap")
    def _drop_unset_stream_owner(self, handler):
        data = handler(self)
        if "stream_owner" not in self.model_fields_set:
            data.pop("stream_owner", None)
        return data


class AuditResponse(BaseModel):
    total: int
    queries: List[AuditQueryEntry]


class ActionClassificationEntry(BaseModel):
    # PRD-016 Section 6.10: the decoded form of one element of the
    # `classifications` JSON column, as `action_audit._classifications_json`
    # writes it. `kind` is null when the classifier reported no operation
    # (`tool.unknown`, `tool.malformed`).
    rule: str
    kind: Optional[str] = None
    detail: str


class ActionDecisionEntry(BaseModel):
    # PRD-016 F11 / Section 10: one `action_decisions` row, with exactly the
    # fields of the Section 10 example, in its order.
    #
    # `arguments_preview` and `arguments_hash` are deliberately absent (Section
    # 10), for the reason PRD-009 D5 gives for `dedup_key`: they are storage
    # aids, not something a reader of the audit needs. `session_id` is absent
    # too, because the Section 10 example omits it (orchestrator decision,
    # STORY-016 plan Q1).
    #
    # `reason` is the stored column, returned as stored and never rebuilt
    # (orchestrator decision, STORY-014/015 plans; PRD 6.10 amended).
    #
    # A read model with no validators, for `AuditQueryEntry.session_id`'s
    # reasons: the values were checked at the write end.
    id: int
    timestamp: str
    audit_id: Optional[int] = None
    user_id: str
    role: str
    tool_call_id: str
    tool_name: str
    operation_kind: Optional[str] = None
    target_preview: Optional[str] = None
    decision: str
    rule: str
    reason: str
    granted_by: Optional[str] = None
    classifications: List[ActionClassificationEntry]
    policy_digest: str
    # PRD-023 D21 / STORY-017: the gateway fields of PRD 10, defaulted so a
    # `/v1` row (and every existing construction) keeps working. `result_hash`,
    # `arguments_canonical_hash` and `mcp_config_digest` stay off the wire, as
    # `arguments_hash` does: storage aids, not something an audit reader needs.
    # `skills` is the decoded JSON column; `result_flags` elements are strings
    # or `{"list","pattern_id"}` / `{"uninspected"}` objects (STORY-014).
    surface: str = "v1"
    mcp_server: Optional[str] = None
    skills: Optional[List[str]] = None
    linked_decision_id: Optional[int] = None
    outcome: Optional[str] = None
    duration_ms: Optional[int] = None
    result_bytes: Optional[int] = None
    result_flags: Optional[List[Any]] = None


class SkillEntry(BaseModel):
    # PRD-023 D21 / PRD 10: a fixed whitelist. Never `instructions`, never a
    # server URL or credential name; the `Skill` dataclass holds none of them.
    id: str
    version: str
    description: str
    tools: List[str]
    requires: List[str]
    roles: List[str]


class SkillsResponse(BaseModel):
    # `mcp_config_digest` is null while MCP is off (PRD-017 D20).
    skills: List[SkillEntry]
    mcp_config_digest: Optional[str] = None


class ActionsResponse(BaseModel):
    # PRD-016 Section 10 / F11: `entries` only. Unlike `AuditResponse` there is
    # no `total`: the PRD defines none, and `count_action_decisions()` takes no
    # `user_id`, so a scoped total would have no source (F10).
    entries: List[ActionDecisionEntry]


class DiscoveryEntry(BaseModel):
    # PRD-025 F8 / Section 10: one `mcp_discovery` row, without `write_id`.
    # `skills` and `servers` are the stored comma-joined text. A read model with
    # no validators: `method` is a plain str and nullable columns are Optional.
    id: int
    timestamp: str
    user_id: str
    role: Optional[str] = None
    method: str
    skills: Optional[str] = None
    servers: Optional[str] = None
    tool_count: Optional[int] = None
    withheld_count: Optional[int] = None
    catalogue_digest: Optional[str] = None
    prompt_name: Optional[str] = None
    mcp_config_digest: str


class DiscoveryResponse(BaseModel):
    # PRD-025 Section 10: `total` counts every matching row, not only `entries`.
    total: int
    entries: List[DiscoveryEntry]


class StorageBreakerResponse(BaseModel):
    """`BreakerStatus` as is (PRD-018 Section 10)."""

    state: Literal["closed", "open", "half_open"]
    since: str
    consecutive_failures: int
    last_failure_class: Optional[str] = None
    retry_after_seconds: Optional[int] = None


class StorageJournalResponse(BaseModel):
    # `open` is False when this process opened no journal; `headroom_bytes` is
    # the admission reserve (workers x 64 KiB), not free bytes; the held_back_*
    # pair is what stays on disk and is never retried by this process.
    open: bool
    entries: int
    bytes: int
    max_bytes: int
    headroom_bytes: int
    oldest_timestamp: Optional[str] = None
    draining: bool
    adopted_files: int
    held_back_entries: int
    held_back_files: int


class StorageCountersResponse(BaseModel):
    # Keys are "<op>:<class>"; process-local, reset on restart (PRD-018 D16).
    retries: dict[str, int]
    exhausted: dict[str, int]
    breaker_opens: int
    journal_appended: int
    journal_drained: int
    torn_tail_discarded: int
    # PRD-025 Section 10: stream rows recorded ahead, and stalled audit writes.
    stream_rows_opened: int
    stream_rows_closed: int
    stream_rows_swept: int
    audit_writes_stalled: int


class StorageStatusResponse(BaseModel):
    """GET /storage/status (PRD-018 F8, Section 10)."""

    instance: str
    breaker: StorageBreakerResponse
    journal: StorageJournalResponse
    counters: StorageCountersResponse


class ProviderStatusResponse(BaseModel):
    # One entry per registry provider; the breaker is PRD-018's, reused as is
    # (`since` is always a timestamp: the last transition, or construction).
    breaker: StorageBreakerResponse


class ProviderCountersResponse(BaseModel):
    # Keys are "<provider>:<kind>" / "<provider>:<reason>"; process-local,
    # reset on restart (PRD-022 D12).
    attempts_failed: dict[str, int]
    fallback_answers: int
    skipped: dict[str, int]
    breaker_opens: int


class ProvidersStatusResponse(BaseModel):
    """GET /providers/status (PRD-022 F9, Section 10).

    No message field anywhere: the breaker holds a failure `kind` only (T10).
    """

    instance: str
    providers: dict[str, ProviderStatusResponse]
    counters: ProviderCountersResponse


class ProviderAnswerCount(BaseModel):
    provider: str
    count: int


class StatsResponse(BaseModel):
    total_queries: int
    blocked_duplicates: int
    blocked_suspicious: int
    unique_users: int
    success_rate: str
    top_models: List[str]
    top_users: List[str]
    pii_detected_queries: int = 0
    top_pii_entities: List[str] = []
    # PRD-013 Section 6.10: sums over every row with NULL as 0, and the count
    # of usage-limit refusals (0 until STORY-011 writes any).
    input_tokens: int = 0
    output_tokens: int = 0
    blocked_usage_limits: int = 0
    # PRD-022 F9 / Section 10: answers from a candidate after the first, rows
    # that ran an attempt and failed, and answers per provider (top N).
    fallback_answers: int = 0
    failed_attempts: int = 0
    answers_by_provider: List[ProviderAnswerCount] = []
    # PRD-016 F11 / Section 10: decision counts over the whole action_decisions
    # table, 0 when empty.
    actions_denied: int = 0
    actions_flagged: int = 0
    actions_allowed: int = 0
