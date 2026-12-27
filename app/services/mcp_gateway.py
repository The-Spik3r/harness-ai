"""The gateway's visible catalogue: what `tools/list` returns (PRD-023 Section 6.5, F5, D6, D7, D12).

`visible_catalogue(identity)` starts from `mcp_config.visible_tools(identity)`
(the union of the held skills' tools), fetches each server's cached upstream
list through `mcp_upstream.list_tools` (the only upstream call here; no second
cache), keeps the tools that are both held and listed, injection-inspects them
and returns the northbound tool dicts plus the `callable` map. STORY-013's call
path reuses `callable`: a withheld or unlisted tool is not callable (-32602).

Inspection (D12, T3, O6). D12 names one list, `injection`. It runs over the
tool's `description`, its `title`, and every string value under a `description`
key anywhere inside `inputSchema` (a nested property, `items`, `oneOf`, ...).
Property names, `default` and `enum` values are not inspected. A tool is
withheld, with a WARNING naming the server, the tool and the matched list
names (never the text, a pattern or a phrase), on a `block` hit, on a `flag`
hit, or when any text is longer than `PATTERN_MAX_SCAN_CHARACTERS` (the text
past the ceiling would go unscanned, so it fails closed). If a deployment's
pattern file defines no `injection` list, the built-in one is used.

The catalogue itself writes nothing: `tools/list` is not an action. With
`MCP_AUDIT_DISCOVERY` on, `record_discovery` commits one `mcp_discovery` row for
a `tools/list` or `prompts/get` before it is answered, and refuses the request
when it cannot (PRD-025 6.8, D11). The gateway never raises for an unreachable
server; that server contributes no tool and one WARNING with the exception class
name only (T16).

`call(identity, params, request_id)` is the `tools/call` path (PRD-023 Section
6.3, M3-M9, D8, D9, D13-D15). In order: M3 the params shape (a fault is -32602
and no row), M4 `usage_limits.admit(charges_budget=False)` when
`USAGE_LIMITS_ENABLED` (refused: `UsageRefused`, no row, nothing forwarded), M5
`visible_catalogue(identity).callable`, M6 `action_policy.evaluate(...,
surface=McpSurface)`, M7 the decision row, written BEFORE any forward through
`action_audit.record(..., mcp=)` with no `audit_ref` (T9: it commits or raises,
never journals), M8 the deny note or `mcp_upstream.call_tool`, M9
`record_outcome`, best effort. A call that is not callable (hidden, unlisted,
withheld, unconfigured, nonexistent) is one recorded -32602 with one text (T6).
Nothing is forwarded twice (T10). Results are not stored: size, hash and flags
only. M9 screens a result that came back from upstream (STORY-014, T14, T15): over
the server's `max_result_bytes` it is not returned and not inspected
(`result_too_large`); otherwise it is inspected as one `tool` message under the
`code` profile and withheld on a `block` hit (`result_blocked`), else returned
unmodified. Size and hash describe the upstream result; flags are
`{"list", "pattern_id"}` dicts and `{"uninspected": n}`, never text. Timeout and
upstream_error texts are made here and not screened. Texts sent to the agent name the tool and the call id, never a URL, a
header or an env name (T16).

This module imports no `mcp` package (T17); only `app/services/mcp_upstream.py`
does.
"""

import asyncio
import hashlib
import logging
import time
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace
from typing import Any, Mapping, Optional, Sequence

from app.config import settings
from app.db import database
from app.db.models import McpDiscoveryRow
from app.services import (
    action_audit,
    action_policy,
    duplicate_checker,
    mcp_config,
    mcp_upstream,
    pattern_config,
    pattern_detector,
    pipeline_executor,
    usage_limits,
)
from app.services.action_adapters import ToolCall
from app.services.identity import Identity
from app.services.tool_release import DENIAL_NOTE_TEMPLATE, NOTE_FIELD_CAP

logger = logging.getLogger(__name__)

#: JSON-RPC codes used by `call` (the router's `schemas` module is not importable from here).
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603

