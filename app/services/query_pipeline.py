import contextvars
import dataclasses
import functools
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Literal, Optional, Sequence, Tuple, Union

from app.config import settings
from app.db import audit_journal, storage_counters
from app.db.database import (
    find_semantic_candidates,
    insert_dedup_embedding,
    mark_audit_log_failed,
)
from app.db.errors import AuditUnavailableError, StorageError, WriteAheadError
from app.models.messages import Message, ToolCallSpec, conversation_shape_violation
from app.models.schemas import (
    AnsweredBy,
    QueryBlockedContextLimitResponse,
    QueryBlockedDuplicateResponse,
    QueryBlockedForbiddenResponse,
    QueryBlockedSemanticDuplicateResponse,
    QueryBlockedSuspiciousResponse,
    QueryBlockedUsageLimitResponse,
    QuerySuccessResponse,
)
# PRD-017 STORY-010 DD-5: called through their modules (`action_policy.
# evaluate_all(...)`), so a test's monkeypatch of the source module reaches the
# pipeline, the rule `action_policy._classify` documents.
from app.services import (
    action_adapters,
    action_audit,
    action_config,
    action_policy,
    mcp_config,
    tool_release,
)
from app.services.audit_logger import _TIMESTAMP_FORMAT, AuditRef, log_query
from app.services.authz import (
    PERMISSION_QUERY_BYOK,
    PERMISSION_QUERY_SUBMIT,
    PERMISSION_REASONING_VIEW,
    PERMISSION_STREAM_REALTIME,
    PermissionDenied,
    authorize,
    authorize_route,
    holds,
)
from app.services.conversation_key import conversation_key
from app.services.delivery import DeliverySink, StageName, Visibility
from app.services.duplicate_checker import (
    DuplicateCheckError,
    check_duplicate,
    dedup_context_hash,
    dedup_key,
    dedup_parts,
    hash_prompt,
)
from app.services.identity import Identity
from app.services import provider_registry
from app.services.provider_registry import Route
from app.services.stream_assembly import phase_of
from app.services.stream_redaction import (
    GateResult,
    OutputGate,
    gate_applies,
    reasoning_policy,
    redact_reasoning,
)
# PRD-022 STORY-012: the chain modules, called as attributes (`chain.run(...)`) so a
# test's monkeypatch of the source module reaches the pipeline.
from app.services.upstream import chain, chain_config, health
from app.services.upstream import (
    ChainExhausted,
    GenerationParams,
    ReasoningDelta,
    TextDelta,
    ToolCallDelta,
    ToolParams,
    UpstreamError as OpenRouterError,
    UpstreamEvent,
    UpstreamRequest,
    UpstreamResult as OpenRouterResult,
    call_upstream as call_openrouter,
    collect,
    dropped_params_for,
    stream_upstream,
)
from app.services.pattern_config import get_profile
from app.services.pattern_detector import inspect, strip_fenced_blocks
from app.services.pii_policy import PiiPolicy, get_pii_policy
from app.services.pii_redactor import PiiRedactorError, redact, redact_for_policy
# PRD-024 STORY-008: the semantic tier. `semantic_duplicates` and `semantic_model`
# are stdlib-only, so importing them keeps the feature-off import graph free of
# `app.services.embedder` and onnxruntime (D10). The embedder itself is bound
# lazily by `_bind_embedder`, only when the mode is not off.
from app.services.semantic_duplicates import (
    SemanticMatch,
    best_match,
    eligibility,
    encode_embedding,
    veto_fingerprint,
)
from app.services.semantic_model import MODEL_VERSION
# By name into this module, not `usage_limits.admit`: the suite replaces
# `query_pipeline.admit` and `query_pipeline.charge` to spy on the gate and
# the charge or fail them, the binding rule `_redact` documents for `redact`.
from app.services.usage_estimate import estimate_tokens
from app.services.usage_limits import admit, charge

QueryPipelineResult = Union[
    QuerySuccessResponse,
    QueryBlockedDuplicateResponse,
    QueryBlockedSuspiciousResponse,
    QueryBlockedForbiddenResponse,
    QueryBlockedContextLimitResponse,
    # PRD-024 D11: mirrors `QueryResponse`, usage-limit stays last.
    QueryBlockedSemanticDuplicateResponse,
    QueryBlockedUsageLimitResponse,
]

ContextLimit = Literal["messages", "characters", "estimated_tokens"]

# The doors a call site may name (PRD-013 Sections 6.8, 6.9): `/query`, the
# chat UI, and `/v1`, which PRD-014 adds. None is a direct caller.
Ingress = Literal["query", "chat", "v1"]

logger = logging.getLogger(__name__)

# PRD-024: rebindable by name, like `redact` and `admit`: a test replaces
# `query_pipeline.embed` / `query_pipeline.token_count` (and MODEL_VERSION) with
# fakes, and `_bind_embedder` then imports nothing. They stay None until the
# first request that runs step 4b, so with the mode off `app.services.embedder`
# (and onnxruntime) are never imported (D10).
embed: Optional[Callable[[str], Any]] = None
token_count: Optional[Callable[[str], int]] = None


class InvalidConversationError(Exception):
    """The conversation is structurally malformed: a programming error.

    Unreachable from any ingress in this PRD (Section 9.2 invariants) --
    run_query always builds one well-formed user turn, ChatState's history
    is built only from stored, already-answered exchanges (D4), and `/v1`
    checks the same D6 rules at its edge first (PRD-017 STORY-008).
    Raised before dedup_key, authorization, or any log_query call, so it
    writes no audit row. Neither the router nor ChatState catches it.
    """


#: The `error_message` of an audit row whose decisions could not be recorded (D8).
_ACTION_AUDIT_FAILED = "action audit failed"


class ActionAuditError(Exception):
    """The decisions of a tools response could not be recorded (PRD-017 D8, F7; PRD-018 D13).

    Raised after the success row was committed or journaled and its decisions
    could be neither written nor journaled, or when the row itself could be
    neither committed nor journaled on a response with decisions (PRD-018 6.7,
    R2: no row exists then, so nothing is marked failed).

    The pipeline logs the user and `audit_id` at ERROR, makes a best-effort
    attempt to mark that row `success = 0` so a retry is not held as a duplicate,
    and raises this with a fixed message (no driver text, because `/v1` sends
    the message to the client). `/v1` maps it to 500 `internal_error`, retryable,
    and nothing is released (T5). `/query` never reaches it: it sends no `tools`,
    so no calls come back (D17, D18).
    """


def _has_tool_turns(messages: Sequence[Message]) -> bool:
    """The request half of D19: an assistant `tool_calls` turn or a `tool` turn.

    A pure function of the conversation, so step 1b computes it once and every
    row carries it, whichever arm writes the row. The response half (the
    upstream carried calls) is known only from step 7c on.
    """
    return any(m.role == "tool" or bool(m.tool_calls) for m in messages)


def _validate_conversation(messages: Sequence[Message]) -> None:
    # PRD-017 D6, Section 6.3: the same helper as the `/v1` edge, so step 0 is
    # the programming-error guard behind it (PRD-010 Section 6.1).
    if not messages:
        raise InvalidConversationError("messages must not be empty")
    violation = conversation_shape_violation(messages)
    if violation is not None:
        index, rule = violation
        raise InvalidConversationError(f"messages[{index}]: {rule}")


def _alias_input(identity: Identity) -> Optional[action_policy.AliasInput]:
    """PRD-023 D15, F9: the `/v1` alias mapping for step 7c, or None.

    None unless `MCP_ENABLED` and `MCP_V1_ALIAS_PREFIXES` is non-empty, in which
    case `mcp_config` is not consulted at all (D20). Config only: no database read.
    """
    if not settings.MCP_ENABLED:
        return None
    prefixes = mcp_config.get_config().v1_prefixes
    if not prefixes:
        return None
    return action_policy.AliasInput(prefixes, mcp_config.visible_tools(identity))


def _context_limit_exceeded(
    messages: Sequence[Message],
) -> Optional[Tuple[ContextLimit, int, int]]:
    """The limit this conversation breaks as (limit, maximum, actual), or None.

    Messages are checked first and the function returns on the first breach
    (PRD-010 D2), so a conversation over both limits is reported as `messages`
    and the character count is never computed for it. Only one limit is ever
    reported: a body naming both would imply they were measured independently.

    Both maxima are read off `settings` **here, per call** rather than captured
    at import. Two reasons: a process that read them once could not be
    reconfigured without a restart, and every test in this suite sets them with
    `monkeypatch.setattr(settings, ...)`, which a module-level constant would
    silently ignore (STORY-008 Technical Notes).

    The comparison is strict `>`: a conversation exactly at the maximum is
    within the limit, not over it.

    The character count is every turn's `content` plus every tool call's
    `arguments` (PRD-017 D12, Section 6.5); ids and names are not counted. The
    PII size limit at step 6 never counts arguments (`_analyzable_characters`,
    D13).
    """
    message_count = len(messages)
    if message_count > settings.CONTEXT_MAX_MESSAGES:
        return "messages", settings.CONTEXT_MAX_MESSAGES, message_count

    # PRD-017 D12: a history call's arguments are text the model reads, so they
    # count toward the limit like content. Arguments only, as Section 6.5 states;
    # a conversation without calls sums exactly today's terms.
    character_count = sum(
        len(message.content) + sum(len(call.arguments) for call in message.tool_calls)
        for message in messages
    )
    if character_count > settings.CONTEXT_MAX_CHARACTERS:
        return "characters", settings.CONTEXT_MAX_CHARACTERS, character_count

    return None


def _estimated_tokens_exceeded(
    messages: Sequence[Message],
    route: Route,
    tools: Optional[ToolParams],
) -> Optional[Tuple[ContextLimit, int, int]]:
    """`("estimated_tokens", maximum, actual)` when the conversation outgrows the model, else None.

    PRD-020 D9, T10: the route's `max_context_tokens` (the catalogued model's,
    or the passthrough role's) against the D8 estimate of what would be sent.
    A model that declares none is skipped before any estimate is computed, so
    legacy mode and every model without the key behave exactly as before (D1).

    The estimate is `usage_estimate.estimate_tokens` over the pre-redaction
    `messages` (step 3 precedes step 6) with the request's tools counted, at the
    provider's `estimate_chars_per_token`. It is a heuristic, a mitigation for
    sending an oversized conversation and not proof of the server's real window.
    Strict `>`, like the two character limits: exactly the maximum proceeds.
    """
    maximum = route.capabilities.max_context_tokens
    if maximum is None:
        return None
    actual = estimate_tokens(
        messages,
        ("", ()),
        route.provider.estimate_chars_per_token,
        tools=tools.tools if tools is not None else None,
    )
    if actual > maximum:
        return "estimated_tokens", maximum, actual
    return None


def _break_glass_refused(identity: Identity, ingress: Optional[Ingress]) -> bool:
    """Whether step 2b refuses this identity on this door (PRD-013 Section 6.8, D4).

    The marker is the credential, not the role: only `resolve(ADMIN_TOKEN)`
    sets `break_glass`. A user token with the `admin` role, and an
    `Identity("admin", "admin")` built directly, both carry False and are never
    refused here.

    Fails closed: `None` -- a direct call that named no door -- is in no
    allowed set, so the break-glass identity is refused there too (T9).

    The allowed set is read off `settings` **here, per call**, for the reason
    `_context_limit_exceeded` gives. It can only tighten: the setting's
    validator rejects `v1`, so no configuration admits the token there.

    Module-level, so the check-order tests can spy on it by name.
    """
    return identity.break_glass and ingress not in settings.break_glass_ingresses


def _analyzable_characters(messages: Sequence[Message], policy: PiiPolicy) -> int:
    """How many characters step 6 would hand the analyzer under `policy`.

    Only messages whose role the policy covers count: `code`'s `system` turn is
    not analyzed, so it costs nothing (PRD-012 D3). A covered message is
    measured as the analyzer sees it -- `strip_fenced_blocks(content)` when the
    policy skips fences, `content` otherwise -- and every newline is left out.
    A blanked fence is nothing but newlines, so fenced content counts zero; a
    newline in prose is a run of one, costs the analyzer nothing either, and is
    left out by the same rule (PRD-012 Section 6.7, "newline runs not
    counted"). Lengths only: nothing here calls the analyzer.

    Content only: a `tool` turn counts when the policy covers `tool` (`code`
    does), and tool-call arguments never count, because they never reach the
    analyzer (PRD-017 D13). Step 3 counts them (D12).
    """
    total = 0
    for message in messages:
        if message.role not in policy.input_roles:
            continue
        text = strip_fenced_blocks(message.content) if policy.skip_fenced_blocks else message.content
        total += len(text) - text.count("\n")
    return total


