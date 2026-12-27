import logging
import re
from pathlib import PurePosixPath, PureWindowsPath
from typing import Optional
from urllib.parse import parse_qs, urlsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# One constant, owned by the journal (PRD-018 Section 9.3). audit_journal imports
# no settings, so this import cannot form a cycle.
from app.db.audit_journal import _JOURNAL_ENTRY_RESERVE_BYTES

logger = logging.getLogger(__name__)

# Accepted DATABASE_URL schemes: the two spellings libpq itself accepts.
_POSTGRES_SCHEMES = ("postgresql://", "postgres://")

# Schemes this application used before it moved to PostgreSQL. Each is a startup
# error with its own message: a deployment that upgrades without migrating its
# data must be told so, not shown "unsupported scheme".
_LIBSQL_SCHEMES = ("libsql://", "https://", "http://", "wss://", "ws://")

# Matches every spelling of the file URL PRD-007 removed: sqlite:///relative,
# sqlite:////absolute, and sqlite:///:memory:.
_SQLITE_SCHEME = "sqlite:"

_DATABASE_URL_EXAMPLE = "postgresql://harness:<password>@postgres:5432/harness"

# The `sslmode` values that refuse a plaintext connection. `prefer`, libpq's
# default, silently falls back to plaintext, so for a remote host it does not count.
_TLS_SSLMODES = frozenset({"require", "verify-ca", "verify-full"})

# Host names that reach this machine from inside a container. Dotted, so the
# "single label" rule of `_is_local_database_host` does not cover them.
_DOCKER_HOST_ALIASES = frozenset({"host.docker.internal", "gateway.docker.internal"})

# How many connections the pool may hold beyond one per pipeline worker: the
# journal drainer, the readiness probe and the admin reads run on other threads.
_POOL_HEADROOM = 4

# What each setting that bounds a resource controls, quoted by its validator
# so the message says why 0 or a negative value is rejected, not just that
# it is. The first three arrived with PRD-010's pipeline sizes; PRD-011 added
# the fourth, which is why the name no longer says "pipeline", PRD-012 the
# fifth and PRD-016 the sixth.
_POSITIVE_LIMIT_DESCRIPTIONS = {
    "CONTEXT_MAX_MESSAGES": "the maximum number of messages a conversation may carry into the pipeline",
    "CONTEXT_MAX_CHARACTERS": "the maximum total characters across message contents in a conversation",
    "PIPELINE_MAX_WORKERS": "the number of threads in the dedicated pipeline executor",
    "PATTERN_MAX_SCAN_CHARACTERS": "the per-message ceiling on characters any one pattern scan runs over",
    "PII_MAX_CHARACTERS_CODE": (
        "the analyzable characters per request the code profile's PII redaction "
        "runs over; a longer conversation is refused"
    ),
    "ACTION_MAX_ARGUMENT_CHARACTERS": (
        "the ceiling on characters in a tool call's arguments string, over which "
        "the call is denied as tool.malformed. 0 does not remove the ceiling -- "
        "there is no unbounded value; set a positive count instead, e.g. "
        "ACTION_MAX_ARGUMENT_CHARACTERS=100000 (the default)"
    ),
    "DUPLICATE_SEMANTIC_MAX_CANDIDATES": (
        "the most recent same-user, same-context prompts the semantic duplicate "
        "tier compares a request against (PRD-024 D8), e.g. "
        "DUPLICATE_SEMANTIC_MAX_CANDIDATES=200 (the default)"
    ),
    "DUPLICATE_SEMANTIC_MIN_WORDS": (
        "the fewest words an anchor needs before the semantic duplicate tier "
        "looks at it; shorter prompts are skipped (PRD-024 D8), e.g. "
        "DUPLICATE_SEMANTIC_MIN_WORDS=4 (the default)"
    ),
}

# The entity names Presidio's default English registry supports, at the
# version requirements.txt pins (2.2.364). PII_ENTITIES_CODE is checked against
# this constant rather than a loaded analyzer, because Settings is built before
# any model loads (PRD-012 STORY-005). tests/test_config.py compares it to the
# live registry, so an upgrade that changes the registry turns a test red
# instead of drifting silently.
_PRESIDIO_ENTITY_NAMES = frozenset(
    {
        "CREDIT_CARD",
        "CRYPTO",
        "DATE_TIME",
        "EMAIL_ADDRESS",
        "IBAN_CODE",
        "IP_ADDRESS",
        "LOCATION",
        "MAC_ADDRESS",
        "MEDICAL_LICENSE",
        "NRP",
        "ORGANIZATION",
        "PERSON",
        "PHONE_NUMBER",
        "UK_NHS",
        "URL",
        "US_BANK_NUMBER",
        "US_DRIVER_LICENSE",
        "US_ITIN",
        "US_PASSPORT",
        "US_SSN",
    }
)

# Usage limits (PRD-013 Section 6.6). A limit map is `role=value` pairs with a
# required `*` entry; a value is an integer >= 1 or the word below. Each
# setting's validator message quotes its own example, so the operator who
# mistyped one is shown a value that would have booted.
_UNLIMITED = "unlimited"
_LIMIT_MAP_EXAMPLES = {
    "USAGE_DAILY_TOKEN_BUDGET": "*=1000000,admin=unlimited",
    "USAGE_REQUESTS_PER_MINUTE": "*=60,admin=120",
}
# Digits only: a bare int() would also accept "+5", "1_000" and " 7 ".
_LIMIT_VALUE_RE = re.compile(r"[0-9]+")

# The ingresses BREAK_GLASS_INGRESSES may name (PRD-013 Section 6.8). `v1` is
# absent by design, not by omission: ADMIN_TOKEN is never accepted there
# (Decision D4), and the setting can tighten the other two but never loosen.
_BREAK_GLASS_ACCEPTED = frozenset({"query", "chat"})

# The hosts OPENROUTER_BASE_URL may name over plaintext http:// (PRD-015
# Section 9.3, T10). Plaintext only where the key cannot leave the machine:
# a local stub upstream for E2E runs. Every other host needs https://.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _scheme_of(url: str) -> str:
    """The scheme part of a URL, and the only part of one any message quotes.

    A PostgreSQL URL carries `user:password@`, and PRD-007 Section 9 requires
    the credential to be "never logged, never echoed in error messages". Quoting
    the scheme alone makes that structural rather than something every `raise`
    below has to remember.
    """
    head, separator, _ = url.partition("://")
    if separator:
        return head + separator
    return f"{url.split(':', 1)[0]}:" if ":" in url else ""


def _is_local_database_host(host: str) -> bool:
    """Whether the password may travel to `host` without TLS.

    True for loopback, for a single-label name (a compose service such as
    `postgres`, which only resolves on a private Docker network) and for the
    names Docker gives the machine it runs on. Everything else, a private
    address included, is a network this application knows nothing about.
    """
    name = host.lower()
    return name in _LOOPBACK_HOSTS or name in _DOCKER_HOST_ALIASES or (
        "." not in name and ":" not in name
    )


def _split_comma_list(value: str) -> list[str]:
    """A comma-separated setting as a list, parsed exactly as `pii_entities_list` does."""
    return [item.strip() for item in value.split(",") if item.strip()]


_MCP_DEFAULT_PORTS = {"http": 80, "https": 443}


def _normalize_mcp_origin(entry: str) -> str:
    """One MCP_ALLOWED_ORIGINS entry as `scheme://host[:port]` (PRD-023 Section 9.3).

    Lowercased, no trailing slash, default port dropped. A path, wildcard,
    missing or non-http(s) scheme, query, fragment or userinfo raises
    ValueError naming the setting and the entry."""
    example = "Example: MCP_ALLOWED_ORIGINS=https://app.example.com,http://localhost:3000."

    def refuse(rule: str) -> ValueError:
        return ValueError(
            f"MCP_ALLOWED_ORIGINS entry {entry!r} is not a bare origin: {rule}. {example}"
        )

    if "*" in entry:
        raise refuse("wildcards are not allowed")
    try:
        parts = urlsplit(entry)
        port = parts.port
        host = parts.hostname
    except ValueError as exc:
        raise refuse("it is not a valid URL or its port is invalid") from exc
    scheme = parts.scheme.lower()
    if scheme not in _MCP_DEFAULT_PORTS:
        raise refuse("the scheme must be http or https")
    if not host:
        raise refuse("a host is required")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise refuse("credentials are not allowed")
    if parts.path not in ("", "/"):
        raise refuse("a path is not allowed")
    if parts.query or parts.fragment or "?" in entry or "#" in entry:
        raise refuse("a query or fragment is not allowed")
    if ":" in host:
        host = f"[{host}]"
    if port is not None and port != _MCP_DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}:{port}"
    return f"{scheme}://{host}"