#: One text for every name that is not callable (T6): hidden, unlisted, withheld,
#: nonexistent and unconfigured are indistinguishable to the agent.
UNKNOWN_TOOL_MESSAGE = "Unknown tool"
INVALID_NAME_MESSAGE = "Invalid params: name must be a non-empty string"
#: One text for a prompt that is unknown or not held (PRD-023 D19): the two cases
#: share one code path and one message, and the name is never echoed.
UNKNOWN_PROMPT_MESSAGE = "Unknown prompt"
INVALID_ARGUMENTS_MESSAGE = "Invalid params: arguments must be an object"
RECORD_FAILED_MESSAGE = "decision could not be recorded"
USAGE_UNCHECKED_MESSAGE = "usage could not be checked"
#: PRD-025 D3, D11: the discovery row did not commit, so nothing is listed.
DISCOVERY_RECORD_FAILED_MESSAGE = "discovery could not be recorded"
#: Harness-made `isError` texts (PRD-023 Section 10). The call may have run.
TIMEOUT_TEXT = "[harness] {name} ({id}) timed out after {n}s; the call may have run"
UPSTREAM_ERROR_TEXT = "[harness] {name} ({id}) failed on server {server}; the call may have run"
#: The call ran and upstream answered; the harness did not return the result (STORY-014).
RESULT_TOO_LARGE_TEXT = (
    "[harness] the result of {name} ({id}) exceeded {n} bytes and was not returned; the call ran"
)
RESULT_BLOCKED_TEXT = (
    "[harness] the result of {name} ({id}) was withheld by the content policy; the call ran"
)

_NAME_CAP = 256

#: Module attribute so tests drive the once-per-period INFO expiry with an injected clock.
_now = time.monotonic

#: (kind, server, tool) -> expiry, for the INFO lines logged once per cache period.
_unlisted_logged: dict[tuple, float] = {}

_MAX_SCHEMA_DEPTH = 64
_INSPECTED_ROLE = "tool"


@dataclass(frozen=True)
class Catalogue:
    """What one identity may see and call (PRD-023 Section 6.5).

    `tools` is sorted by prefixed name. `callable` is server id -> the bare
    tool names actually emitted (held, listed and not withheld); a server with
    none is absent. `withheld` counts the tools inspection withheld (PRD-025
    6.8), not the unlisted or unreachable ones.
    """

    tools: tuple[dict, ...] = ()
    callable: Mapping[str, frozenset[str]] = field(default_factory=lambda: MappingProxyType({}))
    withheld: int = 0


def _log_once(key: tuple, message: str, *args: Any) -> None:
    """INFO once per `MCP_TOOLS_CACHE_SECONDS` for `key`; `0` logs every time."""
    ttl = settings.MCP_TOOLS_CACHE_SECONDS
    now = _now()
    for stale in [k for k, expiry in _unlisted_logged.items() if expiry <= now]:
        del _unlisted_logged[stale]
    if ttl > 0:
        if key in _unlisted_logged:
            return
        _unlisted_logged[key] = now + ttl
    logger.info(message, *args)


def _schema_descriptions(schema: Any, depth: int = 0) -> list[str]:
    """Every string value of a `description` key anywhere inside `schema`."""
    found: list[str] = []
    if depth > _MAX_SCHEMA_DEPTH:
        return found
    if isinstance(schema, dict):
        for key, value in schema.items():
            if key == "description" and isinstance(value, str):
                found.append(value)
            else:
                found.extend(_schema_descriptions(value, depth + 1))
    elif isinstance(schema, list):
        for item in schema:
            found.extend(_schema_descriptions(item, depth + 1))
    return found


def _injection_profile() -> pattern_config.Profile:
    lists = pattern_config.get_policy().lists
    injection = lists.get("injection") or pattern_config.BUILT_IN_POLICY.lists["injection"]
    return pattern_config.Profile(
        name="mcp-catalogue", lists=(injection,), roles={_INSPECTED_ROLE: "block"}
    )


def _withheld_by(tool: mcp_upstream.UpstreamTool) -> tuple[str, ...]:
    """The list names that withhold `tool`; empty means it is clean."""
    texts = [tool.description]
    if tool.title:
        texts.append(tool.title)
    texts.extend(_schema_descriptions(tool.input_schema))
    turns = [SimpleNamespace(role=_INSPECTED_ROLE, content=t) for t in texts if t]
    result = pattern_detector.inspect(
        turns, _injection_profile(), max_scan_characters=settings.PATTERN_MAX_SCAN_CHARACTERS
    )
    names: list[str] = []
    if result.block is not None:
        names.append(result.block.list_name)
    names.extend(h.list_name for h in result.flags)
    if result.truncated and not names:
        names.append("scan_ceiling")
    return tuple(dict.fromkeys(names))


