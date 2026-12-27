# Testing & troubleshooting

Running the test suite against a local PostgreSQL, reading the `storage diagnostics` verdicts, and resolving the errors you are most likely to hit.

← Back to the [README](../README.md).

---

## Running Tests

The PII tests load the real `en_core_web_lg` model, so run the `spacy download` step from [Quickstart — Local](../README.md#quickstart--local) first — otherwise the first test run spends several minutes downloading it. The in-container run needs nothing extra (the image already has it).

The suite needs a PostgreSQL server. Use a throwaway one: **the tests drop every table of the database they are given**, so they refuse one whose name does not contain `test`.

```bash
docker run -d --name harness-pg-test -p 5433:5432 -e POSTGRES_PASSWORD=harness -e POSTGRES_DB=harness_test \
  postgres:17.11@sha256:ff87138949ad9a46f32ff23bd6852b52ce024a13dffe9b4087be98292cdd3b4f -c fsync=off
```

`fsync=off` is only for this server: losing test data in a power cut costs nothing. The tests default to `postgresql://postgres:harness@127.0.0.1:5433/harness_test`; set `HARNESS_TEST_DATABASE_URL` to point them somewhere else (`tests/conftest.py`). Two pytest processes at once need a database each (`docker exec harness-pg-test createdb -U postgres harness_test2`).

Locally:

```bash
pytest tests/ -v                         # everything (the default); needs the PostgreSQL server
pytest tests/ -m "not db" -v             # the tests that never touch storage; no Docker needed
pytest tests/ -m db -v                   # only the storage tests
pytest tests/ --collect-only -q -m db    # list what counts as a db test
```

Several kinds of test are opt-in and skipped by default, each behind its own flag (`tests/conftest.py`):

```bash
pytest tests/e2e -m e2e --run-e2e -v                                   # live client E2E against a subprocess harness and a stub upstream
pytest tests/test_db_resilience_chaos.py -m chaos --run-chaos -v -s    # PRD-018 chaos: restarts the test server
HARNESS_E2E_DOCKER=1 python -m pytest tests/e2e/test_lb_docker.py -m e2e --run-e2e -v -s   # PRD-019 two-instance Docker E2E
pytest tests/e2e/test_local_model.py -m e2e --run-e2e -v                   # PRD-020 real local OpenAI-compatible server
pytest tests/test_semantic_eval.py -m semantic_eval -s                     # PRD-024 semantic evaluation (or --run-semantic-eval); needs the model
```

The semantic evaluation (PRD-024) scores the 225-pair corpus with the real model, so it needs `python scripts/fetch_semantic_model.py` first; it is skipped by default and asserts 0 hard negatives held and precision >= 0.99 at the shipped threshold.

The local-model run (PRD-020) drives a real harness subprocess in file mode against a server you start yourself. `HARNESS_E2E_LOCAL_BASE_URL` (default `http://localhost:1235/v1`) and `HARNESS_E2E_LOCAL_MODEL` (default `google/gemma-4-e4b`) point it at LM Studio, Ollama, vLLM or any other OpenAI-compatible server. Like the other E2E modules it needs `HARNESS_E2E_DATABASE_URL` (a loopback PostgreSQL, see the recipe at the top of the module). It is skipped, never failed, when no server answers at the base URL or the server does not list the model, and the skip reason says which. See [Providers](features.md#providers).

The last one needs Docker. It builds the image, brings up the two-instance stack as project `harness-lb-e2e` (`tests/e2e/docker/compose.lb-e2e.yml`) and checks stickiness, failover and a rolling restart; it takes about 6 minutes with a cached image and about 13 cold, and is not part of CI. See [Multiple instances](deployment.md#multiple-instances).

The chaos tests restart and pause the test server's container (`harness-pg-test`, or `HARNESS_TEST_PG_CONTAINER`) to check the retry, breaker and journal against a real fault, so they are never part of the CI run or of a plain `pytest tests/`. They leave the server running.

About two thirds of the suite never touches storage. Those tests are not `db`: they are not reset, and they cannot reach the server at all, so `-m "not db"` is a fast loop that runs with Docker stopped. A test is `db` when it requests a storage fixture (`temp_db`, `database_url`, `uninitialized_db`, `database_url_factory` or `db_connect`, directly or through another fixture), carries `@pytest.mark.db`, or is listed in `_DB_NODEIDS` in `tests/conftest.py`. The marker is applied at collection, so test files do not declare it. With the server down, a full run stops at the first `db` test with a "... is unreachable" message that says how to start it.

**A test failed with "reached storage ... without declaring it".** For example:

```
tests/test_router_extra.py::test_lists_rows reached storage (app/db/database.py:get_connection) without declaring it.
Request temp_db (or database_url / uninitialized_db / database_url_factory / db_connect),
add @pytest.mark.db, or -- for a suite that must not be edited -- add its nodeid to
_DB_NODEIDS in tests/conftest.py.
```

A test that is not `db` tried to open a database connection, and the harness refused before any socket was opened. That is a missing declaration, not a database problem, and it fails the test even if application code catches the error: an `except Exception` cannot catch it, and an access swallowed some other way (or made in a worker thread) fails the test at teardown. Fix it in one of three ways, in this order of preference:

1. Request a storage fixture, usually `temp_db`. This is the right fix for a new test.
2. Add `@pytest.mark.db` when the test reaches storage some other way, for example through the app's lifespan.
3. Add its nodeid, or its module path, to `_DB_NODEIDS` in `tests/conftest.py` when its file must not be edited (the PRD-006 suites that `tests/test_untouched_app.py` pins).

**Reading a `storage diagnostics` section.** Every `db` test that fails in setup, call or teardown gets one in its failure report. A passing test gets none. The last line always starts with `storage verdict: `, so `grep "storage verdict"` over a run's output classifies every failure without a rerun:

```
----------------------------- storage diagnostics -----------------------------
calls: 212 on 2 connections, 1 connect
slowest: execute 6.004 s (connection idle 0.12 s before) -> WaitTimeout
over 4 s: execute 6.004 s
driver errors: 1 x WaitTimeout
storage verdict: likely infrastructure -- execute took 6.00 s and ended in WaitTimeout
```

| Verdict | What it means | What to do |
|---|---|---|
| `likely infrastructure -- <op> took <s> s and ended in <error>` | The server stalled or dropped the connection during this test | Rerun the test alone. If it passes, it was not your change. Quote the verdict line wherever you report the flake |
| `likely infrastructure -- <op> took <s> s (no driver error)` | A call took 4 s or more, but the driver reported no error. The failure is probably a timeout downstream of the stall | The same: rerun it alone |
| `no infrastructure signal (<n> calls, slowest <s> s)` | Storage behaved normally | Treat it as a real failure and debug it |
| `no driver calls recorded` | Nothing was recorded: the test failed before any storage call, or `monkeypatch.undo()` removed the recorder | Judge it from the traceback |

The section shows method names, timings and error labels only, never SQL statements, parameters or credentials.

**Running the `db` tests inside the Docker network.** Docker Desktop's port forwarding stalled now and then with the libSQL server used before ([spike report](../.agents/spikes/PRD-014-docker-network-stalls.md)); it has not been seen with PostgreSQL, but the script that avoids it still works. From Git Bash on Windows or any bash:

```bash
scripts/test-db-in-network.sh                     # build the image, then run every db test
scripts/test-db-in-network.sh --no-build -x -k audit   # reuse the last image; extra args go to pytest
```

It builds the `harness-ai` image and puts `harness-pg-test` on a `harness-test-net` network, which it creates the first time and leaves in place. It then runs `pytest tests/ -m db` in a throwaway container that reaches the server by name, with the same two overrides as the in-container run below. It uses `docker run --network` because `docker compose run` has no `--network`. The server keeps its `127.0.0.1:5433` port, so host-side runs are unaffected. Three things to know about it:

- It tests the code **baked into the image**. After a change, leave out `--no-build`.
- It deselects the six `tests/test_measure_*_latency.py` tests whose scripts refuse any host name but localhost, by design; the host run covers them.
- `docker compose` needs the `.env` from [Quickstart — Docker](../README.md#quickstart--docker) to exist, although the test container never receives it.

The host-side `pytest tests/ -m db` stays supported, with the verdict line to classify a failure.

Inside the Docker container:

```bash
docker-compose run --rm \
  -e HARNESS_TEST_DATABASE_URL=postgresql://postgres:harness@host.docker.internal:5433/harness_test \
  -e DATABASE_URL=postgresql://postgres:harness@host.docker.internal:5433/harness_test \
  harness-ai pytest tests/ -v
```

Both overrides are required, for different reasons. The container inherits its environment from `.env` through `env_file`, so without them these would be the deployment's values rather than test values:

- `HARNESS_TEST_DATABASE_URL` points the test fixtures at a server they can actually reach. Inside a container, `127.0.0.1` is the container's own loopback, not your host — without this the run fails immediately with a connection error.
- `DATABASE_URL` overrides the value `env_file: .env` injects into the container. The test suite's own default is applied with `setdefault`, which cannot override a variable the process already inherited, and one test in `tests/test_db.py` calls `monkeypatch.undo()` — which also reverts the autouse fixture that redirects each test at an isolated database. Everything after that line runs against whatever `DATABASE_URL` the container was started with. **Without this override, an in-container test run can reach the database named in your `.env` — including a production one.** Always pass it.

On Linux, `host.docker.internal` is not resolvable by default; add `--add-host=host.docker.internal:host-gateway` to the command above.

**A known collection error, and when it does *not* apply.** Running `tests/test_pii_badge.py` or `tests/test_success_metadata_footer.py` **on their own** fails at collection with `ModuleNotFoundError: No module named 'chat_ui.chat_ui.models'; 'chat_ui.chat_ui' is not a package`. This is a packaging problem, not a database one, and it does not affect a whole-suite run: collecting the full `tests/` directory imports `chat_ui.chat_ui` as a package first, and both modules then pass. If you need to run either file in isolation, expect this error until the packaging is fixed.

---

## Troubleshooting

**`ModuleNotFoundError: No module named 'fastapi'`**
Run `pip install -r requirements.txt`.

**`OPENROUTER_API_KEY not found` on startup**
Copy `.env.example` to `.env` and fill in a real key, unless `PROVIDERS_FILE` is set and no provider's `key_env` names it.

**`DATABASE_URL must name a PostgreSQL server` at startup**
Your `.env` still names the libSQL / Turso database (or a `sqlite:` file) of an earlier version. Copy its data first: [Moving from libSQL / Turso](deployment.md#moving-from-libsql--turso).

**`DATABASE_URL names a remote host, so it must require TLS` at startup**
Add `sslmode=verify-full&sslrootcert=system` to the URL (with a private CA, `sslrootcert=/path/to/ca.pem`). Only loopback, `host.docker.internal` and a single-label name such as `postgres` may go without.

**`DatabaseUnreachableError: Cannot reach the database at <endpoint>`**
The endpoint is not reachable from this host, and the application refuses to start rather than boot into a broken state. There is deliberately no local-file fallback to degrade to. Check `DATABASE_URL`, network reachability, and — if the endpoint answers but the credential is refused — expect `DatabaseAuthError` instead, which means the user or password in `DATABASE_URL` is wrong rather than the host being down. With the compose stack, check that it matches `POSTGRES_PASSWORD`, and remember that this one only takes effect when the volume is created. The message quotes the driver's own reason at the end.

**Docker container exits immediately**
Check logs with `docker-compose logs harness-ai`. After an upgrade, remember that `docker-compose up` reuses an existing image rather than rebuilding it: rebuild with `docker-compose up -d --build`.

**First startup stalls while downloading several hundred MB**
That is spaCy fetching `en_core_web_lg` because it was never installed — Presidio downloads a missing model on first use rather than failing. Run `python -m spacy download en_core_web_lg` up front (see [Quickstart — Local](../README.md#quickstart--local)) to keep it out of the startup path, or set `PII_REDACTION_ENABLED=false` to skip redaction entirely.

**`[x] No compatible package found for '<model>'` and the process exits during startup**
`PII_NLP_MODEL` names a model spaCy cannot resolve, so the automatic download fails and takes the process down with it. Fix the name, or install that model yourself. Because the model is loaded at startup, this kills the boot rather than the first request. Load failures that are not download failures surface instead as `PiiRedactorError: Failed to load Presidio NLP model '<model>'`.

**Model responses contain `<PERSON>` or `<EMAIL_ADDRESS>` where you expected real text**
That is PII redaction working as designed — the threshold (`PII_SCORE_THRESHOLD`, default `0.35`) deliberately favors over-masking. Raise it, or trim `PII_ENTITIES`, if a specific entity type is too aggressive for your use case. Under the `code` profile the equivalents are `PII_SCORE_THRESHOLD_CODE` and `PII_ENTITIES_CODE`, and the response itself is not masked there (see [PII redaction](features.md#pii-redaction)).

**`RbacNotBootstrappedError: RBAC_ENABLED=true but no active users exist` at startup**
Bootstrap at least one user: `python scripts/manage_users.py create-user --user-id <id> --role admin`. This is required even when `ADMIN_TOKEN` is set — break-glass does not satisfy the bootstrap guard (`app/services/authz.py`'s `check_bootstrap()`). To migrate an existing deployment without bootstrapping immediately, set `RBAC_ENABLED=false`.

**`401 Unauthorized` on `/query`, `/audit`, or `/stats`**
The `Authorization: Bearer <token>` header is missing, doesn't match any active user's token, or matches a deactivated user. Issue a token with `python scripts/manage_users.py create-user --user-id <id> --role <admin|auditor|user>`, or confirm `ADMIN_TOKEN` in `.env` matches exactly (it always works as break-glass).

**`403 Forbidden` on `/query`, `/audit`, or `/stats`**
The credential is valid, but the role lacks the permission that endpoint requires — for example, an `auditor` calling `/query`, or a `user` calling `/stats`. This is different from `401`: authentication succeeded, authorization did not. See the role→permission matrix in the Features table above, or `app/services/authz.py`.

**`"reason": "Usage limit reached"` on `POST /query`, or *You've reached today's usage limit* in the chat**
The user is over one of their [usage limits](features.md#usage-limits). `limit` says which — `requests` clears at the next minute, `tokens` at the next 00:00 UTC, both given in `resets_at`. To raise it for one user, `python scripts/manage_users.py set-limits --user-id <id> --token-budget <N>` (or `--requests-per-minute <N>`), which applies to their next request; to raise it for a role, change `USAGE_DAILY_TOKEN_BUDGET` or `USAGE_REQUESTS_PER_MINUTE` and restart. The admin console's Usage page shows who is near their budget.

**`500` on `POST /query` with `Usage admission failed: …`**
The usage gate could not read its counter in the database, so the request was refused without reaching the model — fail closed by design, like the duplicate check. A storage outage no longer reaches here as a `500`: the gate answers `503` with `Retry-After` and fixed text, and a `500` with this detail now means a cause that is not an outage (a statement the database refused). Check the database as for `DatabaseUnreachableError`; see [What a database outage does](deployment.md#what-a-database-outage-does). Setting `USAGE_LIMITS_ENABLED=false` removes the dependency, and the limits with it.

**`"required_permission": "ingress:break_glass"` when using `ADMIN_TOKEN`**
`BREAK_GLASS_INGRESSES` does not include the ingress you used. Use an admin user's own token from `scripts/manage_users.py` instead, or add `query` or `chat` back to the setting. On `/v1` the same refusal is `403` with `"code": "break_glass_not_permitted"`, and no setting allows the token there: use a user's token.

**`/v1` answers `400` with `"code": "tools_not_supported"`**
The client sent `tools`, an assistant `tool_calls` or a `tool` turn while `V1_TOOLS_ENABLED=false`, or sent the deprecated `functions` / `function_call` (refused either way), or, with tools on, named a model that is not in `V1_TOOL_MODELS`. Continue's `cn` sends its tools in every mode; run it with `--exclude "*"` while tools are off. To use agent modes, turn tool calling on as described in [Tool calling](features.md#tool-calling).

**`/v1` answers `400` `invalid_messages`: "the last message must be a user turn"**
The client ended the conversation with a `system` or `assistant` turn (with tools on, a `tool` turn is also accepted as the last one). Aider does this for model names it recognises: use `--model openai/openai/gpt-4o` (see [Per-client setup](features.md#per-client-setup)).

---