def _parse_limit_map(setting: str, value: str) -> dict[str, Optional[int]]:
    """A `role=value` limit map as `{role: limit}`, `None` meaning unlimited (PRD-013).

    Entries are checked left to right -- shape, then value, then a repeated
    role -- and the required `*` entry last, so an empty value reports the
    missing `*`. Role names are not checked against the RBAC matrix:
    RBAC_ROLES_FILE may define any role and is loaded after Settings is built,
    and an unknown role simply gets `*` (PRD-013 Section 6.6).

    The field validator calls this to stop a bad value at startup, and the
    parsed properties call it again for the dict.
    """
    example = f"Example: {setting}={_LIMIT_MAP_EXAMPLES[setting]}."
    limits: dict[str, Optional[int]] = {}

    for entry in _split_comma_list(value):
        role, separator, raw = entry.partition("=")
        role, raw = role.strip(), raw.strip()
        if not separator or not role:
            raise ValueError(f"{setting} entry {entry!r} is not a role=value pair. {example}")

        if raw == _UNLIMITED:
            limit = None
        elif _LIMIT_VALUE_RE.fullmatch(raw) and int(raw) >= 1:
            limit = int(raw)
        else:
            zero_note = (
                " 0 does not turn the limit off; set USAGE_LIMITS_ENABLED=false for that."
                if _LIMIT_VALUE_RE.fullmatch(raw)
                else ""
            )
            raise ValueError(
                f"{setting} entry {entry!r} has value {raw!r}; each value must be an "
                f"integer >= 1 or {_UNLIMITED!r}.{zero_note} {example}"
            )

        if role in limits:
            raise ValueError(
                f"{setting} lists role {role!r} twice (in {value!r}). Each role may "
                f"appear once. {example}"
            )
        limits[role] = limit

    if "*" not in limits:
        raise ValueError(
            f"{setting} must include a '*' entry, the limit for any role not listed, "
            f"got {value!r}. {example}"
        )
    return limits