def _northbound(server: str, tool: mcp_upstream.UpstreamTool) -> dict:
    """One tool as `tools/list` shows it. `inputSchema` is verbatim (`x-mcp-header`
    survives). `icons` and `_meta` are dropped (STORY-002 safe default)."""
    entry: dict = {
        "name": f"{server}__{tool.name}",
        "description": tool.description,
        "inputSchema": tool.input_schema,
    }
    if tool.title is not None:
        entry["title"] = tool.title
    if tool.output_schema is not None:
        entry["outputSchema"] = tool.output_schema
    if tool.annotations is not None:
        entry["annotations"] = tool.annotations
    return entry


async def visible_catalogue(identity: Identity) -> Catalogue:
    """The tools `identity` may see and call, prefixed and inspected (D6, D7, D12)."""
    visible = mcp_config.visible_tools(identity)
    if not visible:
        return Catalogue()
    server_ids = sorted(visible)
    listed = await asyncio.gather(
        *(mcp_upstream.list_tools(sid, identity.user_id) for sid in server_ids),
        return_exceptions=True,
    )
    entries: list[dict] = []
    callable_by_server: dict[str, frozenset[str]] = {}
    withheld = 0
    for sid, upstream in zip(server_ids, listed):
        if isinstance(upstream, BaseException) and not isinstance(upstream, Exception):
            raise upstream  # CancelledError and friends are never swallowed
        if isinstance(upstream, Exception):
            # The class name only: an exception's text may carry a URL or a header (T16).
            logger.warning(
                "mcp tools/list: server=%s failed (%s)", sid, type(upstream).__name__
            )
            continue
        by_name = {t.name: t for t in upstream}
        emitted: set[str] = set()
        for bare in sorted(visible[sid]):
            tool = by_name.get(bare)
            if tool is None:
                _log_once(
                    ("unlisted", sid, bare),
                    "mcp tools/list: server=%s tool=%s is in a held skill but not listed upstream",
                    sid, bare,
                )
                continue
            matched = _withheld_by(tool)
            if matched:
                logger.warning(
                    "mcp tools/list: withheld server=%s tool=%s lists=%s",
                    sid, bare, ",".join(matched),
                )
                withheld += 1
                continue
            if tool.input_schema.get("type") != "object":
                _log_once(
                    ("schema", sid, bare),
                    "mcp tools/list: server=%s tool=%s inputSchema is not type=object; passed through",
                    sid, bare,
                )
            entries.append(_northbound(sid, tool))
            emitted.add(bare)
        if emitted:
            callable_by_server[sid] = frozenset(emitted)
    entries.sort(key=lambda e: e["name"])
    return Catalogue(
        tools=tuple(entries),
        callable=MappingProxyType(callable_by_server),
        withheld=withheld,
    )


# --- tools/call (PRD-023 Section 6.3, M3-M9) -----------------------------------


