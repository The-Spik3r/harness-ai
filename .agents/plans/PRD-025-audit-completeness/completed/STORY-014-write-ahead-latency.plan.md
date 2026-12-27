---
story: STORY-014
prd: PRD-025
slug: write-ahead-latency
title: Measure the first-token cost of write-ahead
type: NEW_CAPABILITY
complexity: small
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: Measure the first-token cost of write-ahead

## Summary

A new script, `scripts/measure_write_ahead_latency.py`, drives `run_conversation` with a scripted upstream and a timing sink, with `AUDIT_STREAM_WRITE_AHEAD` off and on interleaved, plus one `insert_audit_log` per iteration, in a database of its own on a server it is explicitly told to use. It prints raw p50/p95, the added p95, the target, a MET/MISSED verdict with its spread, and the host and server facts. Pure helpers are unit tested. No app code changes. The method is `scripts/measure_stream_gate_latency.py`'s (warm-up discarded, `perf_counter`, nearest-rank `_p` at `:69-71`, record and assert no latency).

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-014-write-ahead-latency.md`
- PRD sections used: §6.2, §9.2 T6, §11 *Quality indicators*, OD1
- Systems affected: `scripts/`, `tests/` only

## Design Decisions

Binding design points (orchestrator, verbatim in substance):
1. No real model call and no network beyond the test database: a scripted upstream with a fixed, small delay.
2. On and off runs interleaved in one process, a warm-up discarded, at least 50 runs each; time from request start to the first content chunk at the sink. Also p50/p95 of one `insert_audit_log` on the same connection pool, interleaved in the same loop so all three see the same conditions.
3. The script refuses to run unless DATABASE_URL is a test server it is told to use, and never deletes rows it did not write. The `.env` DATABASE_URL is the user's live database: no fallback to it.
4. Whole run about a minute. Print raw percentiles, the added p95, the target (insert p95 + 2 ms), met/missed, host, server version, whether fsync is on; say how to run against a durable server.
5. A p95 over 50 runs is noisy: report the difference and its spread (e.g. three repetitions); the verdict says when it is inside the noise.
6. The implementer only checks that the script works; the orchestrator takes the final figures, alone on the machine, in a clearly marked place in the report.

How they are met:
- **Server (3).** URL from `--database-url`, else `$HARNESS_TEST_DATABASE_URL`, else exit 2 with a message. `DATABASE_URL` (env or `.env`) is **never** read as the target. Before the first `app.` import, assign (not `setdefault`) `os.environ["DATABASE_URL"]` to an unreachable placeholder `postgresql://nobody@127.0.0.1:1/unset`. On that server: `CREATE DATABASE harness_write_ahead_latency_<hex>`, `DROP DATABASE ... WITH (FORCE)` on exit (`scripts/measure_mcp_latency.py:220-233`). The script runs no `DELETE`, so no row it did not write is at risk. Unlike that script, **no localhost-only rule**: the in-network run names the server by container name (PRD §11). Never print the URL.
- **`.env` isolation.** `app/config.py:260` reads `.env` from cwd (switches, provider files, keys). After import, copy every `Settings.model_fields` value from `Settings(_env_file=None, DATABASE_URL=<own db>)` onto `settings`, then pin what is below. Do this inside `main`, never at import.
- **World.** A temp `PROVIDERS_FILE` with one `openai_compatible` provider (`http://127.0.0.1:9/v1`, `insecure_http: true`) and one model with `capabilities: {streaming: true}`; legacy mode declares no streaming (`provider_registry.py:584-600`). Call `provider_registry.load()`, `reset()` on exit. Shape: `tests/test_query_pipeline_chain_stream.py` `_REGISTRY`. `authz.ROLE_PERMISSIONS = {"user": {PERMISSION_QUERY_SUBMIT, PERMISSION_STREAM_REALTIME}}`, one bench user via `insert_user`.
- **Pinned settings**, all printed: `STREAMING_ENABLED=True`, `USAGE_LIMITS_ENABLED=True` with `USAGE_REQUESTS_PER_MINUTE="*=1000000"` and a large `USAGE_DAILY_TOKEN_BUDGET`, `AUDIT_WRITE_DEADLINE_SECONDS=0`, `DUPLICATE_SEMANTIC_MODE="off"`, `PII_REDACTION_ENABLED=False`. PII off is a choice to report: the analyzer's jitter is common to both arms and much larger than the 2 ms allowance; the write is the same.
- **Upstream (1).** A generator passed as `stream_upstream=` (seam: `query_pipeline.py:816`): `sleep(0.005)`, `TextDelta`, a second `TextDelta`, `Finish("stop")`, `UsageReport`. `call_openrouter=` raises.
- **Request.** `run_conversation(identity, [Message("user", f"measure {uuid4().hex}")], "bench", model, None, ingress="v1", streamed=True, sink=...)`. A unique prompt each time, or the duplicate check blocks it. The sink is the five-method `DeliverySink` (`delivery.py`); `content()` keeps the first `perf_counter()`. The switch is read per call (`query_pipeline.py:1523`), so toggling `settings.AUDIT_STREAM_WRITE_AHEAD` between calls is enough.
- **Validity guard.** Wrap `audit_logger.insert_audit_log` to record each entry's `stream_state`. An on run must record exactly one `open`; an off run none; every run must deliver content and return `QuerySuccessResponse`. Otherwise exit 1 with no report.
- **Insert sample (2).** Keep the warm-up's captured `open` entry; time `database.insert_audit_log(dataclasses.replace(entry, write_id=uuid4().hex, request_id=str(uuid4())))`: same row shape, same pool, keyed as `log_query`'s is (`database.py:1619-1643`).
- **Loop (2, 5).** 3 discarded warm-up iterations, then `--reps` (3) x `--runs` (50) iterations; each does off, on and insert, order rotated by `i % 3`. Percentiles per repetition and pooled.
- **Verdict (5).** Per repetition `added = p95(on) - p95(off)`, `budget = p95(insert) + 2.0`, `margin = added - budget`. Verdict = MET if `median(margins) <= 0`, else MISSED; append `(inside the noise)` when `max(margins) - min(margins) >= abs(median(margins))` (this covers repetitions that disagree). With `--runs < 50`, the line says `NOT A MEASUREMENT (fewer than 50 runs)` instead.
- **Facts (4).** Through a direct `psycopg` connection: `SHOW server_version`, `fsync`, `synchronous_commit`, `full_page_writes`. If `fsync` is not `on`, print `NOT REPRESENTATIVE: fsync=off` beside the verdict. Also `platform.node()`, system/release, Python, and `--host-label` (optional; in a container `node()` is only the container id).