def _redaction_limit_exceeded(
    messages: Sequence[Message], policy: PiiPolicy
) -> Optional[Tuple[int, int]]:
    """(maximum, actual) when the analyzable characters break `policy`'s limit, or None.

    None without counting when the policy has no limit -- `chat`, whose
    `max_characters` is None because CONTEXT_MAX_CHARACTERS already bounds it
    -- and when PII_REDACTION_ENABLED is off. The master switch turns off every
    policy (PRD-012 Section 9.3): with nothing analyzed there is no redaction
    for size to get past, and "exceeds redaction limit" would be untrue. It is
    read here, per call, for the reason _context_limit_exceeded gives; the
    maximum is the policy's, which pii_policy.load() builds from settings.

    The comparison is strict `>`, as at step 3: a conversation exactly at the
    maximum is within the limit.
    """
    if policy.max_characters is None or not settings.PII_REDACTION_ENABLED:
        return None
    actual = _analyzable_characters(messages, policy)
    if actual > policy.max_characters:
        return policy.max_characters, actual
    return None


def _redact(text: str, policy: PiiPolicy) -> Tuple[str, list[str]]:
    """Mask `text` under `policy`: the one redaction call steps 6 and 8 make.

    A policy without `structure_safe` (`chat`) is redact(), called by **this
    module's** name, byte for byte today's path (PRD-012 Section 2). The name
    is load-bearing: the suite replaces `query_pipeline.redact` to spy on it,
    fail it or count it, and redact_for_policy() reaches `pii_redactor.redact`
    instead, a binding those patches never touch. For `chat` both return the
    same value (STORY-008 AC 5), so this is a choice of binding, not of
    behaviour. The branch mirrors the one inside redact_for_policy(), so the
    two cannot disagree about which path `chat` takes.

    Any other policy (`code`) goes through redact_for_policy(). Both raise
    PiiRedactorError; the caller's redaction-error arm handles either.
    """
    if not policy.structure_safe:
        return redact(text)
    return redact_for_policy(text, policy)


@dataclasses.dataclass(frozen=True)
class _Prepared:
    """What one route may receive at step 6: the messages, the final turn's entities, relaxed or not."""

    messages: tuple[Message, ...]
    entities: tuple[str, ...]
    relaxed: bool


@dataclasses.dataclass(frozen=True)
class _OverLimit:
    """The conversation breaks the policy's redaction size limit for this route (PRD-012 D4)."""

    maximum: int
    actual: int


def _prepare_input(
    messages: Sequence[Message], policy: PiiPolicy, route: Route
) -> Union[_Prepared, _OverLimit]:
    """Step 6 for one route: the size limit, then the redaction of every covered turn.

    PRD-022 6.3, D16, T3: always from the raw `messages`, so a fallback route never
    receives text redacted for another route's trust. Pure and silent: it logs and
    writes nothing, the caller owns the rows. `PiiRedactorError` propagates
    unchanged (fail closed). The body is step 6 as PRD-012 / PRD-020 D7 wrote it.
    """
    # Named apart from the pipeline's `relaxed`: the source guard in
    # tests/test_query_pipeline_pii_relaxation.py counts that decision once.
    skip_input = route.relaxes_input()
    over = None if skip_input else _redaction_limit_exceeded(messages, policy)
    if over is not None:
        return _OverLimit(*over)

    # Every role the policy covers is redacted, history included (PRD-010
    # D5): history must never leave the process unmasked, whatever its
    # source -- under `code` too, because a /v1 caller writes its own
    # `assistant` turns (PRD-012 T7). `chat` covers every role, so it is
    # today's "redact every message". Only the final turn's entities
    # count toward the audit's PII fields (PRD-010 D7): re-redacting history
    # that already passed once is not a new PII event, or every later row of
    # a session would misreport one. The final turn is `user` or `tool` (step
    # 0, PRD-017 D7), and both policies cover both roles. A `tool` turn's
    # content is redacted like any covered turn (PRD-017 Section 6.5);
    # assistant `tool_calls` are not (D13).
    #
    # Relaxed (PRD-020 D7): the loop is bypassed. The original messages go
    # upstream as received (same objects, tool fields included) and no entity
    # is recorded.
    redacted_messages: list[Message] = list(messages) if skip_input else []
    input_entities: list[str] = []
    last_index = len(messages) - 1
    for index, message in enumerate([] if skip_input else messages):
        if message.role not in policy.input_roles:
            # The same object, every field included, so it reaches upstream
            # byte-identical: `code`'s `system` turn, the client's own prompt
            # (PRD-012 D3). Every policy covers `user`, `assistant` and `tool`,
            # so no turn that carries tool fields takes this branch.
            redacted_messages.append(message)
            continue
        redacted_content, entities = _redact(message.content, policy)
        # `replace`, not `Message(role, content)`: an assistant turn's
        # `tool_calls` and a tool turn's `tool_call_id` go upstream as received.
        # Arguments are never redacted; only `content` reaches `_redact`
        # (PRD-012 Section 6.5, PRD-017 D13).
        redacted_messages.append(dataclasses.replace(message, content=redacted_content))
        if index == last_index:
            input_entities = entities
    return _Prepared(tuple(redacted_messages), tuple(input_entities), skip_input)


def _forces_tool(tools: Optional[ToolParams]) -> bool:
    """Whether the request forces a tool call (PRD-022 F4): `required`, or a named function.

    `auto`, `none` and no `tool_choice` are not forced."""
    if tools is None:
        return False
    choice = tools.tool_choice
    return choice == "required" or (choice is not None and not isinstance(choice, str))


def _merge_ignored_params(
    edge: Optional[str], dropped: Sequence[str], route: Optional[Route]
) -> Optional[str]:
    """The success row's `ignored_params`: the edge's names, then `name@provider` per adapter drop.

    PRD-022 6.5, D4. Nothing dropped returns the edge value unchanged (None stays
    None), so an OpenAI-compatible route is byte-identical to PRD-020/021."""
    if not dropped or route is None:
        return edge
    names = edge.split(",") if edge else []
    for name in dropped:
        tagged = f"{name}@{route.provider.name}"
        if tagged not in names:
            names.append(tagged)
    return ",".join(names)


def _route_fields(route: Optional[Route]) -> dict:
    """The three audit columns taken from the resolved Route (PRD-020 D13, T8).

    From the Route, never from the upstream result: `model_used` stays the
    requested id. All None when no route exists yet (steps 0-2 denials)."""
    if route is None:
        return {"provider": None, "upstream_model": None, "provider_trust": None}
    return {
        "provider": route.provider.name,
        "upstream_model": route.upstream_model,
        "provider_trust": route.provider.trust,
    }


def _bind_embedder() -> None:
    """Import the embedder on first use and bind its two functions by name.

    Only `_semantic_step` calls this, after the mode gate, so feature-off never
    reaches it. A name a test already replaced is kept (PRD-024 STORY-008).
    The rebinding is idempotent; a race between two first requests is benign.
    """
    global embed, token_count
    if embed is None or token_count is None:
        from app.services import embedder

        embed = embed or embedder.embed
        token_count = token_count or embedder.token_count


@dataclasses.dataclass(frozen=True)
class _Semantic:
    """What step 4b decided, computed once and threaded to every later row (PRD-024 6.7).

    `outcome`/`match_id`/`similarity` are the three `semantic_*` columns; the
    rest is the storage payload for `_store_embedding` and is set only when an
    embedding was computed. Never logged: the vector and `veto_hash` are
    derived from the raw prompt (T7).
    """

    outcome: Optional[str] = None
    match_id: Optional[int] = None
    similarity: Optional[float] = None
    # Set only on outcome `blocked`: the matched row's timestamp, for the hold's
    # body. Not a column, so not in `row_fields`.
    first_query_at: Optional[str] = None
    vector: Any = None
    veto_hash: Optional[str] = None
    context_hash: Optional[str] = None
    model_version: Optional[str] = None

    @property
    def row_fields(self) -> dict:
        return {
            "semantic_outcome": self.outcome,
            "semantic_match_id": self.match_id,
            "semantic_similarity": self.similarity,
        }


#: Feature off, or a row written before step 4b: every `semantic_*` NULL.
NO_SEMANTIC = _Semantic()


def _semantic_step(
    identity: Identity,
    messages: Sequence[Message],
    profile_name: str,
) -> _Semantic:
    """Step 4b (PRD-024 6.1, 6.5, D13): the semantic duplicate decision.

    Runs after the exact hold missed and before patterns. Off returns NO_SEMANTIC
    before anything else (no key work, no import, no inference, no lookup).
    This decides and never writes: a match is `shadow` (answered) or, in
    `enforce`, `blocked` with the matched row's timestamp, and `run_conversation`
    writes the hold row (PRD-024 F8, D11).
    `dedup_parts` is computed here, gated, rather than at step 1, so the off path
    stays byte-identical; it cannot fail, because `dedup_key` already validated
    the conversation.

    A lookup `StorageError` raises DuplicateCheckError (fail closed, as the exact
    tier). An inference error yields outcome `error` and the request continues.
    """
    if settings.DUPLICATE_SEMANTIC_MODE == "off":
        return NO_SEMANTIC
    parts = dedup_parts(identity.user_id, messages)
    anchor = parts.anchor_text
    profiles = settings.semantic_profiles
    min_words = settings.DUPLICATE_SEMANTIC_MIN_WORDS
    # Profile and short are decided without loading the tokenizer.
    reason = eligibility(
        settings.DUPLICATE_SEMANTIC_MODE, profile_name, profiles, anchor, min_words, 0
    )
    if reason is not None:
        return _Semantic(outcome=reason)
    try:
        _bind_embedder()
        reason = eligibility(
            settings.DUPLICATE_SEMANTIC_MODE,
            profile_name,
            profiles,
            anchor,
            min_words,
            token_count(anchor),
        )
        if reason is not None:
            return _Semantic(outcome=reason)
        vec = embed(anchor)
    except Exception as exc:
        # T7: the user and the exception type only, never text, vector or message.
        logger.error(
            "semantic embedding failed: user_id=%s error=%s",
            identity.user_id,
            type(exc).__name__,
        )
        return _Semantic(outcome="error")
    context_hash = dedup_context_hash(identity.user_id, parts)
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    try:
        candidates = find_semantic_candidates(
            identity.user_id,
            context_hash,
            MODEL_VERSION,
            since,
            settings.DUPLICATE_SEMANTIC_MAX_CANDIDATES,
        )
    except StorageError as exc:
        raise DuplicateCheckError(f"Duplicate lookup failed: {exc}") from exc
    decision = best_match(
        vec, candidates, settings.semantic_threshold(profile_name), anchor
    )
    payload = dict(
        vector=vec,
        veto_hash=veto_fingerprint(anchor),
        context_hash=context_hash,
        model_version=MODEL_VERSION,
    )
    if isinstance(decision, SemanticMatch):
        if settings.DUPLICATE_SEMANTIC_MODE == "enforce":
            # The caller holds the request; the vector stays in the payload but
            # is never stored for a hold (PRD-024 F8).
            return _Semantic(
                outcome="blocked",
                match_id=decision.audit_id,
                similarity=decision.similarity,
                first_query_at=decision.timestamp,
                **payload,
            )
        return _Semantic(
            outcome="shadow",
            match_id=decision.audit_id,
            similarity=decision.similarity,
            **payload,
        )
    return _Semantic(
        outcome=decision.reason,
        match_id=decision.audit_id,
        similarity=decision.similarity,
        **payload,
    )


