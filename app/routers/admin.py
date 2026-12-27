import dataclasses
import json
from datetime import datetime, timezone
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query

from app.db.database import (
    count_action_decisions,
    count_audit_logs,
    list_action_decisions,
    list_audit_logs,
    list_mcp_discovery,
    storage_status,
    summary_snapshot,
)
from app.config import settings
from app.db.models import ActionDecisionRow, McpOutcome
from app.middleware.auth import require_identity, require_permission
from app.models.schemas import (
    ActionClassificationEntry,
    ActionDecisionEntry,
    ActionsResponse,
    AuditQueryEntry,
    AuditResponse,
    DiscoveryEntry,
    DiscoveryResponse,
    ProvidersStatusResponse,
    SkillEntry,
    SkillsResponse,
    StatsResponse,
    StorageStatusResponse,
)
from app.services.authz import (
    PERMISSION_AUDIT_READ_ALL,
    PERMISSION_AUDIT_READ_OWN,
    PERMISSION_STATS_READ,
    PermissionDenied,
    authorize,
)
from app.services.identity import Identity
from app.services import authz, mcp_config, provider_registry
from app.services.upstream import health

router = APIRouter()

# PRD-025 F8: `?stream_state=`, the three states a row can be in (NULL rows have
# none); tests/test_audit_visibility.py pins that any other value is 422.
StreamStateFilter = Literal["open", "closed", "incomplete"]


@router.get("/audit", response_model=AuditResponse)
def get_audit(
    identity: Identity = Depends(require_identity),
    # PRD-021 F7: exact match on the request's completion id. Applied after the
    # scoping (AND), so under `audit:read:own` another user's id reads as an
    # empty list, not a 403. An empty string is a 422, not "no filter".
    completion_id: Optional[str] = Query(None, min_length=1, max_length=128),
    # PRD-022 F8 / D10: the same filter on the request id; one request's rows
    # (every attempt) share it. Exact match, ANDed with the scoping.
    request_id: Optional[str] = Query(None, min_length=1, max_length=128),
    # PRD-025 F8: exact match on the row's stream state, ANDed with the rest.
    stream_state: Optional[StreamStateFilter] = Query(None),
) -> AuditResponse:
    try:
        authorize(identity, PERMISSION_AUDIT_READ_ALL)
        scope_user_id = None
    except PermissionDenied:
        try:
            authorize(identity, PERMISSION_AUDIT_READ_OWN)
        except PermissionDenied as exc:
            raise HTTPException(
                status_code=403, detail=f"Permission denied: {exc.permission}"
            ) from exc
        scope_user_id = identity.user_id

    total = count_audit_logs(
        user_id=scope_user_id,
        completion_id=completion_id,
        request_id=request_id,
        stream_state=stream_state,
    )
    queries = [
        AuditQueryEntry(
            audit_id=log.id,
            user_id=log.user_id,
            role=log.role,
            denied_permission=log.denied_permission,
            # A verbatim passthrough (PRD-008 STORY-011). `list_audit_logs`
            # builds its rows through `_row_to_audit_log`, which has mapped
            # this column since STORY-008 -- the value was already in hand
            # here and merely went unprojected.
            session_id=log.session_id,
            timestamp=log.timestamp,
            model=log.model_used,
            prompt_hash=log.prompt_hash,
            was_duplicate_blocked=log.was_duplicate_blocked,
            suspicious_pattern_detected=log.suspicious_pattern is not None,
            # Verbatim passthrough (PRD-011 D6). `suspicious_pattern_detected`
            # is deliberately not narrowed to blocks; `pattern_action` says
            # which it was, NULL on rows written before PRD-011.
            pattern_role=log.pattern_role,
            pattern_action=log.pattern_action,
            # Verbatim passthrough (PRD-012 D9); NULL on pre-PRD-012 rows.
            profile=log.profile,
            # Verbatim passthrough (PRD-013 6.10). `_row_to_audit_log` has
            # mapped all eight since STORY-002: NULL for the six nullable ones
            # on pre-PRD-013 rows, and the two flags as bools. `dedup_key`
            # stays unprojected (PRD-009 D5).
            ingress=log.ingress,
            message_count=log.message_count,
            input_tokens=log.input_tokens,
            output_tokens=log.output_tokens,
            streamed=log.streamed,
            has_tool_calls=log.has_tool_calls,
            conversation_key=log.conversation_key,
            limit_exceeded=log.limit_exceeded,
            # Verbatim passthrough (PRD-015 Section 10); NULL off `/v1`.
            ignored_params=log.ignored_params,
            # Verbatim passthrough (PRD-020 D13); NULL/False before PRD-020.
            provider=log.provider,
            upstream_model=log.upstream_model,
            provider_trust=log.provider_trust,
            pii_input_relaxed=log.pii_input_relaxed,
            usage_estimated=log.usage_estimated,
            # Verbatim passthrough (PRD-021 F7, D14); False/None before PRD-021.
            streamed_realtime=log.streamed_realtime,
            reasoning_shown=log.reasoning_shown,
            stream_redaction_divergence=log.stream_redaction_divergence,
            completion_id=log.completion_id,
            request_id=log.request_id,
            attempt=log.attempt,
            route_model=log.route_model,
            fallback_reason=log.fallback_reason,
            skipped_providers=log.skipped_providers,
            cache_read_tokens=log.cache_read_tokens,
            cache_write_tokens=log.cache_write_tokens,
            # Verbatim passthrough (PRD-025 F8); NULL before PRD-025 and with
            # the switches off (OD6).
            stream_state=log.stream_state,
            released_at=log.released_at,
            reasoning_hash=log.reasoning_hash,
            reasoning_chars=log.reasoning_chars,
            # PRD-025 F8: passed only to `audit:read:all`; not passing it is
            # what removes the key from the entry.
            **({"stream_owner": log.stream_owner} if scope_user_id is None else {}),
            device=log.device,
            pii_detected_input=log.pii_detected_input,
            pii_detected_output=log.pii_detected_output,
            pii_entities=log.pii_entities.split(",") if log.pii_entities else [],
        )
        for log in list_audit_logs(
            limit=100,
            user_id=scope_user_id,
            completion_id=completion_id,
            request_id=request_id,
            stream_state=stream_state,
        )
    ]
    return AuditResponse(total=total, queries=queries)