class GatewayRpcError(Exception):
    """A JSON-RPC error the router answers as HTTP 200 (`code`, `message`)."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


class UsageRefused(Exception):
    """M4: the usage limit refused the call. The router answers 429 with `Retry-After`."""

    def __init__(self, retry_after_seconds: int, limit: str):
        super().__init__(f"usage limit reached: {limit}")
        self.retry_after_seconds = retry_after_seconds
        self.limit = limit


def result_digest(canonical: str) -> tuple[int, str]:
    """`(byte length, sha256 hex)` of an upstream result's canonical JSON: what the
    row keeps instead of the result (T14). STORY-014: the text is serialized once
    by `_screen_result` and describes what upstream returned, even when the
    harness withholds it (`hash_prompt` is sha256 hex over UTF-8)."""
    return len(canonical.encode("utf-8")), duplicate_checker.hash_prompt(canonical)


def _inspect_result(content: Any, structured: Any) -> tuple[list[dict], int, bool]:
    """`(hits, uninspected, blocked)` for one upstream result (PRD-023 Section 6.7, T14, T15).

    One `tool` message under the `code` profile: every `text` block, the `text` of
    a `resource` block, then the canonical `structuredContent`, joined with
    newlines. `hits` are `{"list", "pattern_id"}` dicts, `pattern_id` being the
    zero-based index of the pattern within its list: the pattern source would
    equal the matched text for a phrase list (T14). `uninspected` counts every
    block that was not read (image, audio, resource_link, unknown, blob-only) plus
    one when the scan ceiling cut the text. Never indexes a block: odd shapes count.
    """
    texts: list[str] = []
    uninspected = 0
    for block in content if isinstance(content, list) else ():
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text" and isinstance(block.get("text"), str):
            texts.append(block["text"])
        elif kind == "resource":
            resource = block.get("resource")
            text = resource.get("text") if isinstance(resource, dict) else None
            if isinstance(text, str):
                texts.append(text)
            else:
                uninspected += 1
        else:
            uninspected += 1
    if not isinstance(content, list) and content is not None:
        uninspected += 1
    if structured is not None:
        texts.append(action_audit.canonical_json(structured))
    profile = pattern_config.get_profile("code")
    found = pattern_detector.inspect(
        [SimpleNamespace(role=_INSPECTED_ROLE, content="\n".join(texts))],
        profile,
        max_scan_characters=settings.PATTERN_MAX_SCAN_CHARACTERS,
    )
    if found.truncated:
        uninspected += 1  # the tail went unscanned: fail toward counting it
    hits: list[dict] = []
    all_hits = list(found.flags) + ([found.block] if found.block is not None else [])
    for hit in all_hits:
        pattern_id = -1
        for plist in profile.lists:
            if plist.name == hit.list_name and hit.pattern in plist.patterns:
                pattern_id = plist.patterns.index(hit.pattern)
                break
        entry = {"list": hit.list_name, "pattern_id": pattern_id}
        if entry not in hits:
            hits.append(entry)
    hits.sort(key=lambda h: (h["list"], h["pattern_id"]))
    return hits, uninspected, found.block is not None


def _screen_result(
    server: str, name: str, call_id: str, upstream: dict, failed: bool
) -> tuple[dict, str, Optional[int], Optional[str], list]:
    """M9 screening of a result that came back from upstream (STORY-014).

    `(result, recorded outcome, size, hash, flags)`. Size and hash always describe
    the upstream result. Over the server's `max_result_bytes`: not returned and not
    inspected (T15). A hit in a list whose `tool` cell is `block`: withheld (T3).
    Otherwise `upstream` is returned unmodified. A fault in screening fails closed
    (`result_blocked`) with the exception class only (T16).
    """
    size: Optional[int] = None
    digest: Optional[str] = None
    try:
        size, digest = result_digest(action_audit.canonical_json(upstream))
        cap = mcp_config.get_config().servers[server].max_result_bytes
        if size > cap:
            return (
                _harness_error(
                    RESULT_TOO_LARGE_TEXT.format(
                        name=name[:NOTE_FIELD_CAP], id=call_id[:NOTE_FIELD_CAP], n=cap
                    )
                ),
                "result_too_large", size, digest, [],
            )
        hits, uninspected, blocked = _inspect_result(
            upstream.get("content"), upstream.get("structuredContent")
        )
    except Exception as exc:
        logger.error(
            "mcp result screening failed: server=%s (%s); withheld", server, type(exc).__name__
        )
        return (
            _harness_error(
                RESULT_BLOCKED_TEXT.format(name=name[:NOTE_FIELD_CAP], id=call_id[:NOTE_FIELD_CAP])
            ),
            "result_blocked", size, digest, [],
        )
    flags: list = list(hits)
    if uninspected:
        flags.append({"uninspected": uninspected})
    if blocked:
        return (
            _harness_error(
                RESULT_BLOCKED_TEXT.format(name=name[:NOTE_FIELD_CAP], id=call_id[:NOTE_FIELD_CAP])
            ),
            "result_blocked", size, digest, flags,
        )
    return upstream, ("tool_error" if failed else "ok"), size, digest, flags


def _link_clock() -> datetime:
    """The correlation window's clock; tests monkeypatch it (PRD-023 M7)."""
    return datetime.now(timezone.utc)