def _store_embedding(user_id: str, audit_ref, semantic: _Semantic) -> None:
    """Store the anchor's embedding beside its committed audit row (PRD-024 F5, D13).

    Called only after the pattern-block row and the step-8 success row. A
    journal-only row (`audit_id is None`) gets none. A failure is logged at
    ERROR with ids only and never raised: the response is delivered.
    """
    if (
        semantic.vector is None
        or audit_ref.audit_id is None
        or audit_ref.timestamp is None
    ):
        return
    try:
        insert_dedup_embedding(
            audit_ref.audit_id,
            user_id,
            semantic.context_hash,
            audit_ref.timestamp,
            semantic.model_version,
            semantic.veto_hash,
            encode_embedding(semantic.vector),
        )
    except Exception as exc:
        logger.error(
            "semantic embedding insert failed: user_id=%s audit_id=%s error=%s",
            user_id,
            audit_ref.audit_id,
            type(exc).__name__,
        )


class _SafeSink:
    """Wraps a DeliverySink so a fault in it never reaches the pipeline (PRD-021 D18, 6.3).

    A sink is a courtesy to a reader; the request, its audit row and its charge
    do not depend on it. Each method calls the real one and swallows any
    Exception; the first fault of a request logs one line naming the user and
    the method, never a payload (T9). Only built when a sink was passed: with
    `sink=None` the pipeline computes and emits nothing."""

    def __init__(self, sink: DeliverySink, user_id: str) -> None:
        self._sink = sink
        self._user_id = user_id
        self._faulted = False

    def _call(self, method: str, *args: Any) -> None:
        try:
            getattr(self._sink, method)(*args)
        except Exception:
            if not self._faulted:
                self._faulted = True
                logger.warning("delivery sink failed: user_id=%s method=%s", self._user_id, method)

    def stage(self, name: StageName) -> None:
        self._call("stage", name)

    def phase(self, name: Any, action_kind: Any = None) -> None:
        self._call("phase", name, action_kind)

    def content(self, text: str) -> None:
        self._call("content", text)

    def reasoning(self, text: str) -> None:
        self._call("reasoning", text)

    def committed(self, completion_id: str) -> None:
        self._call("committed", completion_id)