# PRD-016 Section 10: `?limit=` 1-500, default 100. 100 is `list_audit_logs`'
# and `list_action_decisions`' default.
ACTIONS_LIMIT_DEFAULT = 100
ACTIONS_LIMIT_MAX = 500

# PRD-016 Section 10: `?decision=allow|flag|deny`. This restates
# `ACTION_DECISION_VALUES` (app/db/models.py) because a `Literal` cannot be
# built from a runtime tuple; tests/test_admin_actions.py pins the two equal.
# FastAPI rejects any other value with 422 before the handler runs.
ActionDecisionFilter = Literal["allow", "flag", "deny"]

# PRD-023 D21: `?surface=v1|mcp`. Restated like `ActionDecisionFilter` (no
# surface vocabulary constant exists); tests/test_admin_mcp.py pins it.
ActionSurfaceFilter = Literal["v1", "mcp"]

# PRD-025 F8: `?method=`, the two methods that are recorded (app/routers/mcp.py);
# tests/test_admin_discovery.py pins them.
DiscoveryMethodFilter = Literal["tools/list", "prompts/get"]

# PRD-017 Section 10: `?audit_id=` lists one request's decisions. `ge=1` as
# `limit`'s: an `audit_logs.id` is an AUTOINCREMENT id, so FastAPI rejects a
# non-integer, zero or negative value with 422 before the handler runs.


