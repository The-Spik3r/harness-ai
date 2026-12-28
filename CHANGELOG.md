# Changelog

Notable changes per release. Each version links to its PRDs in [`.agents/PRDs/`](.agents/PRDs/) and its GitHub release. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/). Before 1.0, a minor version may change behaviour; every feature added since 0.2 ships off by default unless stated.

Versions 0.2.0 to 0.5.0 were tagged after the fact, on 2026-12-19, at the merge commit of the last PRD in each block. The date given is that merge's date.

## [Unreleased]

## [0.7.0] — 2026-12-27

### Changed — action required
- **Storage moved from libSQL / Turso to PostgreSQL.** `DATABASE_URL` now takes `postgresql://`; the old value stops startup. The compose stacks bring a `postgres` service and need `POSTGRES_PASSWORD`. Copy the data with `scripts/migrate_to_postgres.py`, and set up backups: see [Moving from libSQL / Turso](docs/deployment.md#moving-from-libsql--turso) and [Backup and restore](docs/deployment.md#backup-and-restore). Why, with the benefits and the costs: [Architecture decisions](docs/decisions.md#2-postgresql-replaces-libsql--turso).
- `scripts/migrate_to_turso.py` is gone; the new script also reads its source, a SQLite file.

### Added
- **Audit completeness** ([PRD-025](.agents/PRDs/PRD-025-audit-completeness/PRD.md)): three switches, all off by default, for cases where a request could leave no audit row. See [Turn on audit completeness](docs/deployment.md#turn-on-audit-completeness).
  - `AUDIT_STREAM_WRITE_AHEAD` records a real-time stream before its first content leaves; a stream cut by a crash is later marked `incomplete`, after `AUDIT_STREAM_STALE_SECONDS`.
  - `AUDIT_WRITE_DEADLINE_SECONDS` (2 recommended) journals an audit write held up by a stalled database, and releases the answer.
  - `MCP_AUDIT_DISCOVERY` writes a row for each `tools/list` and resolved `prompts/get`, served by the new `GET /audit/discovery`.
- Always on, with no switch: a failure row when an unexpected error follows the model call, and the hash and length of delivered reasoning, never its text.
- `GET /audit` returns the stream state and filters by `?stream_state=`; the Register marks `OPEN` and `INCOMPLETE` rows; `GET /storage/status` has four new counters.
- `DB_POOL_MAX_SIZE`, `DB_CONNECT_TIMEOUT_SECONDS`, `DB_STATEMENT_TIMEOUT_SECONDS`.
- Failure class `rolled_back` in `GET /storage/status` and the logs: a deadlock or timeout the server undid.
- [Architecture decisions](docs/decisions.md): why each architecture change was made.

### Fixed
- One thread's rollback no longer discards another's audit row that was then reported as saved.
- A slow or silent database no longer freezes the whole process, only the calls that wait for it, and those end after a timeout.

### Known limitations
- With the default settings, four audit gaps stay open until their switch is on. All eleven known gaps, with reasons: [What is still not covered](docs/deployment.md#what-is-still-not-covered).
- Write-ahead adds one durable commit before the first content, about 30 ms median on the one machine measured.
- A stream longer than `AUDIT_STREAM_STALE_SECONDS` reads `incomplete` until it closes.
- Rows written to PostgreSQL are not copied back if you return to 0.6.0. Drain the audit journal before going back: see [Going back to a build without PRD-025](docs/deployment.md#going-back-to-a-build-without-prd-025).
- Not verified: a remote PostgreSQL over TLS, and hours of continuous load.

## [0.6.0] — 2026-12-26

### Added
- **Semantic duplicate detection** ([PRD-024](.agents/PRDs/PRD-024-semantic-duplicates/PRD.md)): an optional in-process embedding tier (ONNX MiniLM, no provider call) that recognises a near-identical rephrasing of a prompt the same user was answered within the window. `DUPLICATE_SEMANTIC_MODE` is `off` (default, nothing loaded), `shadow` (recorded, never held) or `enforce`. A lexical veto (numbers, negations, identifiers) answers different questions that only sound alike. Embeddings are kept no longer than the window and are never served by any API. `scripts/semantic_shadow_report.py` lists would-be holds for labelling before enforcing. See [Semantic matching](docs/features.md#semantic-matching).
- The application version is exposed as `app.__version__` and in the OpenAPI document (`/openapi.json`).
- This changelog.

### Known limitations
- Step 4b meets its p95 ≤ 30 ms target at 0 and 10 candidates (about 8–9 ms) but not at 200 (32.9–36.7 ms). Lower `DUPLICATE_SEMANTIC_MAX_CANDIDATES` if that matters.
- On the 225-pair corpus at the default threshold (0.98): precision 1.00, recall 0.46. No different question was held, and more than half of the rephrasings pass.
- The Docker image grows by about 125 MB for the model.
- Run `shadow` on real traffic before switching to `enforce`.

### Tooling
- Parallel orchestrator: one isolated worktree and libSQL instance per story (#36).

## [0.5.0] — 2026-11-24

### Added
- **Provider registry** ([PRD-020](.agents/PRDs/PRD-020-provider-registry/PRD.md)): with `PROVIDERS_FILE`, each model routes to the provider that lists it (Ollama, vLLM, LM Studio or any OpenAI-compatible cloud), with per-provider trust, BYOK, usage estimates and `max_context_tokens`. Without the file, the legacy single OpenRouter provider is unchanged.
- **Real-time streaming** ([PRD-021](.agents/PRDs/PRD-021-realtime-streaming/PRD.md)): opt-in per role (`stream:realtime`, `reasoning:view`) behind `STREAMING_ENABLED`; each segment redacted before release, tool calls held until decided.
- **Provider fallback and a native Anthropic adapter** ([PRD-022](.agents/PRDs/PRD-022-provider-fallback-and-native-adapters/PRD.md)): ordered fallback chains per model, a per-provider circuit breaker, `type: anthropic` providers, one audit row per attempt and `GET /providers/status`. Off unless `PROVIDER_CHAINS_FILE` is set.
- **MCP gateway and skills** ([PRD-023](.agents/PRDs/PRD-023-mcp-and-skills/PRD.md)): `POST /mcp` in front of configured MCP servers, skills held by role (`skill:<id>`), every `tools/call` decided by the action policy and recorded before it is forwarded. Off unless `MCP_ENABLED`.

### Known limitations
- OpenCode 2.3.2 and Cline CLI 3.0.74 were verified against stub upstreams, not a live model. Of the registry's provider types, only LM Studio was run end to end.

## [0.4.0] — 2026-11-18

### Added
- **OpenAI-compatible endpoint** ([PRD-015](.agents/PRDs/PRD-015-openai-compatible-endpoint/PRD.md)): `POST /v1/chat/completions` and `GET /v1/models` for the OpenAI SDKs, Aider, Continue, OpenCode and Cline, through the same pipeline under the `code` profile.
- **Action policy rules** ([PRD-016](.agents/PRDs/PRD-016-action-policy-rules/PRD.md)): a deny-by-default engine for destructive SQL, shell, filesystem, network egress and secret access, with `ACTION_POLICY_FILE`, the `action_decisions` table, `GET /audit/actions` and an Actions view.
- **Tool calling on `/v1`** ([PRD-017](.agents/PRDs/PRD-017-tool-calling/PRD.md)): every tool call decided by the action policy before the client sees it. Off unless `V1_TOOLS_ENABLED`.
- **Database resilience** ([PRD-018](.agents/PRDs/PRD-018-db-resilience/PRD.md)): retry and circuit breaker on the database path, an audit journal with a drainer, `503` with `Retry-After`, `GET /storage/status` and a Storage page.
- **Multi-instance deployment** ([PRD-019](.agents/PRDs/PRD-019-multi-instance-deployment/PRD.md)): a sticky, health-checked Caddy balancer (`docker-compose.lb.yml`), `GET /ready` and a rolling restart script.

## [0.3.0] — 2026-10-23

### Added
- **Chat sessions** ([PRD-008](.agents/PRDs/PRD-008-chat-sessions/PRD.md)): persisted, per-conversation transcripts. Dark mode and a reports view in the chat UI.
- **Multi-turn context** ([PRD-010](.agents/PRDs/PRD-010-multi-turn-pipeline/PRD.md)): the chat sends its history through the pipeline.
- **Pattern policy** ([PRD-011](.agents/PRDs/PRD-011-pattern-policy/PRD.md)): configurable, per-deployment pattern lists with per-role scope; indirect injection flagged.
- **PII redaction for code** ([PRD-012](.agents/PRDs/PRD-012-pii-for-code/PRD.md)): policy per profile, role and direction; fenced blocks skipped.
- **Audit fields and usage limits** ([PRD-013](.agents/PRDs/PRD-013-audit-and-usage-limits/PRD.md)): per-user token budget and rate limit shared across instances; ingress, token split and conversation key on every audit row.

### Changed
- **Duplicate detection rescoped** ([PRD-009](.agents/PRDs/PRD-009-duplicate-rescoping/PRD.md)) to the same user, the same prompt and the same conversation context; a retry after a failure is no longer held, and two users no longer block each other.
- The test suite runs against an isolated database ([PRD-014](.agents/PRDs/PRD-014-test-suite-db-isolation/PRD.md)).
- The README was split into `docs/`.

## [0.2.0] — 2026-09-03

### Added
- **PII redaction** on input and output ([PRD-003](.agents/PRDs/PRD-003-pii-redaction/PRD.md)).
- **Role-based access control** ([PRD-005](.agents/PRDs/PRD-005-rbac/PRD.md)).
- **Admin console**: audit register, filters and summary ([PRD-006](.agents/PRDs/PRD-006-admin-console/PRD.md)).

### Changed
- **Chat UI redesign** ([PRD-004](.agents/PRDs/PRD-004-chat-ui-redesign/PRD.md)).
- Audit storage moved to **Turso / libSQL** ([PRD-007](.agents/PRDs/PRD-007-turso-migration/PRD.md)).

## [0.1.0] — 2026-07-05

### Added
- The harness MVP ([PRD-001](.agents/PRDs/PRD-001-harness-ia/PRD.md)): `POST /query` with exact-match duplicate detection (24 h), prompt-injection blocking from a pattern list, and full audit logging.
- A Reflex chat UI ([PRD-002](.agents/PRDs/PRD-002-reflex-chat-ui/PRD.md)).

[0.7.0]: https://github.com/The-Spik3r/harness-ai/compare/v0.6.0...v0.7.0
[0.6.0]: https://github.com/The-Spik3r/harness-ai/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/The-Spik3r/harness-ai/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/The-Spik3r/harness-ai/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/The-Spik3r/harness-ai/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/The-Spik3r/harness-ai/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/The-Spik3r/harness-ai/releases/tag/v0.1.0