def _close_stream(events: Iterator[UpstreamEvent]) -> None:
    """Close the upstream iterator of one streamed attempt (PRD-025 D3).

    A generator closes its response and client here. An iterator with no `close`
    is left alone, and a fault while closing is logged and dropped, so it never
    replaces the error that is leaving.
    """
    close = getattr(events, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:
        logger.warning("upstream stream close failed: error=%s", type(exc).__name__)


def _reasoning_evidence(delivered: str) -> dict[str, Any]:
    """The row's proof of the reasoning a request delivered (PRD-025 F5, D9).

    `delivered` is what the pipeline handed to the sink, concatenated, or the
    redacted reasoning a buffered response returns: never the raw text, and only
    its hash and length leave here. Both are None when nothing was delivered.
    """
    if delivered == "":
        return {"reasoning_hash": None, "reasoning_chars": None}
    # Identity for well-formed text. A surrogate pair split across two deltas
    # becomes its character and a lone surrogate U+FFFD, where `hash_prompt`
    # would raise and lose the row.
    text = delivered.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")
    return {"reasoning_hash": hash_prompt(text), "reasoning_chars": len(text)}


# PRD-018 D10/T5 (R1): a refusal is a release, and every refusal arm below
# writes its row through `log_query`. When that row can be neither committed nor
# journaled, `AuditUnavailableError` propagates and the request is refused with
# 503 instead of returning the refusal (and, at the upstream-error and
# output-redaction arms, instead of 502/500).
def _deny(
    identity: Identity,
    prompt: str,
    device: Optional[str],
    # Required, and deliberately not defaulted or closed over: this helper is
    # the single log_query call site serving every authorization arm, and
    # a captured variable is how one of them silently stops passing the session
    # on. Required means a forgotten arm is a TypeError, not a NULL nobody
    # notices for a release. (PRD-008 STORY-009)
    session_id: Optional[str],
    # Required for the same reason as session_id: a forgotten arm is a
    # TypeError, not a NULL key. A NULL-key row can never serve as a prior query
    # once the lookup matches on the key, which silently disables the control
    # for that path (PRD-009 Risk 6). The name shadows the imported dedup_key()
    # inside this helper, harmlessly -- it only passes the value on.
    dedup_key: Optional[str],
    # Required for the same reason as session_id and dedup_key: a forgotten
    # arm is a TypeError, not a NULL that makes a `code` row's
    # pii_detected_output = 0 read as clean (PRD-012 D9). `str`, not Optional:
    # after run_conversation's resolution it is never None.
    profile: str,
    # Required for the same reason as the three above (PRD-013 Section 6.9):
    # a forgotten arm is a TypeError, not a row that cannot say which door it
    # came through, how big it was, which conversation it belongs to or how it
    # was delivered. `streamed` is required too, although the story names
    # three: a defaulted False would quietly mislabel a PRD-014 SSE refusal.
    # The parameter name shadows the imported conversation_key() inside this
    # helper, harmlessly, like dedup_key above.
    ingress: Optional[Ingress],
    message_count: int,
    conversation_key: Optional[str],
    streamed: bool,
    # Required for the same reason as the five above (PRD-015 STORY-007): a
    # forgotten authorization arm is a TypeError, not a `/v1` row that
    # silently claims the client got everything it asked for.
    ignored_params: Optional[str],
    # Required for the same reason as the six above (PRD-017 D19): a forgotten
    # authorization arm is a TypeError, not a tool-turn row that claims no
    # tool calls were involved.
    has_tool_calls: bool,
    # Required for the same reason as the seven above (PRD-021 STORY-009, F7):
    # a forgotten authorization arm is a TypeError, not a row that cannot say
    # whether the reply was delivered in real time. Every caller passes False:
    # a refusal opens no upstream.
    streamed_realtime: bool,
    reasoning_shown: bool,
    exc: PermissionDenied,
    reason: str,
    # Required for the same reason as the seven above (PRD-020 D13, STORY-007):
    # a forgotten arm is a TypeError, not a row that cannot say where the
    # request was routed. None for every arm at or before the model check.
    route: Optional[Route],
    *,
    # Required for the same reason as the arms above (PRD-022 D10): a
    # forgotten authorization arm is a TypeError, not a refusal row that
    # cannot be joined to its request.
    request_id: str,
) -> QueryBlockedForbiddenResponse:
    log_query(
        **_route_fields(route),
        request_id=request_id,
        user_id=identity.user_id,
        prompt=prompt,
        device=device,
        success=True,
        role=identity.role,
        denied_permission=exc.permission,
        session_id=session_id,
        dedup_key=dedup_key,
        profile=profile,
        ingress=ingress,
        message_count=message_count,
        conversation_key=conversation_key,
        streamed=streamed,
        ignored_params=ignored_params,
        has_tool_calls=has_tool_calls,
        streamed_realtime=streamed_realtime,
        reasoning_shown=reasoning_shown,
    )
    return QueryBlockedForbiddenResponse(reason=reason, required_permission=exc.permission)


# PRD-025 D8, F4: `error_message` of the last-resort failure row is this and the
# exception's class name. Never its message (D9, T11).
_LAST_RESORT_ERROR = "internal error after the upstream call"

# The arm of the run in progress on this thread, registered by `run_conversation`
# once an upstream call is possible; None before that.
_LAST_RESORT: contextvars.ContextVar[Optional[Callable[[BaseException], None]]] = (
    contextvars.ContextVar("query_pipeline_last_resort", default=None)
)


def _with_last_resort(run: Callable[..., Any]) -> Callable[..., Any]:
    """Give `run` a last-resort failure row for whatever leaves it (PRD-025 D8, F4).

    The arm is a closure the body registers, so it reads the body's live locals
    and nothing is re-indented. The exception leaves unchanged.
    """

    @functools.wraps(run)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        token = _LAST_RESORT.set(None)
        try:
            return run(*args, **kwargs)
        except BaseException as exc:
            arm = _LAST_RESORT.get()
            if arm is not None:
                arm(exc)
            raise
        finally:
            _LAST_RESORT.reset(token)

    return guarded


@_with_last_resort
def run_conversation(
    identity: Identity,
    messages: Sequence[Message],
    device: Optional[str],
    model: str,
    openrouter_api_key: Optional[str],
    params: Optional[GenerationParams] = None,
    call_openrouter: Callable[..., OpenRouterResult] = call_openrouter,
    session_id: Optional[str] = None,
    *,
    # PRD-021 6.2: the streamed counterpart of `call_openrouter`, injectable the
    # same way; taken only when step 2d said `upstream_streamed`.
    stream_upstream: Callable[..., Iterator[UpstreamEvent]] = stream_upstream,
    # Chosen by the call site, never by a request field: no schema carries it,
    # so the permissive profile cannot be requested by a caller (PRD-011
    # Section 6.6, D2, T1). None means PATTERN_PROFILE_DEFAULT. Keyword-only so
    # no positional caller can pass it by accident; run_query passes nothing.
    profile: Optional[str] = None,
    # PRD-013 Section 6.9: the door this request came through, chosen by the
    # call site like `profile` -- "query" (run_query's default), "chat"
    # (ChatState), "v1" (PRD-014). None for direct callers, the test suite and
    # scripts/, where NULL is the honest record; tests/test_query_pipeline_
    # audit_fields.py fails if a production call site omits it.
    ingress: Optional[Ingress] = None,
    # Whether the response is delivered as SSE. Always False until PRD-014.
    streamed: bool = False,
    # PRD-015 Section 7.3: the request keys `/v1` did not forward, as
    # v1_translate names them, passed by the router (STORY-009) and recorded
    # on every row below. None for every other door; run_query passes nothing.
    ignored_params: Optional[str] = None,
    # PRD-017 Section 4, D11: the `/v1` router's ToolParams (STORY-008), passed
    # to step 7 only when set, as `params` is; every other door passes nothing
    # (D17).
    tools: Optional[ToolParams] = None,
    # PRD-021 D18, Section 6.9: where progress is reported, passed only by an
    # ingress that shows it (the `/v1` router, the chat UI). None -- every other
    # caller, `run_query` included -- computes and emits nothing.
    sink: Optional[DeliverySink] = None,
) -> QueryPipelineResult:
    # PRD-022 F8, D10: one id per call, minted before anything can write a row,
    # and carried by every row this call writes (refusals, the upstream-failure
    # row, the success row). It is the join key between a request's rows; the
    # chain's later attempts share it. Never read from the request.
    request_id = str(uuid.uuid4())
    # Step 0 (PRD Section 6.1): structural validation, before anything else
    # can run -- a malformed conversation is a programming error, not an
    # outcome, so it writes no audit row.
    _validate_conversation(messages)
    # PRD-017 D7: the audit prompt is the final turn, user or tool -- what this
    # request added. Validation guarantees it is one of the two.
    prompt = messages[-1].content

    # The profile name, resolved once, here, because every row this function
    # writes records it -- the forbidden arms included (PRD-012 D9). It is a
    # pure function of the argument and one setting, so resolving it before
    # authorization cannot change the check order: the same argument step 1
    # makes for the key. Step 5 looks the name up; step 6 reads its policy.
    profile_name = profile if profile is not None else settings.PATTERN_PROFILE_DEFAULT

    # Step 1: computed once, before authorization, on purpose (PRD-009
    # Section 6.1): it is pure, so it cannot change the check order, and
    # every row this function writes -- denials included -- carries it.
    # dedup_key runs over the raw conversation as received (STORY-007).
    # Step 1b (PRD-013 Sections 6.1-6.3) follows the same argument: the
    # message count as received, before redaction, and the conversation key
    # over the raw text are both pure, so computing them here cannot change
    # the check order, and every row below carries them.
    key = dedup_key(identity.user_id, messages)
    message_count = len(messages)
    conv_key = conversation_key(identity.user_id, messages)
    # PRD-017 D19, the request half of `has_tool_calls`: pure too, so every row
    # below carries it. The response half joins it at step 7c.
    request_has_tool_turns = _has_tool_turns(messages)

    # Step 1c: admission headroom (PRD-018 D10, Section 6.8 Bounds; T5).
    # Before step 2, so a refused request writes no row (there may be no room
    # for one) and pays for no upstream call; steps 0-1b above are pure. Every
    # worker already in flight keeps W x 64 KiB to journal its rows, so a paid
    # answer is never withheld for lack of space. AuditHeadroomError is an
    # AuditUnavailableError: /query and /v1 answer 503, the chat UI an
    # internal_error bubble, through their existing arms (STORY-011 R2). A
    # no-op when no journal is open.
    audit_journal.check_admission_headroom()

    # PRD-021 D18: the sink, wrapped once so no fault in it reaches the request.
    # Stage events below depend on configuration only (T10), never on a finding.
    safe = _SafeSink(sink, identity.user_id) if sink is not None else None

    # Step 2: authorize / model / BYOK.
    if safe is not None:
        safe.stage("checking_permissions")
    try:
        authorize(identity, PERMISSION_QUERY_SUBMIT)
    except PermissionDenied as exc:
        return _deny(
            identity, prompt, device, session_id=session_id, dedup_key=key,
            # PRD-021 F7: refused before step 2d, so nothing is known and nothing was sent.
            streamed_realtime=False, reasoning_shown=False,
            profile=profile_name, ingress=ingress, message_count=message_count,
            conversation_key=conv_key, streamed=streamed,
            ignored_params=ignored_params, has_tool_calls=request_has_tool_turns, exc=exc,
            reason="Missing required permission", route=None,
            request_id=request_id,
        )

    try:
        # PRD-020 D3: one resolution here; the Route is carried to the audit rows.
        route = authorize_route(identity, model)
    except PermissionDenied as exc:
        return _deny(
            identity, prompt, device, session_id=session_id, dedup_key=key,
            streamed_realtime=False, reasoning_shown=False,
            profile=profile_name, ingress=ingress, message_count=message_count,
            conversation_key=conv_key, streamed=streamed,
            ignored_params=ignored_params, has_tool_calls=request_has_tool_turns, exc=exc,
            reason="Model not permitted for this role", route=None,
            request_id=request_id,
        )

    if openrouter_api_key is not None:
        try:
            authorize(identity, PERMISSION_QUERY_BYOK)
        except PermissionDenied as exc:
            return _deny(
                identity, prompt, device, session_id=session_id, dedup_key=key,
                streamed_realtime=False, reasoning_shown=False,
                profile=profile_name, ingress=ingress, message_count=message_count,
                conversation_key=conv_key, streamed=streamed,
                ignored_params=ignored_params, has_tool_calls=request_has_tool_turns, exc=exc,
                reason="Missing required permission", route=None,
                request_id=request_id,
            )
        # PRD-020 D10: the caller's key goes only to a provider declared
        # `byok: true`. Refused before 2b/2c, so nothing is sent or charged.
        # A label on the row like `query:model:{model}`, never an RBAC permission.
        if not route.provider.byok:
            return _deny(
                identity, prompt, device, session_id=session_id, dedup_key=key,
                streamed_realtime=False, reasoning_shown=False,
                profile=profile_name, ingress=ingress, message_count=message_count,
                conversation_key=conv_key, streamed=streamed,
                ignored_params=ignored_params, has_tool_calls=request_has_tool_turns,
                exc=PermissionDenied(f"query:byok:{route.provider.name}"),
                reason="Missing required permission", route=None,
                request_id=request_id,
            )

    # Step 2b: break-glass ingress policy (PRD-013 Sections 6.1, 6.8; D4, F12, T9).
    #
    # After every authorization arm, so the three arms above run first and
    # unchanged (Section 9.1). Before the usage gate, so a refused break-glass
    # attempt consumes no one's window and is never charged.
    #
    # It reuses the forbidden arm: one row, `success=True`, and the existing
    # QueryBlockedForbiddenResponse, which the chat UI's forbidden bubble
    # already renders. "ingress:break_glass" is a label on the row, as
    # `query:model:{model}` is -- never an RBAC permission, so it is not in
    # authz's _KNOWN_PERMISSIONS and no role can be granted it. The admin
    # role's model-allowlist bypass is untouched (Section 6.8, last bullet).
    if _break_glass_refused(identity, ingress):
        return _deny(
            identity, prompt, device, session_id=session_id, dedup_key=key,
            streamed_realtime=False, reasoning_shown=False,
            profile=profile_name, ingress=ingress, message_count=message_count,
            conversation_key=conv_key, streamed=streamed,
            ignored_params=ignored_params, has_tool_calls=request_has_tool_turns,
            exc=PermissionDenied("ingress:break_glass"),
            reason="Break-glass credential not permitted on this ingress",
            route=route,
            request_id=request_id,
        )

    # Step 2c: the usage gate (PRD-013 Sections 6.1, 6.5-6.7; D7, D8, F10).
    #
    # Lettered, not renumbered: three PRDs and the comments below cite steps
    # 3-8 by number. The break-glass arm (2b) sits directly above.
    #
    # The position is the decision (D7). After every authorization arm, so a
    # caller without `query:submit` learns nothing about limits and consumes
    # no one's window (T11) -- it has no usage_daily row at all. Before the
    # context limit, the duplicate check and patterns, so every authorized
    # attempt counts toward the rate, including the ones those steps refuse:
    # a looping agent's retries are mostly duplicates (T2), and a resend after
    # a forced failure is an attempt too (PRD-009 T3).
    #
    # The switch is read here, per call, for the reason _context_limit_exceeded
    # gives. Off means admit() is not called and no statement touches
    # usage_daily: the pipeline's round trips are exactly the pre-PRD-013 ones.
    #
    # BYOK spends the caller's own key, so it is rate-limited but not held to
    # the budget (D8). `admission` is kept in a local: step 7b charges the
    # `day` it was counted against, so a request straddling midnight is
    # charged to the day it was admitted.
    #
    # admit() fails closed (T7): a counter outage raises UsageLimitError,
    # which propagates with no row written and nothing sent upstream -- the
    # router maps it to 500 beside DuplicateCheckError, ChatState to the
    # internal-error bubble.
    #
    # A refusal is `success=True`, unlike step 3: a verdict was reached and
    # the row names it in a dedicated column, `limit_exceeded` (PRD-013
    # Section 6.2) -- the rule step 3's comment states. It carries the key like
    # every row, and find_duplicate_timestamp excludes it, so a prompt refused
    # today is not held as a duplicate when sent again after the reset (D6).
    # None when the switch is off, which step 7b reads as "charge nothing".
    admission = None
    if settings.USAGE_LIMITS_ENABLED:
        if safe is not None:
            safe.stage("checking_usage")
        admission = admit(identity, charges_budget=openrouter_api_key is None)
        if not admission.admitted:
            refusal = admission.refusal
            log_query(
                **_route_fields(route),
                request_id=request_id,
                # PRD-021 F7: refused before the upstream opened: nothing was delivered.
                streamed_realtime=False,
                reasoning_shown=False,
                user_id=identity.user_id,
                prompt=prompt,
                device=device,
                success=True,
                role=identity.role,
                limit_exceeded=refusal.limit,
                session_id=session_id,
                dedup_key=key,
                profile=profile_name,
                ingress=ingress,
                message_count=message_count,
                conversation_key=conv_key,
                streamed=streamed,
                ignored_params=ignored_params,
                has_tool_calls=request_has_tool_turns,
            )
            return QueryBlockedUsageLimitResponse(
                reason="Usage limit reached",
                limit=refusal.limit,
                maximum=refusal.maximum,
                actual=refusal.actual,
                resets_at=refusal.resets_at,
            )

    # Step 2d: visibility (PRD-021 Section 6.1, F3, T8).
    #
    # After 2c on purpose: a caller refused above must not learn from timing
    # that its role holds a streaming grant, and no refusal computes it. The
    # grants are read with holds(), never authorize(): holds() has no
    # RBAC_ENABLED bypass, so RBAC off cannot hand every caller real time (T8).
    # Computed only when a sink was passed; `None` means nothing is forwarded
    # and step 7 stays today's. Step 7 (STORY-006) reads this local.
    visibility: Optional[Visibility] = None
    if safe is not None:
        visibility = Visibility.compute(
            streaming_enabled=settings.STREAMING_ENABLED,
            holds_realtime=holds(identity, PERMISSION_STREAM_REALTIME),
            holds_reasoning=holds(identity, PERMISSION_REASONING_VIEW),
            caps=route.capabilities,
            ingress=ingress,
            streamed=streamed,
        )
    realtime_request = bool(visibility is not None and visibility.realtime)

    # Step 3: context limits (STORY-008; PRD Sections 6.1 and 6.5, D2).
    #
    # The position is the decision. It sits **after** all three authorization
    # arms, so a caller without `query:submit` is told they lack the permission
    # and learns nothing about how this deployment is configured. It sits
    # **before** check_duplicate, so an over-limit conversation neither consults
    # the duplicate window nor lands in it -- it never got a verdict, so it is
    # not a query anyone asked twice.
    #
    # `success=False`, unlike the three arms below, and that is not an
    # oversight. A duplicate/suspicious/forbidden row is `success=True` because
    # a verdict was reached and the row itself names it in a dedicated column.
    # `audit_logs` has no column for "over the context limit" and this story
    # adds none, so the reason goes in `error_message` with success unset --
    # the same shape the upstream-error arm uses. It also makes the row
    # unusable as a prior query (PRD-009 Section 6.3), which is exactly right
    # for an attempt that never reached the model. The cost is that these rows
    # count against `success_rate`; PRD Section 9.2 T7 accepts it.
    #
    # PRD-020 D9: a third check follows the two character limits, the model's
    # `max_context_tokens` against the estimate. First breach wins, so it is not
    # computed for a conversation that already broke an earlier limit.
    exceeded = _context_limit_exceeded(messages) or _estimated_tokens_exceeded(
        messages, route, tools
    )
    if exceeded is not None:
        limit, maximum, actual = exceeded
        log_query(
            **_route_fields(route),
            request_id=request_id,
            # PRD-021 F7: refused before the upstream opened: nothing was delivered.
            streamed_realtime=False,
            reasoning_shown=False,
            user_id=identity.user_id,
            prompt=prompt,
            device=device,
            success=False,
            error_message=f"context limit: {limit} {actual} > {maximum}",
            session_id=session_id,
            dedup_key=key,
            profile=profile_name,
            ingress=ingress,
            message_count=message_count,
            conversation_key=conv_key,
            streamed=streamed,
            ignored_params=ignored_params,
            has_tool_calls=request_has_tool_turns,
        )
        return QueryBlockedContextLimitResponse(
            reason="Conversation exceeds context limit",
            limit=limit,
            maximum=maximum,
            actual=actual,
        )

    # Step 4: duplicate.
    #
    # identity.user_id is the credential-resolved id, never the request body's,
    # so a caller cannot choose whose window they are checked against
    # (PRD-009 Section 9.1, F5). The key is the one derived above, once: the
    # control checks exactly what every row records.
    if safe is not None:
        safe.stage("checking_duplicates")
    duplicate_result = check_duplicate(identity.user_id, key)

    if duplicate_result.is_duplicate:
        log_query(
            **_route_fields(route),
            request_id=request_id,
            # PRD-021 F7: refused before the upstream opened: nothing was delivered.
            streamed_realtime=False,
            reasoning_shown=False,
            user_id=identity.user_id,
            prompt=prompt,
            device=device,
            was_duplicate_blocked=True,
            success=True,
            session_id=session_id,
            dedup_key=key,
            profile=profile_name,
            ingress=ingress,
            message_count=message_count,
            conversation_key=conv_key,
            streamed=streamed,
            ignored_params=ignored_params,
            has_tool_calls=request_has_tool_turns,
        )
        return QueryBlockedDuplicateResponse(
            reason="Duplicate query within 24 hours",
            first_query_at=duplicate_result.first_query_at,
        )

    # Step 4b (PRD-024 6.1): the semantic tier, after the exact hold missed and
    # before patterns (in `shadow` a pattern block still wins and still stores
    # its embedding; see the hold below). Every row from here on carries `semantic.row_fields`; the rows
    # above it (denials, refusals, the exact hold) leave the columns NULL.
    semantic = _semantic_step(identity, messages, profile_name)

    # In `enforce` a semantic hold wins over a pattern block (PRD step order: 4b
    # before 5); in `shadow` a pattern block still wins and stores its embedding.
    # The hold is written like the exact one (same fields, `was_duplicate_blocked`)
    # plus the semantic columns; it stores no embedding, so it is never a
    # candidate and never extends the 24 h window (PRD-024 D11, F8).
    if semantic.outcome == "blocked":
        log_query(
            **_route_fields(route),
            request_id=request_id,
            streamed_realtime=False,
            reasoning_shown=False,
            user_id=identity.user_id,
            prompt=prompt,
            device=device,
            was_duplicate_blocked=True,
            success=True,
            session_id=session_id,
            dedup_key=key,
            profile=profile_name,
            ingress=ingress,
            message_count=message_count,
            conversation_key=conv_key,
            streamed=streamed,
            ignored_params=ignored_params,
            has_tool_calls=request_has_tool_turns,
            **semantic.row_fields,
        )
        return QueryBlockedSemanticDuplicateResponse(
            reason="Similar query within 24 hours",
            first_query_at=semantic.first_query_at,
        )

    # Step 5: patterns, over the whole conversation under the profile's role
    # matrix (PRD-011 Sections 6.1, 6.4, 7/F5). The position is unchanged:
    # after every authorization arm and the duplicate check, before redaction,
    # so the raw text is inspected and never the masked one. Both settings are
    # read here, per call, for the reason _context_limit_exceeded gives.
    #
    # Only `content` is inspected. A `tool` turn takes the profile's `tool`
    # cell, and a history call's `arguments` are never pattern-inspected: they
    # are the model's proposal, which the action policy classifies (PRD-017
    # D13, Section 6.5).
    #
    # An unknown profile is a call-site bug and raises PatternConfigError here.
    # An earlier arm that wrote a row has already returned, and its row records
    # the name the call site passed -- which is what ran, as far as it went.
    if safe is not None:
        safe.stage("inspecting_prompt")
    scan_ceiling = settings.PATTERN_MAX_SCAN_CHARACTERS
    inspection = inspect(messages, get_profile(profile_name), max_scan_characters=scan_ceiling)
    for index in inspection.truncated:
        # PRD-011 Section 9.2, T9: the user id, the index and both lengths,
        # never the content. Deliberately not an audit column: the ceiling is a
        # backstop far above anything CONTEXT_MAX_CHARACTERS admits.
        logger.warning(
            "pattern scan truncated: user_id=%s message_index=%d length=%d scanned=%d",
            identity.user_id,
            index,
            len(messages[index].content),
            scan_ceiling,
        )

    if inspection.block is not None:
        block = inspection.block
        # The role goes to the audit and never to the body (PRD-011 D7).
        # `block.action` is always "block" here -- inspect() puts nothing
        # else in `.block` -- and is passed rather than spelled so the hit
        # stays the one source of what was done.
        block_ref = log_query(
            **_route_fields(route),
            **semantic.row_fields,
            request_id=request_id,
            # PRD-021 F7: refused before the upstream opened: nothing was delivered.
            streamed_realtime=False,
            reasoning_shown=False,
            user_id=identity.user_id,
            prompt=prompt,
            device=device,
            suspicious_pattern=block.pattern,
            success=True,
            session_id=session_id,
            dedup_key=key,
            pattern_role=block.role,
            pattern_action=block.action,
            profile=profile_name,
            ingress=ingress,
            message_count=message_count,
            conversation_key=conv_key,
            streamed=streamed,
            ignored_params=ignored_params,
            has_tool_calls=request_has_tool_turns,
        )
        # PRD-024 F5: a block row's anchor is stored too, so a resent paraphrase
        # of a blocked prompt is recognised. Failure is logged, never raised.
        _store_embedding(identity.user_id, block_ref, semantic)
        return QueryBlockedSuspiciousResponse(
            reason="Suspicious pattern detected",
            pattern=block.pattern,
        )

    # The flag arm (PRD-011 Sections 6.1, 6.7, F6): the first outcome in this
    # pipeline that writes a row and then continues. Written here, at step 5,
    # so a flagged request that later fails upstream leaves two rows -- the
    # flag and the failure -- rather than one row trying to say both. One row
    # names one hit: the first flag in walk order; further flags are not
    # recorded (a second table is PRD-013's). A block above has already
    # returned, so a flag followed by a block leaves only the block row.
    # `chat` has no flag cell. `code` flags `assistant` turns (PRD-015 D9),
    # which `/v1` reaches once its router is mounted (STORY-009) -- until then
    # only tests do. Its `tool` cell is reached by any D6-valid conversation
    # with a tool turn, which step 0 has admitted since PRD-017 STORY-005. `/v1`
    # forwards such turns once its edge stops refusing them (PRD-017 STORY-008).
    if inspection.flags:
        first_flag = inspection.flags[0]
        log_query(
            **_route_fields(route),
            **semantic.row_fields,
            request_id=request_id,
            # PRD-021 F7: refused before the upstream opened: nothing was delivered.
            streamed_realtime=False,
            reasoning_shown=False,
            user_id=identity.user_id,
            prompt=prompt,
            device=device,
            suspicious_pattern=first_flag.pattern,
            success=True,
            session_id=session_id,
            dedup_key=key,
            pattern_role=first_flag.role,
            pattern_action=first_flag.action,
            profile=profile_name,
            ingress=ingress,
            message_count=message_count,
            conversation_key=conv_key,
            streamed=streamed,
            ignored_params=ignored_params,
            has_tool_calls=request_has_tool_turns,
        )

    # Step 6: redact input per the profile's PII policy (PRD-012 Sections
    # 6.1, 6.3, F8). Resolved once per request, from the name step 5 resolved:
    # `chat` for /query and the chat UI, a name without a PII policy falls
    # back to `chat` (D8).
    policy = get_pii_policy(profile_name)

    # PRD-022 6.1: the request's chain, asked once. A model with no chain takes
    # PRD-020/021's single call: step 6 inline, one `call_openrouter` /
    # `stream_upstream`, no health, no deadline. A streamed request walks the same
    # chain as a buffered one (STORY-014, 6.6): `stream_attempt` below keeps fresh
    # per-attempt state, and `released` closes the fallback window (D9).
    streamed_step = bool(visibility is not None and visibility.upstream_streamed)
    req_chain = chain_config.chain_for(model, ingress)
    chained = len(req_chain.candidates) > 1

    # PRD-020 D7, 6.6, T4: decided once, by the Route alone (an internal
    # provider that declares `pii: relaxed`, with the PII switch on) -- never
    # from a request field, role, profile or host. It skips only input
    # redaction and the code size limit: patterns above and output redaction
    # below are unchanged. `pii_detected_input=0` on such a row means not
    # analyzed, and `pii_input_relaxed` records that it was a decision.
    relaxed = route.relaxes_input()
    # PRD-021 T10: configuration only -- the switch and the route, never a finding.
    # PRD-022: on a chain this is the primary's decision and is emitted once; the
    # primary's capability / BYOK / deadline skips now precede its redaction.
    if safe is not None and settings.PII_REDACTION_ENABLED and not relaxed:
        safe.stage("masking_input")

    # The two step-6 rows, as local functions so the chain's per-candidate
    # `prepare` writes the very rows the single call does. They take `route` by
    # that name: the source guard wants `**_route_fields(route),` first after
    # the log call, and the census counts these as the same two sites as before.
    def _log_redaction_failed(route: Route, relaxed: bool, exc: PiiRedactorError) -> None:
        log_query(
            **_route_fields(route),
            **semantic.row_fields,
            request_id=request_id,
            # PRD-021 F7: refused before the upstream opened: nothing was delivered.
            streamed_realtime=False,
            reasoning_shown=False,
            pii_input_relaxed=relaxed,
            user_id=identity.user_id,
            prompt=prompt,
            device=device,
            success=False,
            error_message=str(exc),
            session_id=session_id,
            dedup_key=key,
            profile=profile_name,
            ingress=ingress,
            message_count=message_count,
            conversation_key=conv_key,
            streamed=streamed,
            ignored_params=ignored_params,
            has_tool_calls=request_has_tool_turns,
        )

    # The redaction size limit (PRD-012 Sections 6.1, 6.7; D4, T5). Here, at
    # the head of step 6 and not in step 3, because what it measures depends
    # on the policy: which roles are covered and how much sits inside fences.
    # So a refused conversation has already passed authorization, the
    # duplicate check and patterns -- a pattern block wins over it, and a flag
    # row above is followed by this one.
    #
    # Fail closed: over the limit, nothing is analyzed and nothing goes
    # upstream. There is deliberately no skip-and-flag alternative, not even
    # as an unused setting: skipping is forwarding unmasked text (D4).
    # `success=False` for step 3's reason, which also means the row can never
    # serve as a prior query (PRD-009 Section 6.3): the same request sent
    # after the operator raises the limit is answered, not held. `chat` has
    # no limit, so /query and the chat UI cannot reach this arm.
    def _refuse_redaction_limit(
        route: Route, relaxed: bool, over: _OverLimit
    ) -> QueryBlockedContextLimitResponse:
        log_query(
            **_route_fields(route),
            **semantic.row_fields,
            request_id=request_id,
            # PRD-021 F7: refused before the upstream opened: nothing was delivered.
            streamed_realtime=False,
            reasoning_shown=False,
            pii_input_relaxed=relaxed,
            user_id=identity.user_id,
            prompt=prompt,
            device=device,
            success=False,
            error_message=f"redaction limit: characters {over.actual} > {over.maximum}",
            session_id=session_id,
            dedup_key=key,
            profile=profile_name,
            ingress=ingress,
            message_count=message_count,
            conversation_key=conv_key,
            streamed=streamed,
            ignored_params=ignored_params,
            has_tool_calls=request_has_tool_turns,
        )
        return QueryBlockedContextLimitResponse(
            reason="Conversation exceeds redaction limit",
            limit="redaction_characters",
            maximum=over.maximum,
            actual=over.actual,
        )

    redacted_messages: list[Message] = []
    input_entities: list[str] = []
    # A chain prepares per candidate inside `chain.run` (PRD-022 6.3, D16, T3); the
    # inline path prepares the primary's text now, exactly as step 6 always did.
    # `primary_over` keeps the primary's verdict when the chain skips it for size.
    primary_over: Optional[_OverLimit] = None
    if not chained:
        try:
            prepared = _prepare_input(messages, policy, route)
        except PiiRedactorError as exc:
            _log_redaction_failed(route, relaxed, exc)
            raise
        if isinstance(prepared, _OverLimit):
            return _refuse_redaction_limit(route, relaxed, prepared)
        redacted_messages = list(prepared.messages)
        input_entities = list(prepared.entities)
        relaxed = prepared.relaxed

    # Step 7: upstream. params is forwarded only when set: the existing
    # injected call_openrouter stubs across the suite have signature
    # (messages, model, api_key) and raise TypeError on an unexpected
    # params= keyword (PRD-010 STORY-005 Technical Notes). A tools= keyword is
    # passed under the same rule (PRD-017 STORY-008).
    extra: dict[str, Any] = {}
    if params is not None:
        extra["params"] = params
    if tools is not None:
        extra["tools"] = tools
    # PRD-021 6.3: with a sink, the commit id is made here and `committed` is
    # signalled exactly once -- on the first event of a stream, or on entry for a
    # buffered call. `sink=None`: no id, no phases, no stream. STORY-009 (F7, D17)
    # persists `completion_id` only when `realtime_request`: a buffered row
    # stores NULL even though a sink was told an id.
    completion_id: Optional[str] = None
    if safe is not None:
        safe.phase("waiting")
    # T6: what counts as released. A non-empty text or reasoning passed to the
    # sink is something the reader already holds; only then is a mid-stream
    # fault charged. `received_*` is everything that arrived, forwarded or not.
    released = False
    # PRD-021 F7: a non-empty reasoning text reached the sink (`released` also
    # flips on content, so it cannot say this). Persisted as `reasoning_shown`.
    reasoning_sent = False
    # PRD-021 6.5, D7, D8 (STORY-008): the gate state is per attempt (PRD-022 STORY-014,
    # D9): `stream_attempt` builds the two gates, the received buffers and the
    # divergence flag afresh, so a failed attempt's held text never reaches the next.
    # These three are read by the rows and by step 8: the answering attempt's values.
    gate_result: Optional[GateResult] = None
    reasoning_text: Optional[str] = None
    stream_redaction_divergence = False
    # PRD-025 F5, D9: each reasoning text the answering attempt handed to the sink,
    # in order, kept only to hash it onto the row.
    reasoning_delivered: list[str] = []
    if safe is not None and not streamed_step:
        completion_id = "chatcmpl-harness-rt-" + uuid.uuid4().hex
        safe.committed(completion_id)

    # PRD-022 F8, D10: the attempt number and catalogue id a row written at or after
    # step 7 carries. A single call is attempt 1 on the requested id with no chain
    # columns; a chained request overwrites these from the answering attempt.
    attempt_no = 1
    route_model = model
    fallback_reason: Optional[str] = None
    skipped: Optional[str] = None

    # The step-7 failure row, shared by the single call's `except`, the chain's
    # `on_attempt_failed` and its no-attempt exhaustion row. Named `route` and keyword
    # -only, every argument required, like `_deny` (the rule at its definition): a
    # forgotten attempt, id or skip list is a TypeError, not a NULL that says the
    # call was never made. The live locals (`completion_id`, `reasoning_sent`, ...)
    # are read when it runs, as the inline arm always read them.
    def _log_failed_attempt(
        route: Route,
        *,
        relaxed: bool,
        request_id: str,
        attempt: Optional[int],
        route_model: Optional[str],
        error_message: str,
        skipped_providers: Optional[str],
    ) -> None:
        nonlocal row_written
        log_query(
            **_route_fields(route),
            **semantic.row_fields,
            **_closing_fields(),
            request_id=request_id,
            # PRD-022 F8, D10: a row written at or after step 7 is attempt 1 on the
            # requested catalogue id; the rows before it leave both NULL.
            attempt=attempt,
            route_model=route_model,
            skipped_providers=skipped_providers,
            # PRD-021 F7, D14, D17: what was true at this point of the request.
            streamed_realtime=realtime_request,
            reasoning_shown=reasoning_sent,
            **_reasoning_evidence("".join(reasoning_delivered)),
            stream_redaction_divergence=stream_redaction_divergence,
            completion_id=completion_id if realtime_request else None,
            pii_input_relaxed=relaxed,
            user_id=identity.user_id,
            prompt=prompt,
            device=device,
            model_used=model,
            # No input_tokens/output_tokens: there is no result to read them
            # from, and NULL says no upstream usage was reported (PRD-013 6.2).
            success=False,
            error_message=error_message,
            session_id=session_id,
            dedup_key=key,
            profile=profile_name,
            ingress=ingress,
            message_count=message_count,
            conversation_key=conv_key,
            streamed=streamed,
            ignored_params=ignored_params,
            has_tool_calls=request_has_tool_turns,
        )
        row_written = True

    # PRD-025 D1-D3, F1: the write-ahead row. With the switch on, a real-time
    # request records one `open` row before its first release, and the row every
    # later arm writes closes it by `write_id`. It spans attempts, so it is made
    # here and not in `stream_attempt`. Off, buffered or progress-only:
    # `open_ref` stays None and every row is the one written before PRD-025 (D13).
    write_ahead = settings.AUDIT_STREAM_WRITE_AHEAD and realtime_request
    open_ref: Optional[AuditRef] = None
    released_at: Optional[str] = None

    def _closing_fields() -> dict[str, Any]:
        """What makes a row the close of the `open` one (D2); empty when there is none.

        `released_at` and `stream_owner` are kept as the open row has them when it
        is there, and fill the row when it is not (journaled, or never landed).
        """
        if open_ref is None:
            return {}
        return {
            "write_id": open_ref.write_id,
            "stream_state": "closed",
            "released_at": released_at,
            "stream_owner": storage_counters.instance_id(),
        }

    def _write_ahead(
        route: Route, sent: _Prepared, attempt_number: int, *, reasoning: bool
    ) -> None:
        """Record the `open` row, once per request, before anything is released (D3).

        It returns after a commit or a journal fsync. When neither took the row it
        raises `WriteAheadError`, so the caller releases nothing. `success` stays
        False: an open row is never a prior query (D4).
        """
        nonlocal open_ref, released_at
        if not write_ahead or open_ref is not None:
            return
        released_at = datetime.now(timezone.utc).strftime(_TIMESTAMP_FORMAT)
        try:
            open_ref = log_query(
                **_route_fields(route),
                **semantic.row_fields,
                request_id=request_id,
                attempt=attempt_number,
                route_model=route.model_id if chained else model,
                completion_id=completion_id,
                streamed_realtime=True,
                reasoning_shown=reasoning,
                pii_input_relaxed=sent.relaxed,
                pii_detected_input=bool(sent.entities),
                pii_entities=list(sent.entities),
                user_id=identity.user_id,
                prompt=prompt,
                device=device,
                model_used=model,
                success=False,
                session_id=session_id,
                dedup_key=key,
                profile=profile_name,
                ingress=ingress,
                message_count=message_count,
                conversation_key=conv_key,
                streamed=streamed,
                ignored_params=ignored_params,
                has_tool_calls=request_has_tool_turns,
                stream_state="open",
                released_at=released_at,
                stream_owner=storage_counters.instance_id(),
            )
        except StorageError as exc:
            # The class only: a storage error's text is driver output.
            logger.error(
                "write-ahead row not recorded: user_id=%s completion_id=%s error=%s",
                identity.user_id, completion_id, type(exc).__name__,
            )
            raise WriteAheadError("the write-ahead audit row could not be recorded") from exc

    # PRD-022 6.1, 6.3, 6.9: a chained buffered request walks `chain.run`. The runner
    # skips, redacts per candidate (`prepare`), calls (`attempt`), records health and
    # counts; the pipeline owns the rows. `chain_outcome` stays None on the single call.
    chain_outcome: Optional[chain.ChainOutcome] = None
    primary_route = route
    answer_prepared: Optional[_Prepared] = None
    attempt_route: Route = route
    attempts_failed = 0
    # The attempt number a streamed attempt writes on its own row (equals `chain.run`'s
    # counter; 1 on the single call).
    stream_attempt_no = 0
    # PRD-025 D8, F4: what the last-resort arm reads. `row_written` means *the
    # current attempt has its final row*: each attempt resets it just before its
    # upstream call, and only a returned final-row write sets it, never the open row.
    upstream_called = False
    row_written = False

    # PRD-021 T6 / PRD-020 D8: text already shown to a reader was spent upstream, so
    # the estimate of what THIS attempt received is charged before its failure row.
    # PRD-022 STORY-014: per attempt, so a failed attempt that released nothing never
    # charges and the next one starts from its own buffers.
    def _charge_received(
        charge_route: Route,
        sent_messages: list[Message],
        received_text: list[str],
        received_calls: dict[int, dict[str, Any]],
    ) -> None:
        if admission is None or openrouter_api_key is not None:
            return
        charge(
            identity.user_id,
            admission.day,
            None,
            None,
            estimate_tokens(
                sent_messages,
                (
                    "".join(received_text),
                    tuple(
                        ToolCallSpec(c["id"] or "", c["name"] or "", "".join(c["arguments"]))
                        for _, c in sorted(received_calls.items())
                    ),
                ),
                charge_route.provider.estimate_chars_per_token,
                tools=tools.tools if tools is not None else None,
            ),
        )

    # PRD-022 6.6, D9, STORY-014: one streamed attempt. All per-attempt state is made
    # here; only the commit id, `released` and `reasoning_sent` span attempts. The
    # window closes where `released` flips -- on a non-empty content or reasoning
    # delta passed to the sink (never on receipt, never on a held gate) -- and
    # `chain.run` reads it live. Tool calls are held to the end of the stream (D6)
    # and released by step 7c after the chain has returned, so they cannot close it.
    def stream_attempt(
        candidate_route: Route, sent: _Prepared, timeout: Optional[float]
    ) -> OpenRouterResult:
        nonlocal released, reasoning_sent, completion_id, gate_result, reasoning_text
        nonlocal stream_redaction_divergence, answer_prepared, attempt_route, stream_attempt_no
        nonlocal upstream_called, row_written
        assert safe is not None and visibility is not None
        stream_attempt_no += 1
        answer_prepared = sent
        attempt_route = candidate_route
        # Fresh state (AC4): a failed attempt's divergence flag or text never reaches
        # the next attempt's row or answer.
        gate_result = None
        reasoning_text = None
        stream_redaction_divergence = False
        reasoning_delivered.clear()  # PRD-025 F5: the releasing attempt's only
        received_text: list[str] = []
        received_calls: dict[int, dict[str, Any]] = {}
        events: list[UpstreamEvent] = []
        raw_reasoning: list[str] = []  # reasoning granted but not realtime: redacted whole
        # The gates exist only for a streamed realtime request. The content gate runs
        # when the master switch is on and the policy redacts output (`code` may not:
        # raw forward, no final pass, step 8 as today). `_redact` is called through a
        # lambda so the spy on this module's binding sees the gate's final pass as it
        # sees step 8's.
        content_gate: Optional[OutputGate] = None
        reasoning_gate: Optional[OutputGate] = None
        if visibility.realtime:
            if gate_applies(policy, settings.PII_REDACTION_ENABLED):
                content_gate = OutputGate(
                    policy,
                    settings.STREAM_HOLDBACK_MAX_CHARACTERS,
                    final_redact=lambda text, pol: _redact(text, pol),
                )
            if visibility.reasoning:
                reasoning_gate = OutputGate(
                    reasoning_policy(policy),
                    settings.STREAM_HOLDBACK_MAX_CHARACTERS,
                    final_redact=redact_reasoning,
                )
        stream_request = UpstreamRequest(
            list(sent.messages), candidate_route.upstream_model, params, tools, candidate_route.model
        )
        tool_kinds = {n: m.kind for n, m in action_config.get_policy().tools.items()}
        phase_now: Optional[str] = "waiting"
        if stream_attempt_no > 1:
            # A fallback restarts the wait; repeating `waiting` is allowed (6.6).
            safe.phase("waiting")
        kw = dict(extra)
        # Passed only when set: stubs of (messages, model, api_key) keep working.
        if timeout is not None:
            kw["timeout"] = timeout
        # D15: on a chain the caller's key reaches only the primary; the single call
        # passes it as it always did.
        call_key = (
            (openrouter_api_key if candidate_route is primary_route else None)
            if chained
            else openrouter_api_key
        )
        try:
            upstream_called, row_written = True, False  # PRD-025 D8
            upstream_events = stream_upstream(
                list(sent.messages),
                model=candidate_route.model_id if chained else model,
                api_key=call_key,
                **kw,
            )
            # PRD-025 D3: closed here and not by the garbage collector, so a
            # refused write-ahead (or any fault in the loop) ends the upstream
            # call before the error leaves.
            try:
                for event in upstream_events:
                    if completion_id is None:
                        completion_id = "chatcmpl-harness-rt-" + uuid.uuid4().hex
                        safe.committed(completion_id)
                        if realtime_request:
                            # PRD-021 D15: user, model and id; never content or reasoning.
                            logger.info(
                                "realtime stream committed: user_id=%s model=%s completion_id=%s",
                                identity.user_id, model, completion_id,
                            )
                    events.append(event)
                    moved = phase_of(event, phase_now, tool_kinds)  # type: ignore[arg-type]
                    if moved is not None:
                        phase_now = moved[0]
                        safe.phase(moved[0], moved[1])
                    # Empty text never reaches the sink (STORY-001: collect needs the
                    # event, a reader does not). Tool-call fragments are held, never
                    # forwarded (D6, T1): a ToolCallDelta is read here only to count it.
                    if isinstance(event, TextDelta) and event.text != "":
                        received_text.append(event.text)
                        if visibility.realtime:
                            # `released` flips on what the gate lets out, not on
                            # receipt (T6): a gate holding everything has shown nothing.
                            out = content_gate.feed(event.text) if content_gate else event.text
                            if out:
                                _write_ahead(
                                    candidate_route, sent, stream_attempt_no, reasoning=False
                                )
                                safe.content(out)
                                released = True
                    elif isinstance(event, ReasoningDelta) and event.text != "":
                        received_text.append(event.text)
                        if visibility.reasoning and visibility.realtime:
                            assert reasoning_gate is not None
                            out = reasoning_gate.feed(event.text)
                            if out:
                                _write_ahead(
                                    candidate_route, sent, stream_attempt_no, reasoning=True
                                )
                                safe.reasoning(out)
                                reasoning_delivered.append(out)
                                released = True
                                reasoning_sent = True
                        elif visibility.reasoning:
                            raw_reasoning.append(event.text)
                    elif isinstance(event, ToolCallDelta):
                        held = received_calls.setdefault(
                            event.index, {"id": None, "name": None, "arguments": []}
                        )
                        held["id"] = held["id"] or event.id
                        held["name"] = held["name"] or event.name
                        held["arguments"].append(event.arguments)
            finally:
                _close_stream(upstream_events)
            # End of stream (PRD-021 6.5): the held tails leave last, reasoning
            # first, then content, so the content remainder is the last content
            # delta. A fault here is a fault after a release like any other.
            if reasoning_gate is not None:
                reasoning_done = reasoning_gate.finish()
                if reasoning_done.remainder:
                    _write_ahead(candidate_route, sent, stream_attempt_no, reasoning=True)
                    safe.reasoning(reasoning_done.remainder)
                    reasoning_delivered.append(reasoning_done.remainder)
                    released = True
                    reasoning_sent = True
                if reasoning_done.diverged:
                    logger.warning(
                        "stream redaction diverged (reasoning): user_id=%s completion_id=%s",
                        identity.user_id, completion_id,
                    )
            if content_gate is not None:
                gate_result = content_gate.finish()
                if gate_result.remainder:
                    _write_ahead(candidate_route, sent, stream_attempt_no, reasoning=False)
                    safe.content(gate_result.remainder)
                    released = True
                if gate_result.diverged:
                    stream_redaction_divergence = True
                    logger.warning(
                        "stream redaction diverged: user_id=%s completion_id=%s",
                        identity.user_id, completion_id,
                    )
            if raw_reasoning:
                # D8: collected and returned whole, redacted, never persisted.
                reasoning_text = redact_reasoning("".join(raw_reasoning), policy).text
            # D4: a realtime stream is billed like a whole answer, so a missing
            # usage chunk is estimated whatever the provider's mode; progress-only
            # keeps today's rule (nothing was released, nothing is charged).
            # model_used stays the requested id, as call_upstream makes it (PRD-020 D13).
            # PRD-022 STORY-008 6.5: `collect` carries no dropped params; the same
            # rule `complete()` applies, asked of the route (D4: one rule, two callers).
            return dataclasses.replace(
                collect(
                    events,
                    provider=candidate_route.provider,
                    request=stream_request,
                    usage_missing="estimate" if visibility.realtime else None,
                ),
                # D17: on a chain the response carries the answering id, as the buffered
                # attempt's `call_openrouter(model=candidate)` result does; rows keep `model`.
                model_used=candidate_route.model_id if chained else model,
                dropped_params=dropped_params_for(candidate_route, stream_request),
            )
        except (OpenRouterError, PiiRedactorError) as exc:
            # A gate failure (PiiRedactorError from feed/finish) is the same fault as
            # a dropped stream: the same T6 charge (what THIS attempt received, only
            # when something was released), before the row. Nothing released: nothing
            # charged. One row per attempt (D10): an `UpstreamError` is written by the
            # chain's `on_attempt_failed`; a gate failure never reaches it, so a
            # chained attempt writes its own row here, and the single call's `except`
            # below writes it unchained.
            if released:
                _charge_received(candidate_route, list(sent.messages), received_text, received_calls)
            if chained and isinstance(exc, PiiRedactorError):
                _log_failed_attempt(
                    candidate_route,
                    relaxed=candidate_route.relaxes_input(),
                    request_id=request_id,
                    attempt=stream_attempt_no,
                    route_model=candidate_route.model_id,
                    error_message=str(exc),
                    skipped_providers=None,
                )
            raise
        except BaseException:
            # PRD-025 D8: an unexpected fault spent the same tokens, so what was
            # released is charged here too. The row is the last-resort arm's.
            if released:
                try:
                    _charge_received(
                        candidate_route, list(sent.messages), received_text, received_calls
                    )
                except Exception as fault:
                    logger.error(
                        "charge of a released stream failed: user_id=%s error=%s",
                        identity.user_id, type(fault).__name__,
                    )
            raise

    # PRD-025 D8, F4, H3: whatever else leaves after an upstream call began still
    # writes the current attempt's failure row. It closes the `open` row through
    # `_log_failed_attempt`, so it adds no `log_query` site.
    def _last_resort(exc: BaseException) -> None:
        if not upstream_called or row_written:
            return
        # A refused record (WriteAheadError, a full journal, the ActionAuditError it
        # causes): nothing took the row and nothing was released, so no retry.
        if isinstance(exc, AuditUnavailableError) or isinstance(
            exc.__cause__, AuditUnavailableError
        ):
            return
        try:
            _log_failed_attempt(
                attempt_route,
                relaxed=answer_prepared.relaxed if answer_prepared is not None else relaxed,
                request_id=request_id,
                attempt=attempts_failed + 1 if chained else 1,
                route_model=attempt_route.model_id if chained else model,
                error_message=f"{_LAST_RESORT_ERROR}: {type(exc).__name__}",
                skipped_providers=skipped,
            )
        except Exception as fault:
            # Class names only, and the original exception is what leaves.
            logger.error(
                "last-resort audit row failed: user_id=%s request_id=%s error=%s",
                identity.user_id, request_id, type(fault).__name__,
            )

    _LAST_RESORT.set(_last_resort)

    if chained:

        def prepare(candidate_route: Route) -> Any:
            nonlocal primary_over
            try:
                prepared_for = _prepare_input(messages, policy, candidate_route)
            except PiiRedactorError as exc:
                # Fail closed on any candidate: today's arm, then the error leaves.
                _log_redaction_failed(candidate_route, candidate_route.relaxes_input(), exc)
                raise
            if isinstance(prepared_for, _OverLimit):
                if candidate_route is primary_route:
                    primary_over = prepared_for
                return chain.REDACTION_LIMIT  # a skip, no row (6.3)
            return prepared_for

        def attempt(
            candidate_route: Route, sent: _Prepared, timeout: Optional[float]
        ) -> OpenRouterResult:
            nonlocal answer_prepared, attempt_route, upstream_called, row_written
            answer_prepared = sent
            attempt_route = candidate_route
            kw = dict(extra)
            # Passed only when set: stubs of (messages, model, api_key) keep working.
            if timeout is not None:
                kw["timeout"] = timeout
            upstream_called, row_written = True, False  # PRD-025 D8
            return call_openrouter(
                list(sent.messages),
                model=candidate_route.model_id,
                # D15: the caller's key reaches only the primary; the runner skips
                # every other candidate as `byok` when a key was passed.
                api_key=openrouter_api_key if candidate_route is primary_route else None,
                **kw,
            )

        def on_attempt_failed(candidate: Any, error: OpenRouterError, *, attempt: int) -> None:
            nonlocal attempts_failed
            # One row per failed attempt, written before the next candidate starts (F8).
            _log_failed_attempt(
                attempt_route,
                relaxed=attempt_route.relaxes_input(),
                request_id=request_id,
                attempt=attempt,
                route_model=attempt_route.model_id,
                error_message=str(error),
                skipped_providers=None,
            )
            attempts_failed += 1

        def permitted(candidate_model: str) -> bool:
            # D7: RBAC per fallback candidate, through this module's binding.
            try:
                authorize_route(identity, candidate_model)
            except PermissionDenied:
                return False
            return True

        health.sync({p.name for p in provider_registry.current().providers})
        try:
            chain_outcome = chain.run(
                req_chain,
                primary=route,
                limits=chain_config.current_limits(),
                needs=chain.RequestNeeds(
                    tools=tools is not None,
                    forced_tool_choice=_forces_tool(tools),
                    streaming=streamed_step,  # STORY-014: a non-streaming candidate is skipped `capability`
                    estimate=lambda r: estimate_tokens(
                        messages,
                        ("", ()),
                        r.provider.estimate_chars_per_token,
                        tools=tools.tools if tools is not None else None,
                    ),
                ),
                byok=openrouter_api_key is not None,
                policy=policy,
                resolve=provider_registry.resolve,
                permitted=permitted,
                prepare=prepare,
                attempt=stream_attempt if streamed_step else attempt,
                on_attempt_failed=on_attempt_failed,
                # Buffered: nothing is released before the answer. Streamed: read live.
                released=(lambda: released) if streamed_step else (lambda: False),
            )
        except ChainExhausted as exc:
            if attempts_failed == 0:
                if primary_over is not None:
                    # A size limit is deterministic: "all providers unavailable, retry"
                    # would mislead. No attempt ran and the primary was over the
                    # redaction limit, so today's verdict and row stand (orchestrator
                    # note, 3.2).
                    return _refuse_redaction_limit(route, False, primary_over)
                # No call was made: one row on the primary's PRD-020 columns, with
                # the skips (F7, F8). Skips after a last attempt reach the counters
                # only, a known limitation: that attempt's row was already written.
                _log_failed_attempt(
                    route,
                    relaxed=route.relaxes_input(),
                    request_id=request_id,
                    attempt=None,
                    route_model=model,
                    error_message=str(exc),
                    skipped_providers=",".join(f"{p}:{r}" for p, r in exc.skipped) or None,
                )
            raise
        # Any other OpenRouterError from `run` already has its row (`on_attempt_failed`).
        # The answering attempt now speaks for the request: step 8's error row, the
        # success row and `_merge_ignored_params` read `route`, and `answer_prepared`
        # is what that attempt was sent (T3), never the primary's text.
        route = chain_outcome.route
        assert answer_prepared is not None
        relaxed = answer_prepared.relaxed
        input_entities = list(answer_prepared.entities)
        redacted_messages = list(answer_prepared.messages)
        attempt_no = chain_outcome.attempt
        route_model = chain_outcome.route.model_id
        fallback_reason = chain_outcome.fallback_reason
        skipped = chain_outcome.skipped

    try:
        if chain_outcome is not None:
            # Already answered by the chain; the `except` below is for the single call.
            openrouter_result = chain_outcome.result
        elif streamed_step:
            # Unchained: the same closure, once, with today's arguments (no timeout).
            openrouter_result = stream_attempt(route, prepared, None)
        else:
            upstream_called, row_written = True, False  # PRD-025 D8
            openrouter_result = call_openrouter(
                redacted_messages, model=model, api_key=openrouter_api_key, **extra
            )
    except (OpenRouterError, PiiRedactorError) as exc:
        # A gate failure (PiiRedactorError from feed/finish) is the same fault as
        # a dropped stream: the same T6 charge, the same failure row (STORY-008).
        # The T6 charge for a released stream already ran inside `stream_attempt`
        # (PRD-022 STORY-014); the buffered call releases nothing, so nothing is charged.
        _log_failed_attempt(
            route,
            relaxed=relaxed,
            request_id=request_id,
            attempt=1,
            route_model=model,
            error_message=str(exc),
            skipped_providers=None,
        )
        raise

    # PRD-022 D17: a chained request's rows say what was asked (`model_used` the
    # requested id; `route_model` the answering one); the response carries the
    # answering id. A single call keeps the result's own value, as before.
    row_model_used = model if chained else openrouter_result.model_used

    # Step 7b: charge (PRD-013 Sections 6.1, 6.5; D8; F11; T3, T8).
    #
    # Here, as soon as the provider has reported usage and before step 8, so
    # the output-redaction error arm below cannot skip it: tokens spent on a
    # response the user never receives are still spent (PRD-009 Risk 4, T3).
    # The upstream-error arm above re-raises before reaching this line, so a
    # call that reported nothing charges nothing.
    #
    # `admission` is None exactly when the switch was off at step 2c; reading
    # it rather than the setting means a request is charged by the rule it was
    # admitted under, and always has a row to charge. BYOK spends the caller's
    # own key, so it is rate-limited at 2c but charges nothing here (D8, T14);
    # its audit row still records the tokens.
    #
    # The admitted `day`, not today: a request straddling midnight is charged
    # to the day it was admitted. charge() fails open (T8) -- a storage error
    # is logged at ERROR with the user, day and counts and the caller still
    # gets the answer; the audit row's token columns are the record.
    if admission is not None and openrouter_api_key is None:
        charge(
            identity.user_id,
            admission.day,
            openrouter_result.input_tokens,
            openrouter_result.output_tokens,
            openrouter_result.tokens_used,
        )

    # Step 7c: actions (PRD-017 Section 6.1; F6; D1, D2, D9; T1).
    #
    # After 7b, so the tokens are charged whatever the decision (PRD-013 T3).
    # Before step 8, which needs the final content: the policy classifies the
    # arguments as the model wrote them (PRD-016 6.1), and the notes it yields
    # are joined after redaction below. It runs only when the upstream returned
    # calls, which D18 limits to a request that sent `tools=`; `/query`, the chat
    # UI and a `/v1` request without tools never enter it.
    #
    # `ToolCallSpec` -> `ToolCall` is field for field (F6): the arguments string
    # is the same object, never parsed here. evaluate_all() never raises for
    # model input (PRD-016 F7); apply_decisions()' ValueError is a programming
    # error and propagates, so no call is ever released undecided (T1).
    outcome: Optional[tool_release.ToolOutcome] = None
    if openrouter_result.tool_calls:
        if safe is not None:
            safe.stage("evaluating_actions")
        calls = tuple(
            action_adapters.ToolCall(c.id, c.name, c.arguments)
            for c in openrouter_result.tool_calls
        )
        # PRD-023 D15, F9: with MCP on and `MCP_V1_ALIAS_PREFIXES` set, a raw
        # alias name is decided under the MCP mapping. Config only: no database
        # read, and with MCP off `mcp_config` is not consulted at all (D20). The
        # buffered and the PRD-021 real-time paths both decide here.
        aliases = _alias_input(identity)
        if aliases is None:
            decisions = action_policy.evaluate_all(calls, identity)
        else:
            decisions = action_policy.evaluate_all(calls, identity, aliases=aliases)
        outcome = tool_release.ToolOutcome(
            release=tool_release.apply_decisions(openrouter_result.tool_calls, decisions),
            decisions=decisions,
        )
    # PRD-017 D19: the request half, or the upstream response carried calls
    # (counted before release, so an all-denied response is still a tool turn).
    has_tool_calls = request_has_tool_turns or bool(openrouter_result.tool_calls)

    # Step 8: redact the response only when the policy's output switch is on,
    # then audit and return. `chat` always redacts it. `code` does not by
    # default (PRD-012 D1): the reader of a coding agent's output is the file
    # system, and a placeholder in a response becomes a placeholder in a file.
    # Its row then has pii_detected_output=0 because the output was **not
    # analyzed**, not because it was clean; the row's `profile` column says
    # which it was (PRD-012 D9). Only the upstream's content is redacted, never a
    # call's arguments (PRD-017 Section 6.5, D13); the denial notes are joined
    # after it, so they are never masked (Section 6.6).
    if gate_result is not None:
        # PRD-021 6.5: the gate's single whole-reply pass *is* step 8's redaction;
        # it is authoritative for the response, the bubble and the entities, and
        # runs once (nothing is masked now, so no `masking_output` stage).
        redacted_response, output_entities = gate_result.final_text, gate_result.final_entities
    elif policy.output:
        if safe is not None and settings.PII_REDACTION_ENABLED:
            safe.stage("masking_output")
        try:
            redacted_response, output_entities = _redact(openrouter_result.response, policy)
        except PiiRedactorError as exc:
            log_query(
                **_route_fields(route),
                **semantic.row_fields,
                **_closing_fields(),
                request_id=request_id,
                # PRD-022 F8, D10: the answering attempt (1 on the requested id for a
                # single call); the rows before step 7 leave these NULL.
                attempt=attempt_no,
                route_model=route_model,
                fallback_reason=fallback_reason,
                skipped_providers=skipped,
                # PRD-021 F7, D14, D17: what was true at this point of the request.
                streamed_realtime=realtime_request,
                reasoning_shown=reasoning_sent,
                # PRD-025 F5: a buffered response is never returned on this arm, so
                # its collected reasoning was not delivered.
                **_reasoning_evidence("".join(reasoning_delivered)),
                stream_redaction_divergence=stream_redaction_divergence,
                completion_id=completion_id if realtime_request else None,
                pii_input_relaxed=relaxed,
                user_id=identity.user_id,
                prompt=prompt,
                device=device,
                response=openrouter_result.response,
                model_used=row_model_used,
                tokens_used=openrouter_result.tokens_used,
                input_tokens=openrouter_result.input_tokens,
                output_tokens=openrouter_result.output_tokens,
                usage_estimated=openrouter_result.usage_estimated,
                success=False,
                error_message=str(exc),
                pii_detected_input=bool(input_entities),
                pii_entities=input_entities,
                session_id=session_id,
                dedup_key=key,
                profile=profile_name,
                ingress=ingress,
                message_count=message_count,
                conversation_key=conv_key,
                streamed=streamed,
                ignored_params=ignored_params,
                has_tool_calls=has_tool_calls,
            )
            # Nothing is released on this arm, and record() is a step 8 call
            # against the success row only (PRD-017 F7): no decision rows here.
            row_written = True  # PRD-025 D8
            raise
    else:
        redacted_response = openrouter_result.response
        output_entities = []

    # The `outcome is None` branch is `/query`'s path, byte for byte.
    content = (
        redacted_response
        if outcome is None
        else tool_release.content_with_notes(redacted_response, outcome.release.notes)
    )

    masked_entities = sorted(set(input_entities) | set(output_entities))

    # PRD-018 D13, F7: `log_query` returns an AuditRef. When the row could only
    # be journaled it carries `audit_id=None`, and (on a response with
    # decisions) the decisions ride in the same journal entry through
    # `journal_decisions`, so the release below follows a commit or an fsync.
    try:
        audit_ref = log_query(
            **_route_fields(route),
            **semantic.row_fields,
            **_closing_fields(),
            request_id=request_id,
            # PRD-022 F8, D10: the answering attempt (1 on the requested id for a
            # single call); the rows before step 7 leave these NULL.
            attempt=attempt_no,
            route_model=route_model,
            fallback_reason=fallback_reason,
            skipped_providers=skipped,
            # PRD-022 D10: counts only; NULL when the provider reports none;
            # the failure rows leave them NULL.
            cache_read_tokens=openrouter_result.cache_read_tokens,
            cache_write_tokens=openrouter_result.cache_write_tokens,
            # PRD-021 F7, D14, D17: what was true at this point of the request.
            streamed_realtime=realtime_request,
            reasoning_shown=reasoning_sent or bool(reasoning_text),
            # PRD-025 F5, D9: what the response returns, else what the sink received.
            **_reasoning_evidence(
                reasoning_text if reasoning_text is not None else "".join(reasoning_delivered)
            ),
            stream_redaction_divergence=stream_redaction_divergence,
            completion_id=completion_id if realtime_request else None,
            pii_input_relaxed=relaxed,
            user_id=identity.user_id,
            prompt=prompt,
            device=device,
            response=openrouter_result.response,
            model_used=row_model_used,
            tokens_used=openrouter_result.tokens_used,
            input_tokens=openrouter_result.input_tokens,
            output_tokens=openrouter_result.output_tokens,
            usage_estimated=openrouter_result.usage_estimated,
            # PRD-017 D19: the request carried tool turns, or the response carried
            # calls (before release). The row's `response` stays what the upstream
            # said; the decisions live in `action_decisions` (STORY-010 DD-2).
            has_tool_calls=has_tool_calls,
            success=True,
            pii_detected_input=bool(input_entities),
            pii_detected_output=bool(output_entities),
            pii_entities=masked_entities,
            session_id=session_id,
            dedup_key=key,
            profile=profile_name,
            ingress=ingress,
            message_count=message_count,
            conversation_key=conv_key,
            streamed=streamed,
            # PRD-022 STORY-008 6.5: params the adapter dropped, `name@provider`, after the edge's.
            ignored_params=_merge_ignored_params(
                ignored_params, getattr(openrouter_result, "dropped_params", ()), route
            ),
            journal_decisions=(
                None
                if outcome is None
                else functools.partial(
                    action_audit.decision_rows,
                    outcome.decisions,
                    identity,
                    session_id=session_id,
                )
            ),
        )
        row_written = True  # PRD-025 D8: later exits keep this row and add none
    except AuditUnavailableError as exc:
        if outcome is None:
            raise  # /query 503, /v1 503 storage_unavailable (6.7)
        # R2: a response with decisions whose row can be neither committed nor
        # journaled is PRD-017's 500 internal_error. No row exists, so no mark.
        logger.error(
            "action audit failed: user_id=%s audit_id=%s", identity.user_id, None
        )
        raise ActionAuditError(
            "Action audit failed: decisions could not be recorded"
        ) from exc

    # The decision audit (PRD-017 F7, D8; T5): after the row, whose id it needs
    # (PRD-016 6.1). Fail closed: no release without the decision rows. Only the
    # user and `audit_id` are logged, never the arguments or the driver's text.
    #
    # PRD-018 D13 (R3): a journaled row (`audit_id is None`) already carries its
    # decisions in its own entry, so `record` is not called for it. Otherwise the
    # journal is "recorded" for the decisions too: `record` journals them alone
    # on a StorageUnavailableError, and an AuditUnavailableError from a failed
    # append is a StorageError, so it takes this arm unchanged.
    if outcome is not None and audit_ref.audit_id is not None:
        audit_id = audit_ref.audit_id
        try:
            action_audit.record(
                outcome.decisions, identity, audit_ref=audit_ref, session_id=session_id
            )
        except StorageError as exc:
            logger.error(
                "action audit failed: user_id=%s audit_id=%s", identity.user_id, audit_id
            )
            # D8 (orchestrator decision): the success row exists, and a success
            # row is a prior query, so an honest retry would be held as a
            # duplicate. Mark it failed, best effort: if this fails too the
            # duplicate window holds the retry, and we still fail closed.
            try:
                mark_audit_log_failed(audit_id, _ACTION_AUDIT_FAILED)
            except Exception:
                logger.error(
                    "action audit failure not marked: user_id=%s audit_id=%s",
                    identity.user_id,
                    audit_id,
                )
            raise ActionAuditError(
                "Action audit failed: decisions could not be recorded"
            ) from exc

    # PRD-024 F5: the success row's anchor is stored after the action audit, so a
    # row marked failed above (or never committed) stores nothing.
    _store_embedding(identity.user_id, audit_ref, semantic)

    success = QuerySuccessResponse(
        response=content,
        audit_id=audit_ref.audit_id,
        audit_ref=audit_ref.write_id,
        model_used=openrouter_result.model_used,
        tokens_used=openrouter_result.tokens_used,
        pii_redacted=bool(masked_entities),
        pii_entities_masked=masked_entities,
    )
    if route is not None:
        # PRD-022 D17 / F10: who answered (private, never serialized). `route` is
        # the answering candidate's on a chained request; the single call made one
        # upstream call with the requested model. This is the only
        # `QuerySuccessResponse(` in the pipeline, so every real success carries it.
        success._answered_by = AnsweredBy(
            route.provider.name,
            chain_outcome.route.model_id if chain_outcome is not None else model,
            chain_outcome.attempt if chain_outcome is not None else 1,
        )
    if outcome is not None:
        # Private, never serialized (STORY-010 DD-1): the router's only source of
        # released calls (T1).
        success._tool_outcome = outcome
    if reasoning_text is not None:
        # PRD-021 D8: private and never passed to log_query or chat_messages.
        success._reasoning = reasoning_text
    if streamed_step:
        # PRD-021 STORY-010: the streamed step never goes through the router's
        # `_Upstream` wrapper, so its finish reason and token split travel here.
        # Private, never serialized.
        success._upstream_result = openrouter_result
    return success


def run_query(
    identity: Identity,
    prompt: str,
    device: Optional[str],
    model: str,
    openrouter_api_key: Optional[str],
    call_openrouter: Callable[..., OpenRouterResult] = call_openrouter,
    session_id: Optional[str] = None,
    *,
    # PRD-013 Section 6.9: `/query` is this adapter's caller, so the default
    # names it. ChatState's history-off branch passes "chat".
    ingress: Optional[Ingress] = "query",
    # PRD-021 D18/D20: the chat UI's history-off branch passes its sink here so
    # both branches report progress alike; `/query` passes nothing (None), so
    # its behavior is unchanged.
    sink: Optional[DeliverySink] = None,
) -> QueryPipelineResult:
    return run_conversation(
        identity,
        [Message("user", prompt)],
        device,
        model,
        openrouter_api_key,
        call_openrouter=call_openrouter,
        session_id=session_id,
        ingress=ingress,
        sink=sink,
    )