@router.get("/audit/actions", response_model=ActionsResponse)
def get_audit_actions(
    identity: Identity = Depends(require_identity),
    limit: int = Query(ACTIONS_LIMIT_DEFAULT, ge=1, le=ACTIONS_LIMIT_MAX),
    decision: Optional[ActionDecisionFilter] = Query(None),
    audit_id: Optional[int] = Query(None, ge=1),
    surface: Optional[ActionSurfaceFilter] = Query(None),
    server: Optional[str] = Query(None, min_length=1, max_length=64),
    outcome: Optional[McpOutcome] = Query(None),
    linked: Optional[bool] = Query(None),
) -> ActionsResponse:
    """The most recent action decisions, newest first (PRD-016 F11, 9.1).

    Scoped exactly as `GET /audit`: `audit:read:all` reads every user's rows,
    `audit:read:own` only the caller's, and neither is a 403 naming
    `audit:read:own`. The scoping is a row filter only, with no per-role
    masking, as on `GET /audit`. `?audit_id=` and `?decision=` filter after the
    scoping and combine with it (AND), so under `audit:read:own` another user's
    request reads as empty, not as a 403 (PRD-017 Section 10).

    PRD-023 D21 adds `?surface=v1|mcp`, `?server=<id>` (exact; unknown = empty),
    `?outcome=` (the closed `McpOutcome` vocabulary) and `?linked=true|false`,
    all ANDed with the above. `linked=false` is gateway rows with no linked
    `/v1` decision, so it excludes `/v1` rows by design (PRD 6.8).
    """
    try:
        authorize(identity, PERMISSION_AUDIT_READ_ALL)
        scope_user_id = None
    except PermissionDenied:
        try:
            authorize(identity, PERMISSION_AUDIT_READ_OWN)
        except PermissionDenied as exc:
            raise HTTPException(
                status_code=403, detail=f"Permission denied: {exc.permission}"
            ) from exc
        scope_user_id = identity.user_id

    entries = [
        _action_entry(row)
        for row in list_action_decisions(
            limit=limit,
            user_id=scope_user_id,
            decision=decision,
            audit_id=audit_id,
            surface=surface,
            mcp_server=server,
            outcome=outcome,
            linked=linked,
        )
    ]
    return ActionsResponse(entries=entries)


def _action_entry(row: ActionDecisionRow) -> ActionDecisionEntry:
    # A verbatim field passthrough (PRD-016 Section 10), except
    # `classifications`: the column is JSON text, and decoding it is the
    # reader's job (`ActionDecisionRow`'s docstring). It is only ever written by
    # `action_audit._classifications_json`, so a decode failure is a corrupt
    # row and surfaces as a 500, as a broken `/stats` read does. No catch.
    return ActionDecisionEntry(
        id=row.id,
        timestamp=row.timestamp,
        audit_id=row.audit_id,
        user_id=row.user_id,
        role=row.role,
        tool_call_id=row.tool_call_id,
        tool_name=row.tool_name,
        operation_kind=row.operation_kind,
        target_preview=row.target_preview,
        decision=row.decision,
        rule=row.rule,
        reason=row.reason,
        granted_by=row.granted_by,
        classifications=[
            ActionClassificationEntry(**c) for c in json.loads(row.classifications)
        ],
        policy_digest=row.policy_digest,
        surface=row.surface,
        mcp_server=row.mcp_server,
        # Same corrupt-row rule as `classifications`: written only by
        # `action_audit`, so a decode failure is a 500, no catch.
        skills=None if row.skills is None else json.loads(row.skills),
        linked_decision_id=row.linked_decision_id,
        outcome=row.outcome,
        duration_ms=row.duration_ms,
        result_bytes=row.result_bytes,
        result_flags=None if row.result_flags is None else json.loads(row.result_flags),
    )


@router.get("/audit/discovery", response_model=DiscoveryResponse)
def get_audit_discovery(
    identity: Identity = Depends(require_identity),
    limit: int = Query(ACTIONS_LIMIT_DEFAULT, ge=1, le=ACTIONS_LIMIT_MAX),
    user_id: Optional[str] = Query(None, min_length=1, max_length=128),
    method: Optional[DiscoveryMethodFilter] = Query(None),
    since: Optional[str] = Query(None),
) -> DiscoveryResponse:
    """MCP discovery rows, newest first, with the matching total (PRD-025 F8).

    Scoped exactly as `GET /audit`. `?user_id=`, `?method=` and `?since=` are
    ANDed with the scoping, so under `audit:read:own` another user's id reads
    as empty, not as a 403. Reads no switch: with `MCP_AUDIT_DISCOVERY` off it
    returns whatever was stored.
    """
    try:
        authorize(identity, PERMISSION_AUDIT_READ_ALL)
        scope_user_id = None
    except PermissionDenied:
        try:
            authorize(identity, PERMISSION_AUDIT_READ_OWN)
        except PermissionDenied as exc:
            raise HTTPException(
                status_code=403, detail=f"Permission denied: {exc.permission}"
            ) from exc
        scope_user_id = identity.user_id

    total, rows = list_mcp_discovery(
        limit=limit,
        scope_user_id=scope_user_id,
        user_id=user_id,
        method=method,
        # Parsed here, after the permission check: 403 wins over a bad `since`.
        since=None if since is None else _since_bound(since),
    )
    entries = [
        DiscoveryEntry(
            id=row.id,
            timestamp=row.timestamp,
            user_id=row.user_id,
            role=row.role,
            method=row.method,
            skills=row.skills,
            servers=row.servers,
            tool_count=row.tool_count,
            withheld_count=row.withheld_count,
            catalogue_digest=row.catalogue_digest,
            prompt_name=row.prompt_name,
            mcp_config_digest=row.mcp_config_digest,
        )
        for row in rows
    ]
    return DiscoveryResponse(total=total, entries=entries)