def _link_candidates(server: Optional[str], tool: Optional[str], decision: Any) -> tuple[str, ...]:
    """The raw `/v1` names this call may continue (PRD-023 M7, D15): one per configured
    alias prefix. Empty (no claim) for an unconfigured server or a denied call."""
    if server is None or tool is None or decision.decision not in ("allow", "flag"):
        return ()
    return tuple(f"{p}{server}__{tool}" for p in mcp_config.get_config().v1_prefixes)


def _tool_result(content: list, is_error: bool, structured: Optional[dict] = None) -> dict:
    result: dict = {"content": content, "isError": is_error}
    if structured is not None:
        result["structuredContent"] = structured
    return result


def _harness_error(text: str) -> dict:
    return _tool_result([{"type": "text", "text": text}], True)


def _held_skill_labels(identity: Identity, prefixed: str) -> tuple[str, ...]:
    return tuple(
        f"{s.id}@{s.version}" for s in mcp_config.held_skills(identity) if prefixed in s.tools
    )


# --- prompts/* (PRD-023 F8, D19) ---------------------------------------------------------


def _held_prompts(identity: Identity) -> dict:
    """Prompt name -> held skill, in config order. A skill the role does not hold is
    absent, so "unknown" and "not held" cannot be told apart by a caller."""
    return {f"skill-{s.id}": s for s in mcp_config.held_skills(identity)}


def list_prompts(identity: Identity) -> list[dict]:
    """`prompts/list`: one prompt `skill-<id>` per held skill (PRD-023 D19).

    Pure config read: no database, no upstream, no usage admit, no audit row
    (D13: admit is per `tools/call`). Upstream prompts are not proxied (D19)."""
    return [{"name": name, "description": s.description} for name, s in _held_prompts(identity).items()]


def get_prompt(identity: Identity, params: Mapping[str, Any]) -> dict:
    """`prompts/get`: the skill's instructions as one `user` text message (PRD-023 D19).

    `arguments` is ignored: the prompts declare none. A name that is unknown or
    not held raises -32602 with `UNKNOWN_PROMPT_MESSAGE` (same text, same path).
    No upstream call, no admit; the router records it (`record_discovery`)."""
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise GatewayRpcError(_INVALID_PARAMS, INVALID_NAME_MESSAGE)
    skill = _held_prompts(identity).get(name)
    if skill is None:
        raise GatewayRpcError(_INVALID_PARAMS, UNKNOWN_PROMPT_MESSAGE)
    return {
        "description": skill.description,
        "messages": [{"role": "user", "content": {"type": "text", "text": skill.instructions}}],
    }


# --- discovery rows (PRD-025 6.8, D11) ----------------------------------------------------


def description_hashes(tools: Sequence[Mapping[str, Any]]) -> list[tuple[str, str]]:
    """`(prefixed name, sha256 hex of the description)` per listed tool: what the
    `tools/list` INFO line prints and what `catalogue_digest` is made of."""
    return [
        (t["name"], hashlib.sha256(t["description"].encode("utf-8")).hexdigest()) for t in tools
    ]


def catalogue_digest(pairs: Sequence[tuple[str, str]]) -> str:
    """One digest of a catalogue's names and descriptions, whatever their order
    (PRD-025 6.8).

    A configured tool name has no character restriction, so it is escaped into its
    line: it then holds no newline and cannot pass itself off as two tools. Every
    line ends in a fixed-width hash, so `=` in a name is harmless."""
    lines = sorted(
        f"{name.encode('unicode_escape').decode('ascii')}=sha256:{digest}" for name, digest in pairs
    )
    return "sha256:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()