class Settings(BaseSettings):
    # hide_input_in_errors (PRD-015 STORY-002): pydantic otherwise appends
    # `input_value=<the whole value>` to every validation error, which would
    # undo `_scheme_of`'s rule for any URL carrying credentials. Each
    # validator's own message already says what it needs to.
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", hide_input_in_errors=True
    )

    # Required unless PROVIDERS_FILE is set (PRD-020 Section 4, Section 9.3, D1);
    # enforced by _validate_openrouter_api_key_required. A provider's `key_env`
    # naming OPENROUTER_API_KEY is checked by the registry (STORY-003).
    OPENROUTER_API_KEY: str = ""
    ADMIN_TOKEN: str

    # PostgreSQL. DATABASE_URL names a server, not a file, and carries no
    # default: a default that silently creates a local database nobody reads and
    # nobody backs up is the failure mode PRD-007 removed. The password travels in
    # the URL, percent-encoded; a remote host must also ask for TLS (`sslmode`).
    DATABASE_URL: str

    # Read by docker compose for its `postgres` service, never by the application.
    # Declared because pydantic refuses an unknown name in `.env`, which would stop
    # `scripts/manage_users.py` and a server run on the host next to that file.
    POSTGRES_PASSWORD: str = ""

    # The libSQL token of the storage this application used before PostgreSQL. The
    # application ignores it. It stays declared because pydantic refuses an unknown
    # name in `.env`, and an upgraded deployment still has it there, needed both by
    # scripts/migrate_to_postgres.py and to roll back.
    TURSO_AUTH_TOKEN: str = ""

    # The most connections one process opens. Unset means one per pipeline worker
    # plus `_POOL_HEADROOM`; see `db_pool_max_size`. Every process has its own pool,
    # so the server's max_connections must cover instances x this value.
    DB_POOL_MAX_SIZE: Optional[int] = None

    # How long a new connection, or a wait for a free pooled one, may take.
    DB_CONNECT_TIMEOUT_SECONDS: int = 5

    # How long one statement may run. The server enforces it (statement_timeout),
    # and app/db/database.py enforces it again on its own clock one second later,
    # because a server that stopped answering cannot enforce anything.
    DB_STATEMENT_TIMEOUT_SECONDS: float = 5.0

    # Whether startup touches the database at all -- STORY-008's reachability
    # guard and the schema migration behind it. The only sanctioned `False` is
    # the Dockerfile's builder stage: `reflex export` imports `chat_ui.chat_ui`,
    # which calls `init_db()` at import, and PRD-007 Section 11 requires the
    # build to succeed with no reachable database. STORY-014 sets it there,
    # beside the `DATABASE_URL` build placeholder it already owns.
    #
    # It gates the schema work as well as the probe, because gating only the
    # probe would leave the build doing exactly what it cannot do -- reach the
    # database -- one line later. The consequence is stated rather than defended
    # against: `False` in a running deployment boots an application whose schema
    # was never created, and it fails on first use. Defending against that would
    # mean probing the database, which is the thing being skipped.
    DB_BOOTSTRAP_ENABLED: bool = True

    PORT: int = 8000
    HOST: str = "0.0.0.0"
    LOG_LEVEL: str = "INFO"

    # RBAC (PRD-005). RBAC_DEFAULT_ROLE was added by STORY-004 for
    # scripts/manage_users.py; the rest of this group is added by STORY-005.
    RBAC_ENABLED: bool = True
    RBAC_DEFAULT_ROLE: str = "user"
    RBAC_ROLES_FILE: str = ""
    MODEL_ALLOWLIST: str = "gpt-4,claude-3-sonnet,openai/gpt-4o,anthropic/claude-3.5-sonnet"

    PII_REDACTION_ENABLED: bool = True
    PII_SCORE_THRESHOLD: float = 0.35
    PII_ENTITIES: str = "PERSON,EMAIL_ADDRESS,PHONE_NUMBER,CREDIT_CARD,US_SSN,IBAN_CODE,LOCATION"
    PII_NLP_MODEL: str = "en_core_web_lg"

    # Chat sessions (PRD-008). CHAT_HISTORY_ENABLED is the master switch for
    # transcript persistence: false means no chat_sessions or chat_messages row
    # is written, none is read, no rail is shown, and the chat behaves exactly
    # as it did before this PRD (PRD-008 Section 9, Risk 1) -- the supported
    # configuration for a deployment that must not hold prompt text at rest.
    # CHAT_SESSION_LIMIT caps how many sessions the rail lists per user.
    # Nothing reads either setting yet: app/services/chat_sessions.py, added by
    # STORY-006, is the only consumer.
    CHAT_HISTORY_ENABLED: bool = True
    CHAT_SESSION_LIMIT: int = 50

    # The Reports section (app/services/reports.py) reads the delivery record the
    # story workflow writes under `.agents/`. Empty means `.agents` at the
    # repository root. REPORTS_REPO_URL is where a report's commit SHA links to.
    REPORTS_AGENTS_DIR: str = ""
    REPORTS_REPO_URL: str = "https://github.com/The-Spik3r/harness-ai"

    # Multi-turn pipeline (PRD-010). Defaults and startup validation land now;
    # no production code reads these yet -- each field names the story that
    # becomes its consumer.

    # Upstream request timeout in seconds, replacing the hard-coded 30.0.
    # Consumed by STORY-005's call_openrouter.
    OPENROUTER_TIMEOUT_SECONDS: float = 120.0

    # Upstream base URL (PRD-015 D10); call_openrouter appends
    # `/chat/completions` and reads it per call. It exists so E2E runs can point
    # the client at a local stub (STORY-014). Operator-only: whoever sets it
    # receives OPENROUTER_API_KEY, hence the https-or-loopback validator below.
    OPENROUTER_BASE_URL: str = "https://openrouter.ai/api/v1"

    # Max messages a conversation may carry into the pipeline. Consumed by
    # STORY-008's context-limit refusal.
    CONTEXT_MAX_MESSAGES: int = 100

    # Max total characters across message contents in a conversation -- the
    # sum of len(message.content) over all messages. Characters, not tokens,
    # is a documented proxy (PRD-010 Section 4, Out of Scope). Consumed by
    # STORY-008's context-limit refusal.
    CONTEXT_MAX_CHARACTERS: int = 200_000

    # Size of the dedicated pipeline executor thread pool, off the shared
    # anyio/default-executor pools. Consumed by STORY-006.
    PIPELINE_MAX_WORKERS: int = 32

    # Pattern policy (PRD-011). pattern_config.load() reads PATTERNS_FILE,
    # PATTERN_PROFILE_DEFAULT and PATTERNS_ALLOW_REGEX at startup, in both
    # lifespans (STORY-007). PATTERN_MAX_SCAN_CHARACTERS, and the request-path
    # read of PATTERN_PROFILE_DEFAULT, wait for STORY-008 -- each field names
    # the story that becomes its consumer.

    # Path to the YAML file of pattern lists and profiles. Empty means the
    # built-in policy and no file is read at all -- the RBAC_ROLES_FILE shape
    # (app/services/authz.py). A file replaces the built-in policy wholesale;
    # it is not merged into it. Consumed by STORY-005's pattern_config.load().
    PATTERNS_FILE: str = ""

    # Path to the YAML provider registry (PRD-020 Section 4). Empty means the
    # implicit legacy `openrouter` provider and no file is read at all -- the
    # PATTERNS_FILE shape. Settings never opens it; provider_registry.load()
    # does (STORY-003).
    PROVIDERS_FILE: str = ""

    # PRD-022 Section 9.3: path to the YAML of fallback chains. Empty means no
    # chains: every request has the single-candidate chain of PRD-020/021 and no
    # file is read. Needs PROVIDERS_FILE (chains resolve ids through the
    # registry, D5). Settings never opens it; chain_config.load() does.
    PROVIDER_CHAINS_FILE: str = ""
    # PRD-022 9.3: most candidates in one chain, primary included (1..5).
    PROVIDER_CHAIN_MAX_CANDIDATES: int = 3
    # PRD-022 9.3: wall-clock budget across a request's attempts. None means
    # the primary provider's `timeout_seconds`.
    PROVIDER_CHAIN_DEADLINE_SECONDS: Optional[float] = None
    # PRD-022 9.3: a further attempt starts only with at least this much of the
    # chain deadline left; must be below the deadline.
    PROVIDER_MIN_ATTEMPT_SECONDS: float = 5.0

    # The profile any call site that passes none gets -- /query and the chat
    # UI (PRD-011 Section 6.6, D2).
    #
    # Whether it names a profile the policy actually defines is NOT checked
    # here, and deliberately so: that is a cross-check between this setting and
    # the patterns file, and the file is not read when Settings is constructed.
    # pattern_config.load() owns it (STORY-006), and raises PatternConfigError
    # naming the setting, the missing profile and the profiles that do exist.
    # The only check below is that the value is not empty. Read by STORY-008's
    # run_conversation.
    PATTERN_PROFILE_DEFAULT: str = "chat"

    # Whether `match: regex` lists are permitted at all. Off by default is the
    # first of PRD-011 Section 9.2 T4's four ReDoS layers -- enabling regex is
    # meant to be a deliberate act, not a default anyone inherits. Enforced by
    # STORY-005's loader, which refuses a regex list outright while this is
    # false.
    PATTERNS_ALLOW_REGEX: bool = False

    # Per-message ceiling on the characters any one pattern scan runs over. A
    # longer message is truncated for matching only -- never for the upstream
    # call -- and the pipeline warns with the two lengths, never the content.
    # Consumed by STORY-008's inspect().
    PATTERN_MAX_SCAN_CHARACTERS: int = 1_000_000

    # PII for code (PRD-012). The `code` profile's PII policy is built from
    # these six. The four PII_* settings above keep their meaning and apply to
    # `chat` only; PII_REDACTION_ENABLED stays the master switch for every
    # policy. Nothing reads these yet -- each field names the story that
    # becomes its consumer.

    # Presidio entity types detected under `code`. Pattern recognizers only
    # (D7): with no NER type in the list (pii_redactor._NER_ENTITY_TYPES:
    # PERSON, LOCATION, ORGANIZATION, NRP, DATE_TIME), the tokenizer-only
    # analyzer is used. PERSON stays out by STORY-003's rule R4 -- it needs
    # en_core_web_lg, which is 7x over the latency budget. Consumed by STORY-006
    # (analyzer choice) and STORY-007 (the `code` policy).
    PII_ENTITIES_CODE: str = "EMAIL_ADDRESS,PHONE_NUMBER,CREDIT_CARD,US_SSN,IBAN_CODE"

    # Minimum Presidio confidence to mask an entity under `code` (D6). 0.40 is
    # STORY-003's rule R1: the highest candidate that still finds every prose
    # file's entities and every required probe. Consumed by STORY-007.
    PII_SCORE_THRESHOLD_CODE: float = 0.40

    # Analyzable characters per request under `code` (D4); over it, the request
    # is refused, fail closed. 200,000 is STORY-003's rule R3, which holds only
    # with STORY-008's line-aligned 20,000-character chunks. Consumed by
    # STORY-007 (the policy) and STORY-010 (the refusal arm).
    PII_MAX_CHARACTERS_CODE: int = 200_000

    # Redact the model's response under `code` (D1). Off: the reader of a coding
    # agent's output is the file system, and a placeholder in a response becomes
    # a placeholder in a file. Consumed by STORY-007.
    PII_CODE_REDACT_OUTPUT: bool = False

    # Redact `system` turns under `code` (D3). Off: it is the client's own
    # prompt, and the largest fixed cost per request. Consumed by STORY-007.
    PII_CODE_REDACT_SYSTEM: bool = False

    # Skip fenced code blocks under `code` (D2); prose around them, and inline
    # backtick spans, are still analyzed. Consumed by STORY-007.
    PII_CODE_SKIP_CODE_BLOCKS: bool = True

    # Usage limits and break-glass (PRD-013). Defaults and startup validation
    # land now; no production code reads these yet -- each field names the
    # story that becomes its consumer. The defaults are provisional (PRD-013
    # Section 9.3, Assumptions): chosen so that no ordinary chat or script use
    # reaches them, and so that a deployment is bounded from its first boot.

    # Master switch for the usage gate and the token charge. Independent of
    # RBAC_ENABLED, which does not turn limits off (Section 6.6); false writes
    # and reads no counter. Consumed by STORY-011 (gate) and STORY-012 (charge).
    USAGE_LIMITS_ENABLED: bool = True

    # Tokens per user per UTC day, by role: `role=value` pairs with a required
    # `*` entry, each value an integer >= 1 or `unlimited`. Read through
    # usage_daily_token_budget_map. Consumed by STORY-010's limits_for.
    USAGE_DAILY_TOKEN_BUDGET: str = "*=1000000"

    # Authorized attempts per user per minute, by role, in the same shape.
    # Read through usage_requests_per_minute_map. Consumed by STORY-010.
    USAGE_REQUESTS_PER_MINUTE: str = "*=60"

    # Ingresses on which the ADMIN_TOKEN identity may submit to the pipeline:
    # any subset of `query` and `chat`, possibly empty. The default is today's
    # behaviour on both. `v1` is always refused -- the setting can tighten and
    # cannot loosen (D4). Read through break_glass_ingresses. Consumed by
    # STORY-013's step 2b.
    BREAK_GLASS_INGRESSES: str = "query,chat"

    # OpenAI-compatible ingress (PRD-015 Section 9.3). Nothing reads these yet --
    # each field names the story that becomes its consumer. No setting chooses
    # the /v1 profile: it is the literal "code" at the call site (PRD-011 D2).

    # Mount /v1 at all. Off: the routes are not included and /v1/* is 404.
    # Consumed by STORY-009's router mount.
    V1_ENABLED: bool = True

    # Seconds between `: keep-alive` comment lines on a buffered /v1 stream,
    # > 0 and <= 60. Consumed by STORY-013.
    V1_SSE_KEEPALIVE_SECONDS: float = 10.0

    # Real-time streaming (PRD-021 Section 9.3, D2). Read per request:
    # STREAMING_ENABLED (STORY-005, STORY-010), the hold-back bound (STORY-008)
    # and the coalesce interval (STORY-010, `/v1`). Off means today's behaviour.
    STREAMING_ENABLED: bool = False
    STREAM_HOLDBACK_MAX_CHARACTERS: int = 400
    STREAM_COALESCE_MS: int = 50

    # MCP gateway (PRD-023 Section 9.3). Read per request by callers; settings
    # never opens the file (mcp_config.load() does, STORY-007, and owns the
    # "enabled needs a file" check). MCP_ALLOWED_ORIGINS is kept as the raw
    # comma list and read through mcp_allowed_origins.
    MCP_ENABLED: bool = False
    MCP_CONFIG_FILE: str = ""
    MCP_CALL_TIMEOUT_SECONDS: int = 60
    MCP_MAX_REQUEST_BYTES: int = 1048576
    MCP_MAX_RESULT_BYTES: int = 1048576
    MCP_TOOLS_CACHE_SECONDS: int = 60
    MCP_UPSTREAM_SESSION_IDLE_SECONDS: int = 300
    MCP_LINK_WINDOW_SECONDS: int = 300
    MCP_ALLOWED_ORIGINS: str = ""

    # Audit rows for MCP discovery (`tools/list`) requests (PRD-025 Section 9.3,
    # D11). Ignored unless MCP_ENABLED. Consumed by STORY-010.
    MCP_AUDIT_DISCOVERY: bool = False

    # Tool calling on /v1 (PRD-017 Section 4, 9.3). The `/v1` router reads
    # both per request and passes them to the translator (STORY-008); step 7c
    # (STORY-010) will read them too. Per request is the _context_limit_exceeded
    # rule (Section 6.7), so tests flip them with monkeypatch.

    # Off: PRD-015 byte for byte. `tools` is refused as `tools_not_supported`
    # exactly as today; `functions`/`function_call` are refused whatever the
    # flag (D10).
    V1_TOOLS_ENABLED: bool = False

    # Comma list of the models a `tools` request may name, exact match. Empty
    # means no extra restriction: every model the caller may already use, so any
    # model for `admin` (D3, D16). When set, the list applies to every caller,
    # `admin` and RBAC-off included, because it describes a model's capability,
    # not a caller's permission. Each entry must be in MODEL_ALLOWLIST
    # (validated at startup). Read through v1_tool_models_list.
    V1_TOOL_MODELS: str = ""

    # Action policy (PRD-016 Section 9.3). Read by action_config.load() at
    # startup (PRD-016 STORY-006/007/008), and called on every /v1 tool call
    # while V1_TOOLS_ENABLED is on (PRD-017 STORY-010). Each field names the
    # story that became its consumer.

    # Path to the action policy YAML. Empty means the built-in policy and no
    # file is read at all -- the RBAC_ROLES_FILE / PATTERNS_FILE shape. Sections
    # a file provides replace the built-in wholesale, except `rules:`, which
    # merges per rule id (PRD-016 Section 6.6). Parsed through strict_yaml, so a
    # key written twice is a startup error (D13). Consumed by STORY-006/007's
    # action_config.load().
    ACTION_POLICY_FILE: str = ""

    # Ceiling on the characters of a tool call's `arguments` string. A longer
    # one is `tool.malformed` (deny) and is never json.loads()ed (T12). It
    # reaches action_adapters.map_tool_call() as a parameter, because the
    # adapter is pure. Consumed by STORY-006's action_config and STORY-014's
    # action_policy.evaluate().
    ACTION_MAX_ARGUMENT_CHARACTERS: int = 100_000

    # The sqlglot dialect SQL arguments are parsed with; empty is sqlglot's
    # generic dialect. Here it is only a string: whether sqlglot knows the name
    # is checked in action_config.load() by STORY-008, where sqlglot is
    # installed -- the way PATTERN_PROFILE_DEFAULT's membership check lives in
    # pattern_config.load(). Consumed by STORY-008.
    ACTION_SQL_DIALECT: str = ""

    # Audit journal (PRD-018 Section 9.3, D9, D10). Where an audit row is written
    # when the database cannot take it. Created when STORY-009's lifespans open
    # the journal, never at import; 0700 on POSIX (it holds raw prompt previews,
    # T6). Compose mounts a named volume here in STORY-014.
    AUDIT_BUFFER_DIR: str = "./var/audit-buffer"

    # The journal's capacity (64 MiB). An append past it fails closed. The
    # minimum is two reserved entries per pipeline worker (model validator below).
    # Consumed by STORY-009 (open) and STORY-011 (headroom).
    AUDIT_BUFFER_MAX_BYTES: int = 67_108_864

    # Audit completeness (PRD-025 Section 9.3). All off by default (D13).

    # Record a streamed request's row before the first byte is released, and
    # close it when the stream ends (D1). Consumed by STORY-006.
    AUDIT_STREAM_WRITE_AHEAD: bool = False

    # Seconds after which a row still `open` is taken as abandoned and marked
    # incomplete (D5). Minimum 300. Consumed by STORY-005.
    AUDIT_STREAM_STALE_SECONDS: int = 3600

    # Deadline in seconds of one audit write before it goes to the journal (D7).
    # 0 is off; otherwise 1 to 60. 2 is recommended: a call on a silent server
    # fails by itself after about 6 s. Consumed by STORY-009.
    AUDIT_WRITE_DEADLINE_SECONDS: float = 0

    # Readiness (PRD-019 Section 9.3, D3, D5). `DRAIN_FILE`: while this file
    # exists `/ready` answers 503 `draining` (STORY-002 reads it). An absolute
    # path, POSIX or Windows. `READY_DB_TIMEOUT_SECONDS`: the deadline of the one
    # `SELECT 1` behind `/ready`; keep it under the balancer's health timeout (3 s,
    # asserted against the Caddyfile by STORY-005).
    DRAIN_FILE: str = "/tmp/harness-drain"
    READY_DB_TIMEOUT_SECONDS: float = 2.0

    # Semantic duplicate tier (PRD-024 Section 4, D6-D10). Read per request by
    # the pipeline (STORY-008); settings never opens the model directory and
    # never imports the embedder. MODE is "off" | "shadow" | "enforce" (checked
    # by _validate_duplicate_semantic_mode); off is today's behaviour (D10).
    # PROFILES is the raw comma list, read through semantic_profiles; its
    # membership in the pattern policy is checked by pattern_config.load().
    DUPLICATE_SEMANTIC_MODE: str = "off"
    DUPLICATE_SEMANTIC_PROFILES: str = "chat"
    DUPLICATE_SEMANTIC_THRESHOLD: float = 0.98  # PRD-024 STORY-012: raised from STORY-001's 0.95 by the full-corpus eval
    DUPLICATE_SEMANTIC_THRESHOLD_CODE: Optional[float] = None
    DUPLICATE_SEMANTIC_MAX_CANDIDATES: int = 200
    DUPLICATE_SEMANTIC_MIN_WORDS: int = 4
    DUPLICATE_SEMANTIC_MODEL_DIR: str = "models/minilm-l6-v2"

    @field_validator("DATABASE_URL")
    @classmethod
    def _validate_database_url(cls, value: str) -> str:
        """A PostgreSQL URL, or a startup error -- never a file (PRD-007).

        No message quotes more than the scheme or the `sslmode`: the URL holds the
        password (see `_scheme_of`).
        """
        url = value.strip()
        scheme = _scheme_of(url).lower()

        if scheme.startswith(_SQLITE_SCHEME):
            raise ValueError(
                "DATABASE_URL must name a PostgreSQL server, not a file. Replace the "
                f"'sqlite:' URL with '{_DATABASE_URL_EXAMPLE}'. PRD-007 removed "
                "the file fallback deliberately: a local database file is written to "
                "an ephemeral container layer, read by nobody, and backed up by nobody."
            )

        if scheme in _LIBSQL_SCHEMES:
            raise ValueError(
                f"DATABASE_URL must name a PostgreSQL server; {scheme!r} is a libSQL / "
                "Turso endpoint, which this version no longer uses. Copy the data with "
                "scripts/migrate_to_postgres.py (docs/deployment.md), then set "
                f"DATABASE_URL={_DATABASE_URL_EXAMPLE}."
            )

        if scheme not in _POSTGRES_SCHEMES:
            raise ValueError(
                f"Unsupported DATABASE_URL scheme: {scheme!r}. Expected postgresql://. "
                f"Example: DATABASE_URL={_DATABASE_URL_EXAMPLE}."
            )

        try:
            parts = urlsplit(url)
            host, _ = parts.hostname, parts.port
        except ValueError:
            host = None
        if not host or not parts.path.strip("/"):
            raise ValueError(
                "DATABASE_URL must name a host and a database, and any '@', ':', '/' or "
                "'#' in the password must be percent-encoded. "
                f"Example: DATABASE_URL={_DATABASE_URL_EXAMPLE}."
            )

        if not _is_local_database_host(host):
            sslmode = parse_qs(parts.query).get("sslmode", ["(not set)"])[-1]
            if sslmode not in _TLS_SSLMODES:
                raise ValueError(
                    "DATABASE_URL names a remote host, so it must require TLS: add "
                    "sslmode=verify-full (or verify-ca, or require, which encrypts but does "
                    f"not check who answered); sslmode is {sslmode!r}. Only loopback and a "
                    "single-label name such as a compose service may go without. Example: "
                    "DATABASE_URL=postgresql://harness:<password>@db.example.com:5432/harness"
                    "?sslmode=verify-full&sslrootcert=system."
                )
            if not parts.password:
                raise ValueError(
                    "DATABASE_URL names a remote host but carries no password. Put it in the "
                    "URL, percent-encoded. Example: DATABASE_URL="
                    "postgresql://harness:<password>@db.example.com:5432/harness"
                    "?sslmode=verify-full&sslrootcert=system."
                )

        return url

    @field_validator("DB_POOL_MAX_SIZE")
    @classmethod
    def _validate_db_pool_max_size(cls, value: Optional[int]) -> Optional[int]:
        if value is not None and value < 1:
            raise ValueError(
                f"DB_POOL_MAX_SIZE must be at least 1, got {value}. It is the most database "
                "connections one process opens; leave it unset for one per pipeline worker "
                f"plus {_POOL_HEADROOM}. Example: DB_POOL_MAX_SIZE=20."
            )
        return value

    @field_validator("DB_CONNECT_TIMEOUT_SECONDS")
    @classmethod
    def _validate_db_connect_timeout_seconds(cls, value: int) -> int:
        """2 is the driver's own floor: a smaller value would be raised to it silently."""
        if not (2 <= value <= 60):
            raise ValueError(
                f"DB_CONNECT_TIMEOUT_SECONDS must be between 2 and 60, got {value}. It is how "
                "long opening a database connection, or waiting for a free one, may take. "
                "Example: DB_CONNECT_TIMEOUT_SECONDS=5."
            )
        return value

    @field_validator("DB_STATEMENT_TIMEOUT_SECONDS")
    @classmethod
    def _validate_db_statement_timeout_seconds(cls, value: float) -> float:
        """The comparison also rejects NaN. 0 would mean "no limit" to the server."""
        if not (0.1 <= value <= 600):
            raise ValueError(
                f"DB_STATEMENT_TIMEOUT_SECONDS must be between 0.1 and 600, got {value}. It is "
                "how long one database statement may run before it is cancelled; there is no "
                "value for unlimited. Example: DB_STATEMENT_TIMEOUT_SECONDS=5."
            )
        return value

    @field_validator("CHAT_SESSION_LIMIT")
    @classmethod
    def _validate_chat_session_limit(cls, value: int) -> int:
        """At least one session listed, or a startup error (PRD-008).

        A limit of 0 renders an empty rail on a user who has sessions, which is
        a silent lie rather than a small list -- so it fails at startup the way
        a bad DATABASE_URL does, rather than being defaulted away.
        """
        if value < 1:
            raise ValueError(
                f"CHAT_SESSION_LIMIT must be at least 1, got {value}. It is the "
                "number of sessions the rail lists per user; 0 would render an "
                "empty rail for a user who has sessions. To turn transcript "
                "persistence off, set CHAT_HISTORY_ENABLED=false instead."
            )
        return value

    @field_validator("OPENROUTER_TIMEOUT_SECONDS")
    @classmethod
    def _validate_openrouter_timeout_seconds(cls, value: float) -> float:
        """A non-positive timeout would hang forever or fail every call instantly (PRD-010)."""
        if value <= 0:
            raise ValueError(
                f"OPENROUTER_TIMEOUT_SECONDS must be greater than 0, got {value}. "
                "It is the upstream request timeout in seconds."
            )
        return value

    @field_validator("PROVIDER_CHAIN_MAX_CANDIDATES")
    @classmethod
    def _validate_provider_chain_max_candidates(cls, value: int) -> int:
        """A chain holds its primary plus at most four fallbacks (PRD-022 9.3)."""
        if not 1 <= value <= 5:
            raise ValueError(
                f"PROVIDER_CHAIN_MAX_CANDIDATES must be between 1 and 5, got {value}. "
                "It is the most candidates in one chain, the primary included. "
                "Example: PROVIDER_CHAIN_MAX_CANDIDATES=3."
            )
        return value

    @field_validator("PROVIDER_CHAIN_DEADLINE_SECONDS")
    @classmethod
    def _validate_provider_chain_deadline_seconds(cls, value: Optional[float]) -> Optional[float]:
        """Unset means the primary's timeout; a set value must be positive (PRD-022 9.3)."""
        if value is not None and value <= 0:
            raise ValueError(
                f"PROVIDER_CHAIN_DEADLINE_SECONDS must be greater than 0, got {value}. "
                "It is the wall-clock budget in seconds across a request's attempts; "
                "leave it unset to use the primary provider's timeout_seconds. "
                "Example: PROVIDER_CHAIN_DEADLINE_SECONDS=60."
            )
        return value

    @field_validator("PROVIDER_MIN_ATTEMPT_SECONDS")
    @classmethod
    def _validate_provider_min_attempt_seconds(cls, value: float) -> float:
        """A fallback attempt needs a positive minimum budget (PRD-022 9.3)."""
        if value <= 0:
            raise ValueError(
                f"PROVIDER_MIN_ATTEMPT_SECONDS must be greater than 0, got {value}. "
                "It is the least time left in the chain deadline for a further attempt "
                "to start. Example: PROVIDER_MIN_ATTEMPT_SECONDS=5."
            )
        return value

    @field_validator("OPENROUTER_BASE_URL")
    @classmethod
    def _validate_openrouter_base_url(cls, value: str) -> str:
        """`https://`, or `http://` on a loopback host, or a startup error (PRD-015).

        This is PRD-015 Section 9.2 T10's mitigation: every call sends
        OPENROUTER_API_KEY to this URL, so a plaintext or attacker-chosen host
        would hand the key over. Plaintext is allowed only on a loopback host,
        for a local stub upstream.

        Messages quote the scheme and the host, never the whole value, for the
        reason `_scheme_of` gives: a URL may carry credentials. Stripped rather
        than rejected for whitespace, as _validate_database_url is.
        """
        url = value.strip()
        rule = (
            "It must start with https://, or with http:// only when the host is "
            "127.0.0.1, localhost or ::1 (a local stub). "
            "Example: OPENROUTER_BASE_URL=https://openrouter.ai/api/v1 or "
            "OPENROUTER_BASE_URL=http://127.0.0.1:9100/v1."
        )
        if not url:
            raise ValueError(f"OPENROUTER_BASE_URL must not be empty. {rule}")

        scheme = _scheme_of(url).lower()
        try:
            host = urlsplit(url).hostname or ""
        except ValueError:
            host = ""

        if scheme == "https://" and host:
            return url
        if scheme == "http://" and host in _LOOPBACK_HOSTS:
            return url

        if scheme == "http://" and host:
            raise ValueError(
                f"OPENROUTER_BASE_URL may use http:// only on a loopback host, got "
                f"host {host!r}: every call sends OPENROUTER_API_KEY to this URL. {rule}"
            )
        if scheme in ("https://", "http://"):
            raise ValueError(f"OPENROUTER_BASE_URL names no host (scheme {scheme!r}). {rule}")
        raise ValueError(f"Unsupported OPENROUTER_BASE_URL scheme: {scheme!r}. {rule}")

    @field_validator(
        "CONTEXT_MAX_MESSAGES",
        "CONTEXT_MAX_CHARACTERS",
        "PIPELINE_MAX_WORKERS",
        "PATTERN_MAX_SCAN_CHARACTERS",
        "PII_MAX_CHARACTERS_CODE",
        "ACTION_MAX_ARGUMENT_CHARACTERS",
        "DUPLICATE_SEMANTIC_MAX_CANDIDATES",
        "DUPLICATE_SEMANTIC_MIN_WORDS",
    )
    @classmethod
    def _validate_positive_limit(cls, value: int, info) -> int:
        """Each of these bounds a resource that cannot be 0 or negative (PRD-010, PRD-011, PRD-012, PRD-016)."""
        if value < 1:
            description = _POSITIVE_LIMIT_DESCRIPTIONS[info.field_name]
            raise ValueError(
                f"{info.field_name} must be at least 1, got {value}. It is {description}."
            )
        return value

    @field_validator("PATTERN_PROFILE_DEFAULT")
    @classmethod
    def _validate_pattern_profile_default(cls, value: str) -> str:
        """Non-empty, and nothing more -- the membership check is not ours (PRD-011).

        This is the whole of what can be decided at construction time. Whether
        the name matches a profile the policy defines depends on a file that
        pattern_config.load() has not read yet, so that check lives there
        (PRD-011 Section 9.3) and a validator here that went looking for the
        file would either fail every boot or silently skip the check.

        Stripped rather than rejected for whitespace, the way
        _validate_database_url treats a trailing newline in a `.env` value.
        """
        name = value.strip()
        if not name:
            raise ValueError(
                "PATTERN_PROFILE_DEFAULT must name a profile, got an empty value. "
                "It is the profile used by any call site that does not pass one "
                "-- /query and the chat UI. Set it to 'chat' (the built-in "
                "default) or to a profile your PATTERNS_FILE defines."
            )
        return name

    @field_validator("AUDIT_BUFFER_DIR")
    @classmethod
    def _validate_audit_buffer_dir(cls, value: str) -> str:
        """Non-empty and nothing more: the directory is created at journal open (PRD-018 D9)."""
        directory = value.strip()
        if not directory:
            raise ValueError(
                "AUDIT_BUFFER_DIR must name a directory, got an empty value. It is "
                "where the audit journal is written when the database cannot take "
                "a row (PRD-018 D9). Example: AUDIT_BUFFER_DIR=./var/audit-buffer."
            )
        return directory

    @field_validator("DRAIN_FILE")
    @classmethod
    def _validate_drain_file(cls, value: str) -> str:
        """A non-empty absolute path, POSIX or Windows; nothing is created here (PRD-019 D3)."""
        path = value.strip()
        if not path or not (PurePosixPath(path).is_absolute() or PureWindowsPath(path).is_absolute()):
            raise ValueError(
                f"DRAIN_FILE must be a non-empty absolute path, got {value!r}. While "
                "the file exists /ready answers 503 'draining' (PRD-019 D3). "
                "Example: DRAIN_FILE=/tmp/harness-drain."
            )
        return path

    @field_validator("DUPLICATE_SEMANTIC_MODE")
    @classmethod
    def _validate_duplicate_semantic_mode(cls, value: str) -> str:
        """A closed vocabulary; case-sensitive like the other enums here (PRD-024 D10)."""
        if value not in ("off", "shadow", "enforce"):
            raise ValueError(
                f"DUPLICATE_SEMANTIC_MODE must be one of off|shadow|enforce, got {value!r}. "
                "off disables the semantic duplicate tier, shadow records what it would "
                "have held, enforce holds. Example: DUPLICATE_SEMANTIC_MODE=shadow."
            )
        return value

    @field_validator("DUPLICATE_SEMANTIC_THRESHOLD")
    @classmethod
    def _validate_duplicate_semantic_threshold(cls, value: float) -> float:
        """`> 0` and `<= 1`; the comparison also rejects NaN (PRD-024 D6, D7)."""
        if not (0 < value <= 1):
            raise ValueError(
                f"DUPLICATE_SEMANTIC_THRESHOLD must be greater than 0 and at most 1, got {value}. "
                "It is the cosine similarity at or above which two prompts count as "
                "semantic duplicates. Example: DUPLICATE_SEMANTIC_THRESHOLD=0.95."
            )
        return value

    @field_validator("DUPLICATE_SEMANTIC_THRESHOLD_CODE")
    @classmethod
    def _validate_duplicate_semantic_threshold_code(cls, value: Optional[float]) -> Optional[float]:
        """Unset means the base threshold; a set value follows the same range (PRD-024 D7)."""
        if value is not None and not (0 < value <= 1):
            raise ValueError(
                f"DUPLICATE_SEMANTIC_THRESHOLD_CODE must be greater than 0 and at most 1, got {value}. "
                "It overrides DUPLICATE_SEMANTIC_THRESHOLD for the code profile; leave it "
                "unset to use the base threshold. Example: DUPLICATE_SEMANTIC_THRESHOLD_CODE=0.98."
            )
        return value

    @field_validator("READY_DB_TIMEOUT_SECONDS")
    @classmethod
    def _validate_ready_db_timeout_seconds(cls, value: float) -> float:
        """`> 0` and `<= 10`; the comparison also rejects NaN (PRD-019 Section 9.3)."""
        if not (0 < value <= 10):
            raise ValueError(
                f"READY_DB_TIMEOUT_SECONDS must be greater than 0 and at most 10, got {value}. "
                "It is the deadline in seconds of the SELECT 1 behind /ready and must stay "
                "under the balancer's health timeout. Example: READY_DB_TIMEOUT_SECONDS=2.0."
            )
        return value

    @field_validator("AUDIT_STREAM_STALE_SECONDS")
    @classmethod
    def _validate_audit_stream_stale_seconds(cls, value: int) -> int:
        """At least 300, no upper bound (PRD-025 Section 9.3, D5)."""
        if value < 300:
            raise ValueError(
                f"AUDIT_STREAM_STALE_SECONDS must be at least 300, got {value}. "
                "It is the age in seconds after which a stream's open audit row is marked "
                "incomplete; a longer stream reads incomplete until it closes. "
                "Example: AUDIT_STREAM_STALE_SECONDS=3600."
            )
        return value

    @field_validator("AUDIT_WRITE_DEADLINE_SECONDS")
    @classmethod
    def _validate_audit_write_deadline_seconds(cls, value: float) -> float:
        """`0` or in [1, 60]; the comparisons also reject NaN (PRD-025 Section 9.3, D7)."""
        if not (value == 0 or 1 <= value <= 60):
            raise ValueError(
                f"AUDIT_WRITE_DEADLINE_SECONDS must be 0 or between 1 and 60, got {value}. "
                "It is the deadline in seconds of one audit write; 0 turns it off, and 2 is "
                "the recommended value. Example: AUDIT_WRITE_DEADLINE_SECONDS=2."
            )
        return value

    @field_validator("PII_ENTITIES_CODE")
    @classmethod
    def _validate_pii_entities_code(cls, value: str) -> str:
        """At least one entity type, each one Presidio knows (PRD-012).

        Checked against _PRESIDIO_ENTITY_NAMES, not a loaded analyzer: Settings
        is constructed before any model loads, and building an analyzer here
        would put a model load on every import of this module. PERSON and
        LOCATION are accepted -- an operator may opt into NER at NER's cost
        (D7); STORY-006 routes such a list to the full analyzer.

        The value is returned as given. pii_entities_code_list does the
        parsing, as pii_entities_list does for PII_ENTITIES.
        """
        accepted = ", ".join(sorted(_PRESIDIO_ENTITY_NAMES))
        names = _split_comma_list(value)
        if not names:
            raise ValueError(
                f"PII_ENTITIES_CODE must name at least one Presidio entity type, "
                f"got {value!r}. It is the entity list the code profile detects; "
                "to turn PII redaction off, set PII_REDACTION_ENABLED=false "
                f"instead. Accepted names: {accepted}."
            )

        unknown = [name for name in names if name not in _PRESIDIO_ENTITY_NAMES]
        if unknown:
            raise ValueError(
                f"PII_ENTITIES_CODE names unknown Presidio entity type(s) "
                f"{', '.join(unknown)} (in {value!r}). Names are case-sensitive. "
                f"Accepted names: {accepted}."
            )
        return value

    @field_validator("PII_SCORE_THRESHOLD_CODE")
    @classmethod
    def _validate_pii_score_threshold_code(cls, value: float) -> float:
        """A confidence, so within [0, 1], or a startup error (PRD-012).

        Written as `not 0 <= value <= 1` so that NaN, which fails every
        comparison, is rejected too rather than slipping through.
        """
        if not 0 <= value <= 1:
            raise ValueError(
                f"PII_SCORE_THRESHOLD_CODE must be between 0 and 1, got {value}. "
                "It is the minimum Presidio confidence for an entity to be "
                "masked under the code profile."
            )
        return value

    @field_validator("USAGE_DAILY_TOKEN_BUDGET", "USAGE_REQUESTS_PER_MINUTE")
    @classmethod
    def _validate_usage_limit_map(cls, value: str, info) -> str:
        """A well-formed limit map with a `*` entry, or a startup error (PRD-013).

        A mistyped value must stop the boot rather than silently disable a
        limit. The value is returned as given; the *_map properties parse it,
        as pii_entities_code_list does for PII_ENTITIES_CODE.
        """
        _parse_limit_map(info.field_name, value)
        return value

    @field_validator("BREAK_GLASS_INGRESSES")
    @classmethod
    def _validate_break_glass_ingresses(cls, value: str) -> str:
        """A subset of `query` and `chat`, never `v1` (PRD-013 Section 6.8, D4).

        `v1` is checked before unknown names so that `query,v1` is told the
        rule it broke, not merely that a name is unrecognised. Names are
        case-sensitive, as the Ingress literal is.
        """
        accepted = ", ".join(sorted(_BREAK_GLASS_ACCEPTED))
        names = _split_comma_list(value)

        if "v1" in names:
            raise ValueError(
                f"BREAK_GLASS_INGRESSES may not include 'v1' (in {value!r}): ADMIN_TOKEN "
                "is never accepted on /v1, and this setting can only narrow where it "
                f"is accepted. Accepted values: {accepted} (any subset, or empty). "
                "Example: BREAK_GLASS_INGRESSES=query,chat."
            )

        unknown = [name for name in names if name not in _BREAK_GLASS_ACCEPTED]
        if unknown:
            raise ValueError(
                f"BREAK_GLASS_INGRESSES names unknown ingress(es) {', '.join(unknown)} "
                f"(in {value!r}). Names are case-sensitive. Accepted values: "
                f"{accepted} (any subset, or empty)."
            )
        return value

    @field_validator("V1_SSE_KEEPALIVE_SECONDS")
    @classmethod
    def _validate_v1_sse_keepalive_seconds(cls, value: float) -> float:
        """Within (0, 60], or a startup error (PRD-015 Section 9.3).

        0 or less would spin or never fire; above 60 outlasts common proxy idle
        timeouts, which the keep-alive exists to beat. Written as
        `not 0 < value <= 60` so that NaN is rejected too, as
        _validate_pii_score_threshold_code does.
        """
        if not 0 < value <= 60:
            raise ValueError(
                f"V1_SSE_KEEPALIVE_SECONDS must be > 0 and <= 60, got {value}. "
                "It is the interval in seconds between keep-alive lines on a "
                "streamed /v1 response. Example: V1_SSE_KEEPALIVE_SECONDS=10."
            )
        return value

    @field_validator("STREAM_HOLDBACK_MAX_CHARACTERS")
    @classmethod
    def _validate_stream_holdback_max_characters(cls, value: int) -> int:
        """Within [100, 4000], or a startup error (PRD-021 Section 9.3)."""
        if not 100 <= value <= 4000:
            raise ValueError(
                f"STREAM_HOLDBACK_MAX_CHARACTERS must be between 100 and 4000, "
                f"got {value}. It bounds the characters the output gate holds "
                "back before releasing text to a streaming client. "
                "Example: STREAM_HOLDBACK_MAX_CHARACTERS=400."
            )
        return value

    @field_validator("STREAM_COALESCE_MS")
    @classmethod
    def _validate_stream_coalesce_ms(cls, value: int) -> int:
        """Within [0, 500], or a startup error (PRD-021 Section 9.3)."""
        if not 0 <= value <= 500:
            raise ValueError(
                f"STREAM_COALESCE_MS must be between 0 and 500, got {value}. "
                "It is the milliseconds over which small deltas are merged "
                "before they are sent; 0 sends each delta as it arrives. "
                "Example: STREAM_COALESCE_MS=50."
            )
        return value

    @field_validator("MCP_CALL_TIMEOUT_SECONDS")
    @classmethod
    def _validate_mcp_call_timeout_seconds(cls, value: int) -> int:
        """Within [1, 600], or a startup error (PRD-023 Section 9.3)."""
        if not 1 <= value <= 600:
            raise ValueError(
                f"MCP_CALL_TIMEOUT_SECONDS must be between 1 and 600, got {value}. "
                "It is the seconds the gateway waits for an upstream MCP server "
                "to answer one tool call. Example: MCP_CALL_TIMEOUT_SECONDS=60."
            )
        return value

    @field_validator("MCP_MAX_REQUEST_BYTES")
    @classmethod
    def _validate_mcp_max_request_bytes(cls, value: int) -> int:
        """At least 1024, or a startup error (PRD-023 Section 9.3)."""
        if value < 1024:
            raise ValueError(
                f"MCP_MAX_REQUEST_BYTES must be at least 1024, got {value}. "
                "It caps the size in bytes of one request body sent to /mcp. "
                "Example: MCP_MAX_REQUEST_BYTES=1048576."
            )
        return value

    @field_validator("MCP_MAX_RESULT_BYTES")
    @classmethod
    def _validate_mcp_max_result_bytes(cls, value: int) -> int:
        """At least 1024, or a startup error (PRD-023 Section 9.3)."""
        if value < 1024:
            raise ValueError(
                f"MCP_MAX_RESULT_BYTES must be at least 1024, got {value}. "
                "It caps the size in bytes of one upstream tool result the "
                "gateway returns. Example: MCP_MAX_RESULT_BYTES=1048576."
            )
        return value

    @field_validator("MCP_TOOLS_CACHE_SECONDS")
    @classmethod
    def _validate_mcp_tools_cache_seconds(cls, value: int) -> int:
        """Within [0, 86400], or a startup error (PRD-023 Section 9.3)."""
        if not 0 <= value <= 86400:
            raise ValueError(
                f"MCP_TOOLS_CACHE_SECONDS must be between 0 and 86400, got {value}. "
                "It is the seconds an upstream tool list is cached; 0 disables "
                "the cache. Example: MCP_TOOLS_CACHE_SECONDS=60."
            )
        return value

    @field_validator("MCP_UPSTREAM_SESSION_IDLE_SECONDS")
    @classmethod
    def _validate_mcp_upstream_session_idle_seconds(cls, value: int) -> int:
        """At least 10, or a startup error (PRD-023 Section 9.3)."""
        if value < 10:
            raise ValueError(
                f"MCP_UPSTREAM_SESSION_IDLE_SECONDS must be at least 10, got {value}. "
                "It is the idle seconds after which an upstream MCP session is "
                "closed. Example: MCP_UPSTREAM_SESSION_IDLE_SECONDS=300."
            )
        return value

    @field_validator("MCP_LINK_WINDOW_SECONDS")
    @classmethod
    def _validate_mcp_link_window_seconds(cls, value: int) -> int:
        """Within [0, 86400], or a startup error (PRD-023 Section 9.3)."""
        if not 0 <= value <= 86400:
            raise ValueError(
                f"MCP_LINK_WINDOW_SECONDS must be between 0 and 86400, got {value}. "
                "It is the seconds within which a tool call is linked to the "
                "request that preceded it; 0 disables linking. "
                "Example: MCP_LINK_WINDOW_SECONDS=300."
            )
        return value

    @field_validator("MCP_ALLOWED_ORIGINS")
    @classmethod
    def _validate_mcp_allowed_origins(cls, value: str) -> str:
        """Every entry is a bare origin, or a startup error (PRD-023 Section 9.3).

        Entries are normalized to `scheme://host[:port]`: lowercase, no
        trailing slash, no path. A default port (`:80` on http, `:443` on
        https) is dropped, because a browser serializes `Origin` without it
        and an entry that kept it could never match. Returns the raw string;
        `mcp_allowed_origins` returns the normalized, de-duplicated tuple."""
        for entry in _split_comma_list(value):
            _normalize_mcp_origin(entry)
        return value

    @model_validator(mode="after")
    def _validate_openrouter_api_key_required(self) -> "Settings":
        """OPENROUTER_API_KEY is required without a registry file (PRD-020 Section 9.3, D1).

        Both fields are needed, so this is a model validator. Emptiness is plain
        truthiness, the test the client uses. The message names settings only,
        never a value.
        """
        if not self.PROVIDERS_FILE and not self.OPENROUTER_API_KEY:
            raise ValueError(
                "OPENROUTER_API_KEY is required when PROVIDERS_FILE is empty: "
                "without a registry file the harness calls OpenRouter with it. "
                "Set it, or set PROVIDERS_FILE to a registry that does not use "
                "OpenRouter (PRD-020 D1). Example: OPENROUTER_API_KEY=your-key-here."
            )
        return self

    @model_validator(mode="after")
    def _validate_providers_file_vs_v1_tool_models(self) -> "Settings":
        """V1_TOOL_MODELS must be empty in file mode (PRD-020 Section 9.3, D6).

        Capabilities live in the registry (`models[].capabilities.tools`).
        Defined before _validate_v1_tool_models so this message wins when both
        apply. v1_tool_models_list is used so blank values still pass. The
        message names settings only, not the path or the entries.
        """
        if self.PROVIDERS_FILE and self.v1_tool_models_list:
            raise ValueError(
                "V1_TOOL_MODELS must be empty when PROVIDERS_FILE is set: tool "
                "capability now lives in the registry (models[].capabilities.tools) "
                "(PRD-020 D6). Empty V1_TOOL_MODELS. Example: V1_TOOL_MODELS="
            )
        return self

    @model_validator(mode="after")
    def _validate_provider_chains(self) -> "Settings":
        """Chains need the registry, and the minimum attempt must fit the deadline (PRD-022 9.3, D5).

        The message names settings only, never the path. The effective deadline
        when PROVIDER_CHAIN_DEADLINE_SECONDS is unset is the primary's
        `timeout_seconds`, which only the registry knows: chain_config checks it.
        """
        if self.PROVIDER_CHAINS_FILE and not self.PROVIDERS_FILE:
            raise ValueError(
                "PROVIDER_CHAINS_FILE requires PROVIDERS_FILE: a chain names catalogued "
                "models, and only the registry file catalogues them (PRD-022 D5). Set "
                "PROVIDERS_FILE, or empty PROVIDER_CHAINS_FILE."
            )
        deadline = self.PROVIDER_CHAIN_DEADLINE_SECONDS
        if deadline is not None and self.PROVIDER_MIN_ATTEMPT_SECONDS >= deadline:
            raise ValueError(
                f"PROVIDER_MIN_ATTEMPT_SECONDS ({self.PROVIDER_MIN_ATTEMPT_SECONDS}) must be "
                f"less than PROVIDER_CHAIN_DEADLINE_SECONDS ({deadline}): no fallback could "
                "ever start. Lower the first or raise the second (PRD-022 9.3)."
            )
        return self

    @model_validator(mode="after")
    def _validate_v1_tool_models(self) -> "Settings":
        """Every entry in MODEL_ALLOWLIST, or a startup error (PRD-017 Section 9.3, D3, D16).

        Both fields are needed, so this cannot be a field validator, the way
        `_require_token_for_remote_endpoint` is not.

        V1_TOOL_MODELS is a capability list (which models can take `tools`), not
        an authorization list. Empty means no extra restriction. Non-empty, it
        applies to every role, `admin` included, and with RBAC off: because of
        this check, `admin`'s any-model allowance
        (authz.MODEL_ALLOWLIST_WILDCARD_ROLES) does not reach `tools` requests
        once the list is set; to allow another model, list it in both settings.
        The request-time check is STORY-008's. Empty or whitespace-only parses
        to [] and passes. Duplicates are harmless. The value is not rewritten;
        v1_tool_models_list does the parsing.
        """
        allowed = self.model_allowlist_list
        unknown = [m for m in _split_comma_list(self.V1_TOOL_MODELS) if m not in allowed]
        if unknown:
            raise ValueError(
                f"V1_TOOL_MODELS names model(s) not in MODEL_ALLOWLIST: {', '.join(unknown)}. "
                "Each entry must also be listed in MODEL_ALLOWLIST (exact, "
                "case-sensitive match); leave V1_TOOL_MODELS empty for no extra "
                "restriction. Example: V1_TOOL_MODELS=openai/gpt-4o,anthropic/claude-3.5-sonnet."
            )
        return self

    @model_validator(mode="after")
    def _validate_audit_buffer_max_bytes(self) -> "Settings":
        """At least two reserved journal entries per pipeline worker (PRD-018 9.3, D10).

        Both fields are needed, so this is a model validator, the way
        `_validate_v1_tool_models` is.
        """
        minimum = self.PIPELINE_MAX_WORKERS * _JOURNAL_ENTRY_RESERVE_BYTES * 2
        if self.AUDIT_BUFFER_MAX_BYTES < minimum:
            raise ValueError(
                f"AUDIT_BUFFER_MAX_BYTES must be at least {minimum} "
                f"(PIPELINE_MAX_WORKERS={self.PIPELINE_MAX_WORKERS} x {_JOURNAL_ENTRY_RESERVE_BYTES} x 2), "
                f"got {self.AUDIT_BUFFER_MAX_BYTES}. It is the audit journal's capacity in bytes; "
                "each pipeline worker needs a reserved entry plus room to spare, or a paid answer "
                "could be refused for lack of space (PRD-018 D10). Example: AUDIT_BUFFER_MAX_BYTES=67108864."
            )
        return self

    @model_validator(mode="after")
    def _warn_write_ahead_without_streaming(self) -> "Settings":
        """Write-ahead has nothing to act on with streaming off (PRD-025 Section 9.3).

        A warning, not an error: startup continues.
        """
        if self.AUDIT_STREAM_WRITE_AHEAD and not self.STREAMING_ENABLED:
            logger.warning(
                "AUDIT_STREAM_WRITE_AHEAD=true has no effect while STREAMING_ENABLED=false: "
                "no request is streamed, so no row is written ahead."
            )
        return self

    @model_validator(mode="after")
    def _validate_duplicate_semantic_profiles(self) -> "Settings":
        """With the tier on, at least one profile must be named (PRD-024 D6, D10).

        Needs MODE too, so it is a model validator. With mode off an empty
        string is accepted: off reads nothing new. Membership in the pattern
        policy is `pattern_config._check_semantic_profiles`, not ours (the
        policy comes from PATTERNS_FILE and `pattern_config` imports this module).
        """
        if self.DUPLICATE_SEMANTIC_MODE != "off" and not self.semantic_profiles:
            raise ValueError(
                "DUPLICATE_SEMANTIC_PROFILES must name at least one profile when "
                f"DUPLICATE_SEMANTIC_MODE={self.DUPLICATE_SEMANTIC_MODE}, got "
                f"{self.DUPLICATE_SEMANTIC_PROFILES!r}. It is the comma-separated list of "
                "pattern profiles the semantic duplicate tier runs for (PRD-024 D6). "
                "Example: DUPLICATE_SEMANTIC_PROFILES=chat."
            )
        return self

    @property
    def semantic_profiles(self) -> frozenset[str]:
        """The profiles the semantic tier runs for; exact-case names (PRD-024 D6)."""
        return frozenset(_split_comma_list(self.DUPLICATE_SEMANTIC_PROFILES))

    def semantic_threshold(self, profile: str) -> float:
        """The cosine threshold for `profile`: the code override, else the base (PRD-024 D7)."""
        if profile == "code" and self.DUPLICATE_SEMANTIC_THRESHOLD_CODE is not None:
            return self.DUPLICATE_SEMANTIC_THRESHOLD_CODE
        return self.DUPLICATE_SEMANTIC_THRESHOLD

    @property
    def db_pool_max_size(self) -> int:
        """`DB_POOL_MAX_SIZE`, or one connection per pipeline worker plus the headroom.

        A unit of work holds one connection for as long as its statements run, and a
        worker runs one unit at a time, so this many never makes a worker wait.
        """
        if self.DB_POOL_MAX_SIZE is not None:
            return self.DB_POOL_MAX_SIZE
        return self.PIPELINE_MAX_WORKERS + _POOL_HEADROOM

    @property
    def pii_entities_list(self) -> list[str]:
        return [item.strip() for item in self.PII_ENTITIES.split(",") if item.strip()]

    @property
    def pii_entities_code_list(self) -> list[str]:
        return _split_comma_list(self.PII_ENTITIES_CODE)

    @property
    def usage_daily_token_budget_map(self) -> dict[str, Optional[int]]:
        return _parse_limit_map("USAGE_DAILY_TOKEN_BUDGET", self.USAGE_DAILY_TOKEN_BUDGET)

    @property
    def usage_requests_per_minute_map(self) -> dict[str, Optional[int]]:
        return _parse_limit_map("USAGE_REQUESTS_PER_MINUTE", self.USAGE_REQUESTS_PER_MINUTE)

    @property
    def break_glass_ingresses(self) -> frozenset[str]:
        return frozenset(_split_comma_list(self.BREAK_GLASS_INGRESSES))

    @property
    def model_allowlist_list(self) -> list[str]:
        return [item.strip() for item in self.MODEL_ALLOWLIST.split(",") if item.strip()]

    @property
    def v1_tool_models_list(self) -> list[str]:
        return _split_comma_list(self.V1_TOOL_MODELS)

    @property
    def mcp_allowed_origins(self) -> tuple[str, ...]:
        """MCP_ALLOWED_ORIGINS normalized, duplicates dropped, order kept."""
        origins = (_normalize_mcp_origin(e) for e in _split_comma_list(self.MCP_ALLOWED_ORIGINS))
        return tuple(dict.fromkeys(origins))


settings = Settings()