def _since_bound(since: str) -> str:
    """`?since=` in the stored `...Z` form (PRD-025 F8).

    A date or an ISO-8601 timestamp; naive means UTC, an offset is converted,
    fractions of a second are dropped. Anything else is a 422 that does not
    echo the input. `isoformat`, not `strftime`: `%Y` does not zero-pad years
    below 1000 on Linux.
    """
    try:
        parsed = datetime.fromisoformat(since)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc)
    except (ValueError, OverflowError) as exc:
        raise HTTPException(
            status_code=422, detail="since must be an ISO-8601 date or timestamp"
        ) from exc
    return parsed.replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


@router.get(
    "/skills",
    response_model=SkillsResponse,
    dependencies=[Depends(require_permission(PERMISSION_STATS_READ))],
)
def get_skills() -> SkillsResponse:
    """The configured skills and the roles holding each (PRD-023 D21, PRD 10).

    `stats:read`, read-only. `roles` is the sorted roles whose matrix holds
    `skill:<id>` (empty for every built-in role, O1). With `MCP_ENABLED=false`
    the route answers 200 with no skills and a null digest (PRD-017 D20), after
    the permission check. Reads no server URL, credential or `instructions`.
    """
    if not settings.MCP_ENABLED:
        return SkillsResponse(skills=[], mcp_config_digest=None)
    return SkillsResponse(
        skills=[
            SkillEntry(
                id=s.id,
                version=s.version,
                description=s.description,
                tools=list(s.tools),
                requires=list(s.requires),
                roles=list(authz.roles_holding(f"skill:{s.id}")),
            )
            for s in mcp_config.get_config().skills
        ],
        mcp_config_digest=mcp_config.mcp_config_digest(),
    )


@router.get(
    "/storage/status",
    response_model=StorageStatusResponse,
    dependencies=[Depends(require_permission(PERMISSION_STATS_READ))],
)
def get_storage_status() -> StorageStatusResponse:
    """Breaker, journal and counters of this process (PRD-018 F8, D16).

    In-memory only: no driver call, so it answers with the breaker open. The
    break-glass `ADMIN_TOKEN` resolves with no database read (PRD-018 auth).
    """
    return StorageStatusResponse(**dataclasses.asdict(storage_status()))


@router.get(
    "/providers/status",
    response_model=ProvidersStatusResponse,
    dependencies=[Depends(require_permission(PERMISSION_STATS_READ))],
)
def get_providers_status() -> ProvidersStatusResponse:
    """Breaker and counters of every registry provider (PRD-022 F9, D12).

    In-memory only: no database read, no upstream call, so it answers with the
    storage breaker open. Names come from the registry (a legacy deployment
    lists its implicit `openrouter`); a provider removed from it is pruned.
    Only a failure `kind` is exposed, never message text (T10).
    """
    names = [p.name for p in provider_registry.current().providers]
    status = health.providers_status(names)
    return ProvidersStatusResponse(
        instance=status.instance,
        providers={
            name: {"breaker": dataclasses.asdict(reading)}
            for name, reading in status.providers.items()
        },
        counters=dataclasses.asdict(status.counters),
    )