async def record_discovery(
    identity: Identity,
    method: str,
    *,
    catalogue: Optional[Catalogue] = None,
    hashes: Sequence[tuple[str, str]] = (),
    prompt_name: Optional[str] = None,
) -> None:
    """Commit the `mcp_discovery` row before the reply leaves (PRD-025 D3, D11).

    `catalogue` and its `hashes` come with `tools/list`, `prompt_name` with a
    `prompts/get` that resolved. With `MCP_AUDIT_DISCOVERY` off: nothing at all.
    A row that cannot be written, an open breaker included, is -32603 and the
    content is not sent. Never journaled (D11). The log names the exception class
    only."""
    if not settings.MCP_AUDIT_DISCOVERY:
        return
    try:
        servers = tool_count = withheld_count = digest = None
        if catalogue is not None:
            servers = ",".join(sorted(catalogue.callable)) or None
            tool_count = len(catalogue.tools)
            withheld_count = catalogue.withheld
            digest = catalogue_digest(hashes)
        row = McpDiscoveryRow(
            timestamp=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            user_id=identity.user_id,
            role=identity.role,
            method=method,
            skills=",".join(sorted(s.id for s in mcp_config.held_skills(identity))) or None,
            servers=servers,
            tool_count=tool_count,
            withheld_count=withheld_count,
            catalogue_digest=digest,
            prompt_name=prompt_name,
            mcp_config_digest=mcp_config.mcp_config_digest(),
            write_id=uuid.uuid4().hex,
        )
        await pipeline_executor.run_in_pipeline(database.insert_mcp_discovery, row)
    except Exception as exc:
        logger.warning(
            "mcp %s: discovery not recorded: user_id=%s (%s)",
            method, identity.user_id, type(exc).__name__,
        )
        raise GatewayRpcError(_INTERNAL_ERROR, DISCOVERY_RECORD_FAILED_MESSAGE)


def _parse_params(params: Mapping[str, Any]) -> tuple[str, dict, str]:
    """M3: `(name, arguments, canonical arguments text)`. A fault is -32602, no row."""
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise GatewayRpcError(_INVALID_PARAMS, INVALID_NAME_MESSAGE)
    arguments = params["arguments"] if "arguments" in params else {}
    if not isinstance(arguments, dict):
        raise GatewayRpcError(_INVALID_PARAMS, INVALID_ARGUMENTS_MESSAGE)
    try:
        canonical = action_audit.canonical_json(arguments)
    except (ValueError, TypeError, RecursionError):
        raise GatewayRpcError(_INVALID_PARAMS, INVALID_ARGUMENTS_MESSAGE)
    return name, arguments, canonical


async def _admit(identity: Identity) -> None:
    """M4. Counts the attempt; `charges_budget=False` (a tool call spends no model tokens)."""
    if not settings.USAGE_LIMITS_ENABLED:
        return
    try:
        admission = await pipeline_executor.run_in_pipeline(usage_limits.admit, identity, False)
    except usage_limits.UsageLimitError:
        raise GatewayRpcError(_INTERNAL_ERROR, USAGE_UNCHECKED_MESSAGE)
    if not admission.admitted:
        refusal = admission.refusal
        now = datetime.now(timezone.utc)
        raise UsageRefused(usage_limits.retry_after_seconds(refusal, now), refusal.limit)


async def _write_outcome(
    identity: Identity,
    row_id: int,
    outcome: str,
    duration_ms: int,
    size: Optional[int],
    digest: Optional[str],
    flags: Any,
) -> None:
    """M9: best effort. Never raises into the response path."""
    try:
        await pipeline_executor.run_in_pipeline(
            action_audit.record_outcome,
            row_id, outcome, duration_ms, size, digest, tuple(flags),
            user_id=identity.user_id,
        )
    except Exception as exc:
        logger.error(
            "mcp outcome not recorded: user_id=%s row_id=%s: %s",
            identity.user_id, row_id, type(exc).__name__,
        )