## Skills In Use

none.

## Patterns to Follow

| Category | Source | What to mirror |
|----------|--------|----------------|
| Method, percentile | `scripts/measure_stream_gate_latency.py:69-76,101-115` | `_p`, warm-up, `--runs` |
| Own database, Windows-safe report | `scripts/measure_mcp_latency.py:220-233, _report, main` | ASCII output, `main(argv) -> int` |
| Import-safe bootstrap test | `tests/test_measure_mcp_latency.py:24-76` | restore `DATABASE_URL`, fresh-subprocess import check |
| `db` test registry | `tests/conftest.py:132-159` | add the nodeid to `_DB_NODEIDS` |

## Files to Change

| File | Action | Purpose |
|------|--------|---------|
| `scripts/measure_write_ahead_latency.py` | CREATE | the measurement |
| `tests/test_measure_write_ahead_latency.py` | CREATE | pure helpers, refusal, one short run |
| `tests/conftest.py` | UPDATE | register the short run in `_DB_NODEIDS`, comment citing PRD-025 |
| `.agents/reports/PRD-025-audit-completeness/STORY-014-write-ahead-latency.report.md` | CREATE | with the pending figures section |

## Tasks

### Task 1: The script
- **File**: `scripts/measure_write_ahead_latency.py` — CREATE
- **Implement**: the design above. Pure, DB-free functions: `percentile(values, q)`, `verdict(reps, runs)` (reps = `(off_p95, on_p95, insert_p95)` in ms; returns word, inside_noise, added list, margins), `report(...) -> str`, `target_url(args_url, env) -> str`. CLI: `--database-url`, `--runs` 50, `--reps` 3, `--delay-ms` 5, `--host-label`. Report: raw n/p50/p95/max for off, on, insert, per repetition and pooled; added p95 per repetition, median and min..max; budget; verdict; facts; pinned settings. ASCII only.
- **Docstring**: must say how to run, both ways:
  - host, throwaway durable server (no `-c fsync=off`): `docker run -d --name harness-pg-bench -p 127.0.0.1:<port>:5432 -e POSTGRES_PASSWORD=harness -e POSTGRES_DB=harness_test postgres:17.11@sha256:ff87138949ad9a46f32ff23bd6852b52ce024a13dffe9b4087be98292cdd3b4f`, then `python scripts/measure_write_ahead_latency.py --database-url postgresql://postgres:harness@127.0.0.1:<port>/harness_test`;
  - in-network, as `scripts/test-db-in-network.sh` does: `docker network connect <net> harness-pg-bench`, `docker compose build harness-ai`, `docker run --rm --network <net> <image> python scripts/measure_write_ahead_latency.py --database-url postgresql://postgres:harness@harness-pg-bench:5432/harness_test --host-label <host>` (the Dockerfile's `COPY . .` includes `scripts/`).
- **Validate**: `"$WT_PYTHON" scripts/measure_write_ahead_latency.py --database-url "$HARNESS_TEST_DATABASE_URL"` finishes in about a minute or less and prints `NOT REPRESENTATIVE` (slot servers run `fsync=off`); with neither flag nor env var it exits 2. Do not create other containers; the durable and in-network runs are the orchestrator's.

### Task 2: Tests
- **File**: `tests/test_measure_write_ahead_latency.py` — CREATE; `tests/conftest.py` — UPDATE
- **Implement**: no-DB tests: percentile nearest-rank; verdict MET, MISSED, boundary equality is MET, inside-noise on disagreeing repetitions, `<50` runs; report carries raw figures, host, server version, fsync and the NOT REPRESENTATIVE line, and is ASCII; `target_url` refuses with only `DATABASE_URL` set; importing opens no pool (subprocess). One `db` test: subprocess `--runs 2 --reps 1 --database-url _ENDPOINT` returns 0, prints the three arms, and leaves no `harness_write_ahead_latency_%` database. Assert no latency.
- **Validate**: `pytest -q -p no:cacheprovider tests/test_measure_write_ahead_latency.py tests/test_db_isolation_harness.py tests/test_db_in_network_script.py` (command form in the subagent brief).

### Task 3: Report
- **Implement**: the usual report, plus a section `## Final figures (orchestrator, machine otherwise idle)` holding only `PENDING-ORCHESTRATOR: paste the script's full output here (durable server, fsync=on); verdict: MET | MISSED`. The implementer's own check figures (fsync=off) must not go there, and AC2 stays unchecked until it is filled.

## End-to-End Tests

- [ ] Task 1's validate run: exit 0, three repetitions, verdict line, no leftover database.
- [ ] Run without flag and env var: exit 2, no connection.

## Validation

`"$WT_PYTHON" -c "from app.main import app; print('OK')"`, then Task 2's pytest command. Full suite: GitHub CI.

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Test that proves it |
|----|---------|---------------------|
| AC1 p50/p95 on/off, 50 runs interleaved, plus insert | 1, 2 | short-run subprocess test (shape); Task 1 run (50 x 3) |
| AC2 met/missed with raw numbers and host | 1, 3 | report/verdict tests; final figures: orchestrator |
| AC3 pure helpers pass without a database | 2 | the no-DB tests |

## Risks

- `added p95` may sit inside the noise on Docker Desktop's port forwarding; the verdict says so, and the in-network run reduces it.
- A durable server's figure depends on its disk; the report states host and `fsync`.
- A miss is a finding for OD1, not a reason to change the script or the pipeline.
- A killed run can leave its `harness_write_ahead_latency_<hex>` database behind on the test server.