@router.get(
    "/stats",
    response_model=StatsResponse,
    dependencies=[Depends(require_permission(PERMISSION_STATS_READ))],
)
def get_stats() -> StatsResponse:
    # One statement for the twelve audit figures; PRD-016 adds a second, over
    # `action_decisions`, for three more (see below). The twelve were nine
    # sequential reads (PRD-007 Section 6 Pattern 3). Against a local file the fan-out cost
    # nothing; against a remote endpoint it was nine round trips per call, and
    # the latency scaled with the number of figures the response happens to
    # report. `summary_snapshot()` (STORY-010) reads them all in one. PRD-013
    # added three more (`input_tokens`, `output_tokens`,
    # `blocked_usage_limits`) to the same row.
    #
    # **`row_limit=0` is how this endpoint declines the one figure it does not
    # report.** The
    # batch returns `rows` -- the register's audit rows -- which `/stats` has no
    # field for. It cannot be projected away: `_SUMMARY_SQL` is a fixed
    # thirteen-column SELECT and per-figure projection would reopen STORY-010's
    # design. But the rows subquery ends in `LIMIT ?`, and that `?` is
    # `row_limit`, so 0 empties the column instead. Left at the default 100 this
    # would put up to 100 fully serialized audit rows -- nineteen fields each,
    # two of them preview strings -- on the wire per call with nothing reading
    # them, which is the transfer cost Section 6 Pattern 4 exists to avoid.
    # Verified against the endpoint: the column comes back `[]`, not NULL, and
    # the other figures are identical to the unlimited call.
    #
    # `ranked_limit` is deliberately *not* passed. The three `top_*` figures
    # were read here through the functions' own default of 5, which is also
    # `summary_snapshot()`'s default -- so leaving it unpassed keeps the two
    # defaults tracking each other exactly as they did before.
    #
    # No error handling is added, because none is replaced. `SummarySnapshot`'s
    # named properties re-raise the failure recorded against a figure, so a
    # broken read still raises out of this function and still becomes a 500.
    # The `errors` partition is for the caller that wants per-figure
    # attribution -- the admin console (STORY-012) -- not for this one.
    #
    # Stays a plain `def`: FastAPI dispatches it to a threadpool, and
    # `summary_snapshot()` blocks. As `async def` that blocking call would sit
    # on the event loop, which is worse than the nine reads it replaces.
    snapshot = summary_snapshot(row_limit=0)
    # PRD-016 F11. A second statement, against a different table, rather than
    # folded into `_SUMMARY_SQL`: `audit_logs` figures belong in that statement
    # (PRD-013 and PRD-022 STORY-015 widened `SUMMARY_FIGURES`, now 16), but
    # `action_decisions` is a table it never reads. `/stats` is
    # therefore two round trips, one per table; the "one `audit_logs` read"
    # claim still holds (tests/test_stats_router.py counts `audit_logs`
    # statements only).
    action_counts = count_action_decisions()

    total = snapshot.total_recorded
    successful = snapshot.successful_queries
    success_rate = f"{(successful / total * 100):.1f}%" if total > 0 else "0.0%"

    return StatsResponse(
        total_queries=total,
        blocked_duplicates=snapshot.blocked_duplicates,
        blocked_suspicious=snapshot.blocked_suspicious,
        unique_users=snapshot.unique_users,
        success_rate=success_rate,
        top_models=snapshot.top_models,
        top_users=snapshot.top_users,
        pii_detected_queries=snapshot.pii_detected_queries,
        top_pii_entities=snapshot.top_pii_entities,
        # PRD-013 6.10. Three more figures from the same statement, so still
        # one round trip.
        input_tokens=snapshot.input_tokens,
        output_tokens=snapshot.output_tokens,
        blocked_usage_limits=snapshot.blocked_usage_limits,
        # PRD-022 F9: three more from the same row, still one round trip.
        fallback_answers=snapshot.fallback_answers,
        failed_attempts=snapshot.failed_attempts,
        answers_by_provider=snapshot.answers_by_provider,
        # PRD-016 F11 / Section 10: every key is present, 0 on an empty table.
        actions_denied=action_counts["deny"],
        actions_flagged=action_counts["flag"],
        actions_allowed=action_counts["allow"],
    )
