# Persistence & deployment

Where Harness AI keeps state, what is stored and who can read it, what a database outage does, what multi-instance deployment does and does not yet cover, how to back up and restore, and how to move off libSQL / Turso.

← Back to the [README](../README.md).

---

## Persistence & Deployment

### Where state lives

Every table the harness owns — `audit_logs`, `users`, `chat_sessions`, `chat_messages`, `usage_daily` (one usage counter row per user per UTC day), `action_decisions` and `dedup_embeddings` — lives in one PostgreSQL database, named by `DATABASE_URL`. There is no local-file fallback: a `sqlite:` URL is a startup error rather than a file, deliberately, because a database written to an ephemeral container layer is read by nobody and backed up by nobody. The one other state is the [audit journal](#what-a-database-outage-does): empty while the database is reachable, it holds audit rows only during an outage and lives on a named volume in the compose stack.

**In the compose stacks** the database is the `postgres` service: PostgreSQL 17 pinned by digest, data on the `harness-postgres` volume, no published port, default durability. Set one password in both `POSTGRES_PASSWORD` and `DATABASE_URL`. **You are now the one who backs it up** (below). The two stacks have separate compose projects, so each has a database of its own; to move from one to the other, dump and restore.

**A server of your own** works the same: create a database and a role that owns it, and name both in `DATABASE_URL`, with TLS if it is remote. The application creates and migrates its tables at startup, so the role needs `CREATE` on the schema. Behind a transaction-mode pooler (PgBouncer) it is not tested: the session settings travel as startup `options`, which such poolers may refuse.

**Connections.** Each process opens up to `DB_POOL_MAX_SIZE` connections, 36 at the default 32 pipeline workers. The API and the chat UI run in one process per instance, so two instances need 72 of the server's default 100.

### Backup and restore

The dump is a consistent snapshot and needs no downtime:

```bash
docker compose exec -T postgres pg_dump -U harness -d harness -Fc > harness-$(date +%F).dump
```

Copy it off the host, schedule it, and restore one somewhere before you rely on it. It contains prompts and token hashes: protect it as you protect the database.

```bash
docker compose stop harness-ai                       # -f docker-compose.lb.yml: stop harness-a harness-b
docker compose exec -T postgres dropdb -U harness --force harness
docker compose exec -T postgres createdb -U harness harness
docker compose exec -T postgres pg_restore -U harness -d harness --exit-on-error < harness-2026-12-26.dump
docker compose start harness-ai
```

A dump recovers to the moment it was taken. For less loss than that, use a managed PostgreSQL with point-in-time recovery, or set up WAL archiving; this repository does neither. A new major version of the image cannot read the volume of the old one: dump, recreate the volume, restore.

### What is stored, and who can read it

**This release changed what the harness holds at rest, and that is worth reading before you deploy it.** Until now the durable store held a prompt hash and truncated previews. `chat_messages` holds **the prompt as the user typed it** and **the response as PII redaction released it**. **No raw model output reaches `chat_messages`** — what the model returned before masking never enters a transcript; it survives only where it always has, as the 500-character `audit_logs` preview this release did not touch. The prompt, though, is stored in full and unmasked, and that is a real widening over the previous release rather than a detail.

**Only the author reads a transcript.** Ownership is a required parameter on every session and message function in `app/db/database.py`, re-checked on every read rather than trusted from the client; `chat_messages` carries no `user_id` of its own, so reads and deletes scope through a subselect on `chat_sessions`. A `session_id` belonging to someone else is refused at `POST /query` with a `403`, and returns an empty transcript through every other path — the same answer as a session that does not exist, so the id space cannot be probed. **There is no admin path to a transcript**: `GET /audit` gains a `session_id` and nothing more, and the admin console renders no transcript at all.

**`action_decisions` is a table of its own.** The action policy engine (PRD-016) is called by `/v1` for every tool call while `V1_TOOLS_ENABLED=true` (PRD-017), and the table stays empty with the flag off. One row per tool call is written, allowed calls included: the tool, the decision, the rule, every classification, a hash of the arguments and a preview of up to 500 characters of them. **That preview can hold up to 500 characters of a denied secret read (T10)**; URL userinfo and query values are masked first, everything else is raw, and nothing in the API or the console shows it. The rows link to `audit_logs` by a nullable `audit_id`, the request's row, with no foreign key. No retention exists, as with `audit_logs`.

**`audit_logs` is unchanged.** It still stores the prompt hash and the 500-character raw previews it always did, and it gained exactly one column, `session_id`. Nothing about the audit trail's contents moved in this release. PRD-013 later added eight metadata columns — ingress, message count, the token split, two flags, a conversation key and the usage limit — and no content: no new preview and no new text. See [`GET /audit`](api.md#get-audit-requires-auditreadall-or-auditreadown).

**PRD-025 adds five more `audit_logs` columns and one table.** `stream_state`, `released_at` and `stream_owner` (the process as `host:pid`) describe a real-time stream's row; `reasoning_hash` and `reasoning_chars` prove what reasoning was delivered, without its text. The `mcp_discovery` table holds [discovery rows](#turn-on-audit-completeness): user, role, method, server and skill names, counts, digests and a prompt name, never a description or an instruction. No retention applies to any of it.

**`CHAT_HISTORY_ENABLED=false` is a supported configuration, not a degraded mode.** With it off, no transcript row is written and none is read, the session rail is *absent* rather than empty, and the chat behaves exactly as it did before this release — same image, same code path, no fork to maintain. It is the configuration for a deployment that must not hold prompt text at rest. `POST /query` is unaffected either way: it never wrote a transcript, and with the flag off a supplied `session_id` is still recorded on the audit row as a label. The switch governs the transcript, not the audit column.

**Deleting a chat removes the transcript and leaves the audit record intact.** The session and its messages go together in one transaction. Deleting a chat does not touch `audit_logs`, so the `session_id` on those rows is left pointing at a conversation that no longer exists — deliberately. That is what preserves the evidence of what was asked when a user tidies their list, and the confirmation dialog says so in the user's own words rather than the schema's.

**No retention or expiry exists.** A transcript persists until its owner deletes it. A deployment holding prompt text will eventually want a TTL; there is none today, and `audit_logs` has none either.

### Multiple instances

Two application instances can share one database behind a sticky, health-checked balancer (PRD-019). `docker-compose.yml`, the single-instance stack, is unchanged; `docker-compose.lb.yml` ships the two-instance topology. This section describes what shipped and what is not covered.

**Proven in two ways.** `tests/test_two_instance_smoke.py` starts two application processes against one database and asserts that a chat written through the first is served, in full, by the second. `tests/test_two_instance_balancer.py` puts a real Caddy in front of two instances. An opt-in Docker E2E, `tests/e2e/test_lb_docker.py`, covers stickiness, killing an instance and a rolling restart against the real compose stack (see [Testing](testing.md)); it is not part of CI.

#### Topology

```
client --> lb (caddy 2.11.7, :$PORT) --+--> harness-a (in-container Caddy -> backend :8001) --+
                                       |                                                      +--> shared PostgreSQL
                                       +--> harness-b (in-container Caddy -> backend :8001) --+
```

Start it from the repo root:

```bash
LB_COOKIE_SECRET=$(openssl rand -hex 32) docker compose -f docker-compose.lb.yml up -d
```

- The balancer config is `deploy/lb/Caddyfile`; the Caddy image is pinned by digest in `docker-compose.lb.yml`. The instances publish nothing; the `lb` service publishes `${PORT:-8000}`.
- The file declares `name: harness-ai-lb`, so this stack has its own compose project and its own `harness-postgres` and `harness-audit-buffer` volumes. `docker compose down -v` of one stack therefore cannot destroy the other's database or audit journal; it does destroy its own. [Back up](#backup-and-restore) first, and check that `GET /storage/status` shows `journal.entries == 0`.
- The two instances share that volume: each process locks its own journal file, and a journal left by a killed instance is adopted by its sibling or replacement (PRD-018).
- `LB_COOKIE_SECRET` is required: compose refuses to start without it (Caddy itself would accept an empty value silently). Only the balancer reads it; nothing in `app/` does.
- The Caddyfile names the services `harness-a` and `harness-b`, so `--scale` is not supported.

#### Affinity and failover

The balancer pins a client to an instance with a signed cookie, `harness_lb` (`lb_policy cookie harness_lb`, signed with `LB_COOKIE_SECRET`). The chat UI's websocket and its per-session state live on one instance, so every request of a session must reach the same one.

- The cookie is `Path=/; HttpOnly; SameSite=Lax`. It has **no `Secure` attribute** and it is a **session cookie** (no expiry): it ends when the browser closes. Its value is 64 hex characters. Terminate TLS in front of the balancer (see "TLS and the port" below).
- If the pinned instance dies or becomes unready, another instance answers and the cookie is re-set. The user sees the sign-in gate once, because the session token is per-instance disk state, then the transcript reloads from the database. **The answer that was in flight is lost.**
- Only the cookie policy is tested. IP-hash and round-robin affinity are not supported.

#### Probes

| Path | Meaning | Used by |
|---|---|---|
| `/health` | Liveness. Ignores the drain flag. | The image `HEALTHCHECK` (`Dockerfile`, every 10 s) and compose `service_healthy` |
| `/ready` | Readiness. `503` with `{"status":"not_ready","reason":"draining"}` while the drain file (`DRAIN_FILE`) exists; otherwise `200` with `{"status":"ready","breaker":"closed"}`; `503` with reason `breaker_open` and a `Retry-After` while PRD-018's breaker is open. It never moves the breaker: a `SELECT 1` bounded by `READY_DB_TIMEOUT_SECONDS`, and no call at all while the breaker is not closed. | The balancer's active health check (`health_uri /ready`) |
| `/storage/status` | Storage and journal detail; needs `stats:read`. | Operators; not for the balancer |

The balancer probes every `health_interval 5s` with a `health_timeout 3s` and expects `200`. Passive health uses `fail_duration 30s` and counts connection failures only; an instance answering `503` is handled by the active probe. Keep `READY_DB_TIMEOUT_SECONDS` (default 2.0, at most 10) below the 3 s health timeout.

#### Timeouts

Every hop must be longer than `OPENROUTER_TIMEOUT_SECONDS` + 30 s, so the balancer never cuts a model call before the application gives up on it. With the default of 120 s that is 150 s.

| Hop | Value | Rule |
|---|---|---|
| `response_header_timeout` | `150s` | `OPENROUTER_TIMEOUT_SECONDS` (120) + 30 s |
| `dial_timeout` | `3s` | connecting to an instance |
| `lb_try_duration` | `5s` | how long the balancer waits for a healthy upstream |
| `health_timeout` | `3s` | above `READY_DB_TIMEOUT_SECONDS` |
| `stream_close_delay` | `5m` | keeps websockets open across a config reload |

If you raise `OPENROUTER_TIMEOUT_SECONDS`, raise `response_header_timeout` in `deploy/lb/Caddyfile` with it. **With a third-party balancer** instead of this one: a 150 s read/idle timeout, no response buffering (SSE and websockets must stream), a health check on `/ready` whose timeout is above `READY_DB_TIMEOUT_SECONDS`, and cookie affinity. Only the shipped Caddyfile is tested.

#### What a client sees when the balancer cannot serve

With no healthy instance the balancer answers `503` after about 5 s (`lb_try_duration`) with `Retry-After: 10`, the breaker interval of PRD-018. `/v1/*` gets an OpenAI-shaped error body (`type: api_error`, `code: service_unavailable`); other paths get `{"detail":"Service unavailable"}`. An instance's own `503` (a storage outage, with its own `Retry-After`) passes through untouched. A request that reached an instance is never replayed to another (there is no `retry_match`), because `/query` and `/v1` calls are not idempotent; only connection failures are retried. The balancer does not compress responses and writes no access log, both to stay out of the streaming path.

#### Rolling restart

`scripts/rolling_restart.sh` replaces the instances one at a time without dropping a request the balancer already routed. **Build first**: the script never builds, and `--force-recreate` reuses the existing image, so new code needs an explicit build.

```bash
docker compose -f docker-compose.lb.yml build
scripts/rolling_restart.sh [-f COMPOSE_FILE]... [-p PROJECT]
```

For each instance, in order: check that every other instance answers `/ready` 200; touch the drain file so `/ready` turns 503 and the balancer stops routing new requests there; wait for that 503; sleep the drain window; recreate the instance and wait for `/ready` 200. Nothing starts unless every instance is ready first.

- **Drain window** = `2 * health_interval` + `DRAIN_SECONDS`. The health interval is parsed from `deploy/lb/Caddyfile` (5 s, so 10 s). `DRAIN_SECONDS` defaults to `OPENROUTER_TIMEOUT_SECONDS` + 10, and that timeout is read from your shell environment, else from inside the first instance container (`.env` reaches the containers through `env_file`, not your shell), else 120. Fractions round up.
- Tunables (environment): `POLL_SECONDS` (2), `DRAIN_WAIT_SECONDS` (30, how long `/ready` may take to turn 503), `READY_TIMEOUT_SECONDS` (180, how long a replacement may take to turn 200).
- `-f` may repeat (an overlay on the base file); `-p` names the compose project. Without `-f` the script targets `docker-compose.lb.yml`.
- The audit journal does not block a restart: the volume survives the recreate and the new process adopts what is left (PRD-018).

| Exit | Meaning |
|---|---|
| 0 | done |
| 1 | usage or configuration error |
| 2 | refused: an instance is not ready (also checked before each drain) |
| 3 | the drain never took effect; undone, nothing recreated |
| 4 | a replacement never became ready; the other instance was not touched and still serves |

#### TLS and the port

The image is built with `PORT`, and the in-image routing listens on it. Over plain HTTP the balancer must publish that same `$PORT`, which the compose file does. Behind TLS on 443 the constraint disappears: terminate TLS in front of the balancer. The cookie carries no `Secure` attribute, so do not expose the balancer to browsers over plain HTTP outside a trusted network.

#### Not supported, and not verified

- `REFLEX_REDIS_URL` set: it silently switches Reflex to Redis, which is untested here. Leave it unset.
- `--scale` of the instance services; IP-hash or round-robin affinity.
- Not verified in isolation: websocket pass-through, and `stream_close_delay` across a config reload. The Docker E2E covers stickiness, a killed instance and a rolling restart end to end.

**Security.** `docker compose config` prints the values from `.env`, including `DATABASE_URL` with its password and `ADMIN_TOKEN`: do not paste its output into a ticket or a chat.

### Provider outages

With [fallback chains](features.md#provider-fallback-and-anthropic) configured, an upstream provider outage degrades a request instead of failing it: the next candidate of the chain answers. This is the provider-side counterpart of the database section below; the two do not share state.

- **The breaker is per provider and per process.** Five consecutive eligible failures open it for 10 s (300 s when the provider rejects its own key). With several instances behind the balancer, each learns on its own and each reports its own `GET /providers/status`. There is no setting for the thresholds.
- **Watch it with `GET /providers/status`** (`stats:read`, so the `ADMIN_TOKEN` works). It reads memory only, with no database read and no upstream call, so it answers during a database outage too. Caddy proxies it to the API (`Caddyfile`, `@backend_routes`). The admin console shows the same at `/admin/providers`.
- **When every candidate is down**, clients get a retryable `502` with `Retry-After` (see [the errors table](api.md#post-v1chatcompletions--errors)), not a `5xx` after the full timeout of each provider: a breaker that is open is skipped without a call. `PROVIDER_CHAIN_DEADLINE_SECONDS` bounds the time across attempts.
- **The chains file is read at startup.** Restart (or do a [rolling restart](#multiple-instances)) to change it. An invalid file stops the API and the chat UI.
- **A stream that has started is not retried.** Fallback happens only before the first byte reaches the client.

Deploy checklist: set `PROVIDERS_FILE` and `PROVIDER_CHAINS_FILE`; export each provider's `key_env` (for Anthropic, `ANTHROPIC_API_KEY`) to every instance; start the API and read the startup log for the `allow_lower_trust` WARNINGs; then `curl /providers/status` and check every provider is `closed`.

### Semantic duplicate tier

Optional (PRD-024), off by default. Read [Semantic matching](features.md#semantic-matching) first; this section is what changes when you turn it on.

- **Image.** About +210 MB uncompressed (the Python layer +119 MB, the model +90.9 MB); `docker image inspect` reports +124.6 MB (665,326,415 to 789,907,351 bytes). The model is baked in at `/opt/models/minilm-l6-v2` and `DUPLICATE_SEMANTIC_MODEL_DIR` points there. Nothing is downloaded at runtime.
- **Without Docker.** Run `python scripts/fetch_semantic_model.py`; it fills `models/minilm-l6-v2` (git-ignored), the default of `DUPLICATE_SEMANTIC_MODEL_DIR`.
- **CPU.** One intra-op thread per inference (`app/services/embedder.py`), about 5 ms each. Parallelism comes from the pipeline workers (`PIPELINE_MAX_WORKERS`), not from the model.
- **Boot.** With the mode `shadow` or `enforce`, a model that cannot load or fails its self-test stops the API. With `off` the directory is never read and `onnxruntime` is never imported.
- **Retention.** Embeddings live in `dedup_embeddings` for up to 25 hours, pruned at the same user's next insert and at `init_db()`, and purged when the mode is `off`.
- **Roll out in shadow first.** After a few days, read what it would have held:

```bash
python scripts/semantic_shadow_report.py
python scripts/semantic_shadow_report.py --since 2026-12-01 --until 2026-12-15 --threshold 0.97
python scripts/semantic_shadow_report.py --csv --out report.csv
```

  One line per request that was recorded `shadow` (would have been held) or `vetoed`, with both stored prompt previews (redacted text) and the similarity, for an admin to label. `blocked` and `below` rows are not listed. Raising `--threshold` is exact; lowering it cannot surface rows the tier did not already flag at the threshold that ran. Then decide whether to set `DUPLICATE_SEMANTIC_MODE=enforce`.
- **Latency.** `python scripts/measure_semantic_latency.py` measures step 4b on your host. The figures in the features section are from a Windows development machine, not the Linux container, and miss their 30 ms p95 target at the default 200 candidates.

### What a database outage does

Every `POST /query` makes network round trips to the database. With [usage limits](features.md#usage-limits) on, the default, there are five statements per request — the identity read, the usage gate, the duplicate check, the usage charge and the audit write; with `USAGE_LIMITS_ENABLED=false` there are three. This section says what the harness does when one of them fails (PRD-018). The short version: a blip is ridden out with a retry, a sustained outage is refused fast with a `503` and a `Retry-After`, and the one write that can be postponed, the audit row, goes to a local journal and is drained when the database is back. **No gate ever answers from a cache, the journal or a guess.**

**What is retried.** Every storage call runs as one unit and is retried only when the failure says whether the statement ran. Failures are sorted into five classes in `app/db/database.py` (`_classify()`), from the SQLSTATE and from what was being done. Every unit runs in one transaction, so whatever fails before its `COMMIT` is sent has changed nothing:

| Class | What it is | Was anything applied? | Retried? |
|---|---|---|---|
| `NOT_SENT` | No connection: refused, timed out, or none free within `DB_CONNECT_TIMEOUT_SECONDS` | No | Yes, every call |
| `DEAD_STREAM` | The connection was lost, or the server stopped answering, before the `COMMIT` was sent | No | Yes, every call |
| `ROLLED_BACK` | The server ended the transaction: a deadlock, a serialization failure, the statement timeout, no memory or disk | No | Yes, every call |
| `OUTCOME_UNKNOWN` | The answer to the `COMMIT` was lost | Unknown | Reads and idempotent writes only |
| `STATEMENT` | A constraint, a syntax error, a missing table: the database answered | No, it was refused | Never, and it does not count toward the breaker |

The calls that are not idempotent (`admit_usage`, `charge_usage`, `append_chat_message`, `insert_user`) are not retried on `OUTCOME_UNKNOWN`, because repeating one that actually landed would count it twice. The audit writes are idempotent: each carries a `write_id` minted by the client and is inserted with `ON CONFLICT(write_id) DO NOTHING`, so a replay after an unknown outcome cannot write a second row. The one exception is a stream's closing write, which overwrites its own `open` or `incomplete` row and nothing else. The budget is three attempts, full-jitter backoff of at most 50 ms and then 200 ms, and no new attempt starts once 2 s have passed. These are constants in the code, not settings. The deadline cannot shorten an attempt that is already running (see "What is still not covered").

**The circuit breaker.** Five consecutive operations that end in an infrastructure failure open a breaker, per process. While it is open, every storage call is refused at once, with no round trip, for 10 s; then one probe goes through, and its result closes or reopens it. **An open breaker refuses; it never admits.** Identity, the usage gate and the duplicate check fail closed, as they did before: a database that cannot be read does not turn into an unlimited, unchecked request. There is no cache of identity or of anything a gate reads. The break-glass `ADMIN_TOKEN` resolves without a database read, so it still works during an outage; a user's token cannot, because their identity read fails closed. The usage *charge*, written after the model has answered, fails open: the answer is returned, the failure is logged at `ERROR`, and the audit row keeps the token counts.

**What a client sees.** A request refused because of the database gets the same fixed copy on every ingress. The driver's own text is logged (redacted) and never sent.

| Ingress | A storage outage | Notes |
|---|---|---|
| `POST /query` | `503` with `{"detail": "Storage unavailable"}` when the identity read fails; `503` with `{"detail": "Storage unavailable: the request was not sent to the model."}` when the session check, the usage gate or the duplicate check fails | Always with `Retry-After`. A cause that is not an outage (a `STATEMENT` error) keeps the `500` and its detail |
| `POST /v1/chat/completions` | `503`, `type: api_error`, `code: storage_unavailable`, with `Retry-After` | Retryable: there is no `x-should-retry: false`, so the OpenAI SDKs retry it. Like every `/v1` error it carries `"harness": null` |
| Chat UI | The chat's fixed "internal error" bubble, composer unlocked; sign-in shows a storage notice instead of "invalid token" | Never the driver text. A journaled row shows `audit pending` in the footer |

`Retry-After` is in whole seconds, at least 1: the time to the breaker's next probe, or 1 when the breaker is closed and only the retry budget ran out. A failure after a `/v1` stream has started is one SSE `error` event with no `Retry-After`, since the headers are gone; every gate runs before the stream starts. With [`AUDIT_STREAM_WRITE_AHEAD`](#turn-on-audit-completeness) on, a real-time stream can meet storage after that point: if its row can be neither committed nor journaled before the first release, the client gets the role chunk, a `storage_unavailable` error event and `[DONE]`, with no content. If the closing write can be neither committed nor journaled, the client gets an error event with no `[DONE]` and the row stays `open` until the sweep. The duplicate check's storage failure used to be a plain `500`, asserted by `tests/test_query_router.py::test_duplicate_check_storage_failure_returns_500`; that holds now only for a non-transient cause, and an outage is the `503` above. The fail-closed contract is unchanged: the query never reaches the model, and a check that could not run is never skipped, because that would turn every outage into a window with no duplicate control, a security decision and not a resilience detail.

**The audit journal.** When the audit row of an answer already produced cannot be written, it is appended to a journal file and the answer is released, instead of failing a request the model has already been paid for. This applies to that post-response write and, with write-ahead on, to a real-time stream's two writes: the `open` row before the first release, and its close. A write the request needs *before* it executes anything (the action decisions on `/v1`) never uses the journal: if it cannot be recorded, the request is refused.

- **Where.** `AUDIT_BUFFER_DIR` (default `./var/audit-buffer`; in compose `/var/lib/harness/audit-buffer`, the named volume `harness-audit-buffer`) and `AUDIT_BUFFER_MAX_BYTES` (default 64 MiB; it must be at least `PIPELINE_MAX_WORKERS` × 65536 × 2, 4 MiB at the default, or startup stops and names the setting). See [Configuration](configuration.md).
- **What it holds.** The row exactly as it would have been written, including `prompt_preview` (up to 500 raw characters). The directory is `0700` and the files `0600` on POSIX; contents are never logged. It is **not encrypted or signed**: protect the volume as you protect the database. It is empty in steady state, and a drained file is compacted to zero bytes.
- **Files.** One per process, `audit-journal-<host>-<pid>-<boot uuid>.jsonl`: each append is fsynced, each line carries a sha256, and each file holds an exclusive OS lock while its process lives. At startup an instance adopts any sibling file whose lock is free (its own previous run, or a crashed sibling on a shared volume). Instances that do not share a volume drain only their own.
- **A torn tail** (the last line corrupt, or without its newline: a crash mid-append) is discarded with one `ERROR`. A corrupt line that is *not* the last, or a line whose checksum is valid but that cannot be decoded, holds the whole file back: it is left on disk untouched, not adopted, with one `ERROR`, and counted in `held_back_files`. A drained entry that fails for a reason that is not an outage is held back for the life of the process (`held_back_entries`). Held-back data is never retried by that process; inspect the file before touching it, and do not delete it blindly.
- **Draining.** A daemon thread, started only by the two lifespans (the API's and the chat UI's), writes the entries oldest first, one idempotent transaction each, and only while the breaker is closed; a journaled `closed` entry supersedes a pending `open` one. An instance with no traffic recovers through the breaker's single probe. New writes go straight to the database. The original timestamp is kept.
- **A drained row's `id` is not time order.** The id is assigned when the row is written, so a drained row's `id` is later than rows written after the outage began. **Order by `timestamp`**; `GET /audit` does.
- **A full journal, or one that cannot be written,** fails the request closed with a `503`. Before running a request the harness also checks that the journal has headroom for it (one 64 KiB reserve per pipeline worker); without it the request is refused with `Retry-After: 1` before it reaches the model.
- **What the answer says.** A journaled success is a `200` released with `audit_id: null` and an `audit_ref` (the row's `write_id`); on `/v1` the `X-Harness-Audit-Id` header is replaced by `X-Harness-Audit-Ref` and the `id` reads `chatcmpl-harness-ref-<write_id>`. `audit_ref` is present on every success. If the row could be neither written nor journaled, nothing is released: the answer is a `503` (the chat UI says "The harness could not record this answer.").
- **The duplicate check** consults the journal after the database lookup has succeeded and found nothing, so a conversation whose row is still in the journal is held as a duplicate. A lookup that failed still fails closed.

**Seeing it.** `GET /storage/status` (`stats:read`; the break-glass token works) answers from memory with no database call, so it works with the breaker open: breaker state, journal size and age, and the process's counters. The admin console shows the same at `/admin/storage`. `/health` is unchanged. Counters are per process and reset on restart. See [`GET /storage/status`](api.md#get-storagestatus-requires-statsread).

#### What is still not covered

**With the default settings H1, H2, H4 and H6 are open.** Each closes, or narrows, with a setting from [Turn on audit completeness](#turn-on-audit-completeness). The others are the same whatever you set. The numbers are those of [PRD-025](../.agents/PRDs/PRD-025-audit-completeness/PRD.md), Section 6.1.

| # | Hole | By default | Setting | Reason |
|---|---|---|---|---|
| H1 | The process dies after real-time text left: no row | **Open** | `AUDIT_STREAM_WRITE_AHEAD` closes it | The row is written only when the stream ends |
| H2 | A real-time stream's row can be neither committed nor journaled after the text left | **Open** | `AUDIT_STREAM_WRITE_AHEAD` closes it | The check comes after the release |
| H3 | An unexpected error after the model was called leaves no row | Closed | none | A last-resort failure row is always written |
| H4 | A stalled audit write holds the answer, and a kill during the stall loses the record | **Open**: about 6 s | `AUDIT_WRITE_DEADLINE_SECONDS` closes it for the record | The call fails by itself only at the statement timeout plus 1 s |
| H5 | Released reasoning is not stored | Narrowed | none | A hash and a length are kept; a content store is deferred |
| H6 | `tools/list` and `prompts/get` release a catalogue or instructions with only a log line | **Open** | `MCP_AUDIT_DISCOVERY` closes it | Discovery writes no row |
| H7 | A resend on another instance before the first has drained is answered, not held | Accepted | none | Both requests have rows, so the record is complete |
| H8 | An allowed, forwarded MCP call can keep a `null` outcome | Accepted | none | The outcome update is best effort; the decision row exists |
| H9 | A request refused because storage is unavailable writes no row | Accepted | none | Journaling refusals would turn the journal into a traffic log |
| H10 | A refusal before the pipeline (`/v1` body validation, device header) writes no row | Accepted | none | No identified attempt reached a control; it is logged |
| H11 | A journaled row on a volume that never returns is lost | Accepted | none | The journal is a local file |

- **H1.** With write-ahead on, a killed stream leaves one `open` row, which the sweep later marks `incomplete`. In the kill test (both `/v1` and the chat), 40 of 40 kills left that row; with the setting off they left none.
- **H3.** The row is `success=false` with `error_message` `internal error after the upstream call: <class>`. It carries no tokens, response or PII fields.
- **H4.** With the deadline, the row is journaled when it expires and the answer is released; the database call still ends only by itself. A process killed before the deadline still leaves no record of a buffered request.
- **H7.** The window is the drain lag, because the journal index is local to a process (PRD-018 T4). In a test that paused a local database server, with one instance and 20 journaled rows, the time from recovery to the last drained row was 0.3 to 6.8 s, median 2.1 s, over five recoveries. Most of it is what is left of the breaker's 10 s open period, and it grows with the backlog.
- **H8.** Read a `null` outcome on such a row as "outcome not recorded".
- **H9.** The outage shows in [`GET /storage/status`](api.md#get-storagestatus-requires-statsread) (breaker state, `exhausted`); refused requests are not counted one by one.
- **H11.** An unshared volume of an instance that never comes back, or `docker compose down -v`, which destroys the database too. [Back up](#backup-and-restore) first.

**Limits of what is closed**, each with its reason:

- **A long live stream reads `incomplete` until it closes**, when it passes `AUDIT_STREAM_STALE_SECONDS`: the sweep goes by age and cannot tell a slow stream from a dead process. The close overwrites the mark.
- **An `open` or `incomplete` row can say `reasoning_shown` with no hash**: the hash is written at the close.
- **The discovery digest covers tool names and descriptions, not `inputSchema`.**
- **After a deadline expiry whose journal append also fails**, the request is refused, but the abandoned insert can still land as a success, so a retry can be held as a duplicate.
- **A refused write-ahead spends upstream tokens that are not charged**: the model was already answering.
- **A fault in a step after the success row leaves that row `success=true`**: no second row is added.
- **`[DONE]` follows the write-ahead refusal only**; every other error after a stream has started ends without it.
- **Turning write-ahead off stops the sweep**, so rows that are `open` then stay `open`.

**Outside the audit inventory:**

- **A stall ends after a timeout, not at once.** A server that accepts the connection and then goes silent holds each call for `DB_STATEMENT_TIMEOUT_SECONDS` plus one second (6 s by default), and only the thread that made it: the rest of the process goes on. The breaker then stops it repeating. The 2 s retry deadline does not shorten an attempt in flight.
- **On a Windows host a refused connect takes about 2 s**, so the deadline allows one attempt there. Linux refuses in milliseconds and gets the three.
- **`delete_chat_session` is idempotent**, so if the first attempt's commit landed but its reply was lost, the retry finds nothing and returns "not found": the data is right, and the message may read wrongly for a delete that worked.
- **Four chat UI calls** (reloading the session list, selecting, renaming and deleting a chat) still resolve identity outside the storage handling and fall back to the generic error.
- **The journal is not encrypted or signed** (T6, T7).
- **Provider failover is off unless `PROVIDER_CHAINS_FILE` is set**: without it an upstream outage fails requests (see [Provider outages](#provider-outages)).

#### Turn on audit completeness

Three switches, all off by default, and one age. Set them in the environment, the same on every instance, and restart.

| Setting | Default | Recommended | What it does |
|---|---|---|---|
| `AUDIT_STREAM_WRITE_AHEAD` | `false` | `true` | Records a real-time stream's row before the first byte is released, and closes it when the stream ends. No effect while `STREAMING_ENABLED=false` (a startup warning) |
| `AUDIT_WRITE_DEADLINE_SECONDS` | `0` (off) | `2` | Journals an audit write that has not finished in time. `0`, or `1` to `60` |
| `MCP_AUDIT_DISCOVERY` | `false` | `true` | Writes a row for each `tools/list` and resolved `prompts/get` before replying. Ignored unless `MCP_ENABLED` |
| `AUDIT_STREAM_STALE_SECONDS` | `3600` | above your longest stream | The age at which an `open` row is marked `incomplete`. At least `300` |

Two things have no switch: the reasoning hash and length, and the last-resort failure row.

**What write-ahead costs.** One more durable commit before the first content of a real-time answer, so it follows your disk. Measured on 2026-12-27 on a Windows 11 development box with PostgreSQL 17.11 in Docker Desktop (`fsync=on`), three repetitions each of 50 and 200 runs:

| Measured from | Median cost per request | Added p95 (median of the repetitions) | Budget: p95 of one insert + 2 ms | Result |
|---|---|---|---|---|
| A container in the same Docker network | about 30 ms | 35 to 43 ms | 65 to 68 ms | Within budget, inside the noise |
| The Windows host, over the port forward (50 runs) | about 40 ms | 51 ms | 50 ms | Over by 1 ms, inside the noise |

One insert had a median of about 36 ms there. These figures say nothing about another host; `scripts/measure_write_ahead_latency.py` measures yours.

**What the deadline costs.** A slow write is journaled even though the database is up: the answer carries `audit_id: null`, and the row takes journal space until it drains. An abandoned write keeps a thread and a connection until it ends. It covers the request's audit row and the decision rows written after the model answered, never the MCP decision written before a call is forwarded. An expiry does not count toward the breaker.

**What discovery rows cost.** One insert per `tools/list` or `prompts/get`. It fails closed: when the row cannot be written, the client gets `-32603` and nothing is sent. Discovery rows are never journaled, not usage-limited and have no retention. Read them with [`GET /audit/discovery`](api.md#get-auditdiscovery-requires-auditreadall-or-auditreadown).

**What to watch** in `GET /storage/status`: `stream_rows_opened`, `stream_rows_closed`, `stream_rows_swept` (streams cut, or longer than the stale age), `audit_writes_stalled`, `journal.entries` and `held_back_entries` / `held_back_files`. Counters are per process and reset on restart.

**The sweep** runs at startup and then every 60 s, only while write-ahead is on and the breaker is closed. With several instances:

- Any instance with write-ahead on may sweep any instance's rows, so set the stale age above the longest stream of *any* instance.
- The streams cut when an instance is recreated become `incomplete`.
- A journaled `open` row is visible only once it has drained.

#### Going back to a build without PRD-025

**Drain the journal first, in both cases below.** Every journal line this build writes carries the five new fields, `null` included, even with every switch off. A build without them does not drain such a line: it leaves the whole file on disk and counts it in `held_back_files`.

1. Stop sending new requests and let the streams in flight end.
2. If an instance died and its journal file is still on a shared volume, start an instance on this build once: files are adopted at startup.
3. Ask **each instance directly**, not through the balancer, until `GET /storage/status` shows `journal.entries`, `held_back_entries` and `held_back_files` all `0`. If a held-back figure is not `0`, inspect the file and do not delete it blindly.
4. Only then swap the build.

Which case you are in depends on where the target build stores its data:

- **An earlier build on this PostgreSQL database** (before PRD-025; it also reports version 0.6.0). It ignores the new columns and the `mcp_discovery` table. An `open` row left behind counts as a failed attempt there (`failed_attempts` in `/stats`), and nothing sweeps it.
- **The 0.6.0 release** (tag `v0.6.0`). It stores in libSQL, not PostgreSQL, so it never sees these rows. Follow [Going back](#moving-from-libsql--turso): rows written since the move stay in PostgreSQL, so take a [dump](#backup-and-restore) first.

**What it costs when nothing is wrong.** The retry and breaker code adds about **0.04 ms** (p50, four storage calls per request), which is within noise. What the database itself costs, and how it was measured against the libSQL server it replaced, is in the [evaluation](../.agents/spikes/postgres-evaluation.md). The fault suite behind the behaviour above is `tests/test_db_resilience_*.py`; the opt-in chaos test that restarts a real server is described in [Testing](testing.md).

### Moving from libSQL / Turso

Versions up to 0.6.0 stored in a libSQL or Turso database. This version does not read it: with the old `DATABASE_URL` it stops at startup and says so. `scripts/migrate_to_postgres.py` copies every table.

1. **Stop the old version.** A row written during the copy is not in it. Before you do, check that `GET /storage/status` shows `journal.entries == 0`.
2. In `.env`, point `DATABASE_URL` at the new database and set `POSTGRES_PASSWORD`. Leave `TURSO_AUTH_TOKEN` as it is: the script reads it.
3. Rebuild, start the database alone, and copy:

```bash
docker compose build
docker compose up -d --wait postgres
docker compose run --rm harness-ai python scripts/migrate_to_postgres.py --source libsql://<db>-<org>.turso.io --dry-run
docker compose run --rm harness-ai python scripts/migrate_to_postgres.py --source libsql://<db>-<org>.turso.io
docker compose up -d
```

`--source` also takes `http://host:8080` for a self-hosted libSQL server, or the path of a database file.

- **The source is only read**, and never deleted. Keep it until you no longer want to go back.
- **All or nothing.** The copy is one transaction, and before it commits every row is compared, column by column, with a second read of the source. Any difference or error leaves the destination empty; fix the cause and run it again.
- **A destination with rows is refused**, and there is no `--force`: ids are preserved, and two histories would collide on them. New ids continue after the highest the source ever gave.
- **One value can change.** PostgreSQL text cannot hold a NUL character; it becomes U+FFFD, and the script says how many it replaced.

**Going back.** Check out the previous version, restore the old `DATABASE_URL`, rebuild and start: the old database is as you left it. Rows written to PostgreSQL meanwhile are not in it, and there is no script to carry them back, so decide early. A journal entry written by the old version drains on this one; the reverse is not true of this build's entries, so [drain the journal first](#going-back-to-a-build-without-prd-025).

A deployment still on a pre-0.2 `harness_ai.db` file can be copied the same way, with the file as `--source`.

---