async def call(identity: Identity, params: Mapping[str, Any], request_id: Any) -> dict:
    """One `tools/call` (M3-M9). Returns the MCP result dict; raises `GatewayRpcError`
    or `UsageRefused`. Nothing is forwarded until the decision row has committed."""
    name, arguments, canonical = _parse_params(params)
    await _admit(identity)

    catalogue = await visible_catalogue(identity)
    try:
        server, tool = mcp_config.split_tool(name)
    except ValueError:
        server, tool = None, None
    if server is not None:
        surface = action_policy.McpSurface(server, catalogue.callable.get(server, frozenset()))
        engine_call = ToolCall(str(request_id), tool, canonical)
    else:
        surface = action_policy.McpSurface("", frozenset())
        engine_call = ToolCall(str(request_id), name[:_NAME_CAP], canonical)
    decision = action_policy.evaluate(engine_call, identity, surface=surface)

    arguments_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    record = action_audit.McpRecord(
        surface="mcp",
        mcp_server=server,
        skills=_held_skill_labels(identity, name) if server is not None else (),
        arguments_canonical_hash=arguments_hash,
        # M7: the claim rides the pre-forward insert (one statement, no extra round trip).
        linked_decision_id=None,
        mcp_config_digest=mcp_config.mcp_config_digest(),
        jsonrpc_id=request_id,
        audit_id=None,
        link_candidates=_link_candidates(server, tool, decision),
        link_window_seconds=settings.MCP_LINK_WINDOW_SECONDS,
        link_now=_link_clock(),
    )
    try:
        row_ids = await pipeline_executor.run_in_pipeline(
            action_audit.record, [decision], identity, mcp=record
        )
        if len(row_ids) != 1:
            raise RuntimeError("unexpected row count")
    except Exception as exc:
        # Class name only (T16). Nothing was forwarded: the row is the evidence (T9).
        logger.warning(
            "mcp tools/call: decision not recorded: user_id=%s server=%s (%s)",
            identity.user_id, server, type(exc).__name__,
        )
        raise GatewayRpcError(_INTERNAL_ERROR, RECORD_FAILED_MESSAGE)
    row_id = row_ids[0]

    logger.info(
        "mcp tools/call: user=%s server=%s tool=%s decision=%s rule=%s",
        identity.user_id, server, tool, decision.decision, decision.rule,
    )
    if decision.rule == "tool.not_in_skill":
        raise GatewayRpcError(_INVALID_PARAMS, UNKNOWN_TOOL_MESSAGE)
    call_id = str(request_id)
    if decision.decision == "deny":
        return _harness_error(
            DENIAL_NOTE_TEMPLATE.format(
                name=name[:NOTE_FIELD_CAP], id=call_id[:NOTE_FIELD_CAP], reason=decision.reason
            )
        )

    started = time.monotonic()
    try:
        outcome = await mcp_upstream.call_tool(server, identity.user_id, tool, arguments)
    except Exception as exc:  # call_tool never raises for an upstream failure; stay safe
        outcome = mcp_upstream.CallOutcome("upstream_error", detail=type(exc).__name__)
    duration_ms = int((time.monotonic() - started) * 1000)

    size: Optional[int] = None
    digest: Optional[str] = None
    flags: list = []
    if outcome.outcome == "timeout":
        recorded = "timeout"
        seconds = mcp_config.get_config().servers[server].timeout_seconds
        result = _harness_error(
            TIMEOUT_TEXT.format(name=name[:NOTE_FIELD_CAP], id=call_id[:NOTE_FIELD_CAP], n=seconds)
        )
    elif outcome.outcome == "too_large":
        # Over the transport cap, so over `max_result_bytes` (mcp_upstream.sse_event_limit): the call
        # ran and its result never arrived whole. Size and hash stay NULL: nothing was measured (T15).
        recorded = "result_too_large"
        cap = mcp_config.get_config().servers[server].max_result_bytes
        result = _harness_error(
            RESULT_TOO_LARGE_TEXT.format(name=name[:NOTE_FIELD_CAP], id=call_id[:NOTE_FIELD_CAP], n=cap)
        )
    elif outcome.outcome == "upstream_error":
        recorded = "upstream_error"
        result = _harness_error(
            UPSTREAM_ERROR_TEXT.format(
                name=name[:NOTE_FIELD_CAP], id=call_id[:NOTE_FIELD_CAP], server=server
            )
        )
    else:
        failed = outcome.outcome == "error" or outcome.is_error
        upstream = _tool_result(outcome.content, failed, outcome.structured)
        result, recorded, size, digest, flags = _screen_result(
            server, name, call_id, upstream, failed
        )
    # `detail` is credential-safe by contract (mcp_upstream); it goes to the log, never the response.
    logger.info(
        "mcp tools/call: user=%s server=%s tool=%s outcome=%s duration_ms=%d detail=%s",
        identity.user_id, server, tool, recorded, duration_ms, outcome.detail,
    )
    await _write_outcome(identity, row_id, recorded, duration_ms, size, digest, flags)
    return result
