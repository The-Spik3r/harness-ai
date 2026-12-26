---
story: STORY-001
prd: PRD-025
slug: spike-driver-and-runtime-facts
title: "Spike: upsert WHERE, racing keyed inserts, generator close, kill mid-stream"
type: NEW_CAPABILITY
complexity: small
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-26
---

# Plan: Spike: driver and runtime facts

## Summary

Research only. Five independent probes measure what PRD-025 assumes about `libsql==0.1.11`, the pinned server, the two streaming adapters and process kill. The only deliverable in the tree is `.agents/spikes/PRD-025-driver-and-runtime.md`. Probe scripts live in the session scratchpad and are quoted briefly in the report. No `app/`, `tests/` or `scripts/` change.

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-001-spike-driver-and-runtime-facts.md`
- PRD sections: §6.4, §6.6, §12 Phase 1, §14 Risk 1, §15 "Not verified" (also §6.3 for the timeout claim)
- Systems touched by probes: own libSQL containers, loopback HTTP servers, one API subprocess

## Design Decisions (orchestrator design points, binding)

- Probes go through `app.db.database`'s own connection wrapper and session, against server A. Each upsert cell (no row / WHERE true / WHERE false) is probed both as a lone statement and inside the transaction shape `_unit_of_work` uses, followed by the `SELECT id` fallback.
- The stall probe uses `docker pause` on `harness-libsql-wt-0` only (always unpaused in a `finally`) to hold thread A's insert, with thread B issuing the same keyed insert; also run the same race without a pause. Record whether B blocks behind A and which lock or client causes it.
- Generator-close and timeout probes use a local slow HTTP server on 127.0.0.1 with a free port, and the real adapters' stream functions; observe the server side (the write fails / the connection closes), not only the client.
- The kill probe runs the real API app in a subprocess with `scripts/stub_openrouter.py`, on Windows; a Linux repeat may use a container only if cheap, otherwise mark it "not verified on Linux" with what differs.
- Probes are independent: run them in parallel where they do not share a server, keep each near a minute. Report path `.agents/spikes/PRD-025-driver-and-runtime.md`; probe scripts quoted briefly, not committed.
- "Tests" in the AC map means the probe that produces the fact.

## Found while planning (the probes must settle these)

- **PRD §6.3 looks partly wrong.** `openai_compatible.py` `stream()` has its own total deadline (`deadline = time.monotonic() + timeout`, checked after each event, PRD-021 D20). `anthropic.py` `_events()` (`:550-582`) has none. Report httpx, adapter and adapter separately.
- A deadline checked only between events never fires if the server sends only SSE comments or `ping`s. That is a probe cell.
- `_Connection` wraps one process-wide client (`database.py:164-213, 469-533`), so two threads' `_session()`s may share one transaction: B's `commit()` could commit A's insert. That is a probe cell.
- If the driver holds the GIL during a stalled call, a `finally` cannot run and `fut.result(timeout=)` (§6.6, STORY-009) cannot work. PRD-018 saw a paused call block 60 s. Measure with a heartbeat thread.
- Legacy registry mode never streams (`provider_registry.py:589-605`); the kill probe needs `PROVIDERS_FILE`.
- On Windows the venv `python.exe` is a launcher with a child interpreter (`tests/e2e/_live.py:72-79`).
- `harness-ai-harness-ai:latest` imports `app.db.database` with libsql 0.1.11 (checked) but has no `anthropic` package, so it cannot run the current API.

## Skills In Use

None (`.agents/skills/` holds only `frontend-design`).

## Patterns to Follow

| Category | Source | What to mirror |
|---|---|---|
| Spike report | `.agents/spikes/PRD-018-driver-failure-surface.md:1-62` | frontmatter `prd/story/feature/date/conclusion`; Conclusion, Setup table, per-question results, repeats |
| Keyed insert | `app/db/database.py:1610, 1651-1766` | `_insert_audit_row` + `_keyed_row_id` |
| Transaction shape | `app/db/database.py:1162-1173, 1178-1313` | `_session()` inside `_unit_of_work` |
| Subprocess app | `tests/e2e/_live.py:74-132, 245-300` | start, `/health` wait, `kill_tree`, `port_closed_within` |
| Realtime config | `tests/e2e/_opencode_realtime.py:36-64` | `registry_yaml`, `roles_json` with `stream:realtime` |

## Files to Change

| File | Action | Purpose |
|---|---|---|
| `.agents/spikes/PRD-025-driver-and-runtime.md` | CREATE | facts, verdicts, p50/p95 |

## Tasks

Common setup: scripts under the scratchpad; run with WT_PYTHON, `PYTHONPATH=WT_DIR`, `PYTHONUTF8=1`, `DATABASE_URL=http://127.0.0.1:8100`, empty `TURSO_AUTH_TOKEN`, a dummy `ADMIN_TOKEN` and `OPENROUTER_API_KEY`. Assert the URL ends in `:8100` before any write. Tasks 1, 2 and 5 share server A: run them one after another (5 last), and task 3 (and the writing of 1) alongside. Task 4 uses server B if run at the same time as a server A probe (say so in the report), else A.

### Task 1: Upsert matrix
- **Setup**: `init_db()`, then `ALTER TABLE audit_logs ADD COLUMN stream_state TEXT`. In the probe process set `db._ON_WRITE_ID_CONFLICT = " ON CONFLICT(write_id) DO UPDATE SET stream_state='closed', success=excluded.success, response_preview=excluded.response_preview WHERE audit_logs.stream_state IN ('open','incomplete') RETURNING id"`, so `db._insert_audit_row` sends the app's real 52-column statement.
- **Cells**: no row; existing `open`; existing `incomplete`; existing `closed` (WHERE false); a legacy NULL state as a bonus. Seed, set the state by `UPDATE`, commit, then send the same `write_id` with a different `success`/preview.
- **Shapes**: (a) lone: `conn = db.get_connection()`, `execute`, `fetchone`, `commit`, no SELECT; (b) `db._unit_of_work("probe", db.StatementKind.IDEMPOTENT, lambda c: db._insert_audit_row(c, entry))`, plus one run that captures the raw `RETURNING` before the `SELECT id` fallback.
- **Record per cell**: `RETURNING` value, any error text, `rowcount`, row count, row contents from a fresh process. State in the report that the driver opens an implicit transaction for DML (PRD-018 Q1), so "outside a transaction" means a single statement plus commit (record `conn._client.in_transaction`).
- **If it misbehaves**: probe the Risk 1 fallback (`UPDATE … WHERE write_id=? AND stream_state IN (…)`, then keyed insert, one unit) and name it.
- **Validate**: all cells in both shapes have a recorded row.

### Task 2: Racing keyed inserts
- **Variants** (3 repeats each; A and B use the same `AuditLog` with one `write_id`, via `db.insert_audit_log`, DO NOTHING as today; repeat the paused one with task 1's upsert):
  1. no pause, both released by a `Barrier`;
  2. A held open without a pause: A's `fn` inside `_unit_of_work` inserts, then waits on an `Event` before commit; B calls `insert_audit_log`. Does B return before A commits, and does a fresh process then see A's row?
  3. pause: `docker pause harness-libsql-wt-0`, start A, then B, hold about 8 s, unpause.
  4. control for 2: B in a separate process (its own client), to tell the server's writer lock from the shared client.
- **Safety**: `try/finally: docker unpause`, and before pausing start a detached watchdog process that unpauses after 30 s (it works even if the interpreter is frozen). Verify `docker inspect -f '{{.State.Paused}}'` is `false` at the end.
- **Record**: heartbeat ticks (100 ms) during the stall; `sys._current_frames()` for A and B (which line: `_client_lock`, `execute`, `commit`); `db._client_lock.locked()`; idle time of the client before A (≥5 s adds the `SELECT 1` probe under the lock, `:209-210`: run once each side); A/B results, exceptions, durations; `retry` log lines and `storage_status()` counters so a retried driver error is not hidden; final row count.
- **Validate**: each variant states row count, driver errors, whether B waited, and why.

### Task 3: Generator close and timeout (no database)
- **Server**: `ThreadingHTTPServer` on `127.0.0.1:0`, SSE, one frame every 0.3 s for up to 10 s, OpenAI chunk shape on `/chat/completions` and Anthropic event shape on `/v1/messages`. After each frame `select` + `recv` on the socket; log the time of `b""` (FIN) or of a failing write.
- **Client**: build `Provider` / `CatalogModel` / `UpstreamRequest` by hand (`provider_registry.py:96-145`, `upstream/types.py:141-156`; Anthropic needs `request.model` with `default_max_tokens`). Call `OpenAICompatibleAdapter(p).stream(req, "k")` and `AnthropicAdapter(p).stream(req, "k")` with no injected client (the production path).
- **Close cells**: take 2 events, `gen.close()`, then keep the process alive 3 s and keep a reference to `gen`; server sees close within how long. Control: same without `close()` (server keeps writing). Also close after the first event.
- **Timeout cells**, `timeout_seconds=2`, stream of 8 s: raw `httpx.Client` `iter_lines` (the PRD claim); each adapter with data events; each adapter with only `: keepalive` / `ping` after the first event; each adapter with silence after the first event.
- **Validate**: a table of adapter × cell with elapsed time, exception type/`kind`, server-observed close time.

### Task 4: Kill mid-stream
- **Setup** (temp cwd, no `.env`): `stub_openrouter.py --port 0` with a long multi-sentence reply, `stream: {chunk_chars: 8, delay_ms: 300}`; `PROVIDERS_FILE` and `RBAC_ROLES_FILE` per the realtime pattern, `RBAC_ENABLED=true`, `STREAMING_ENABLED=true`, temp `AUDIT_BUFFER_DIR`; `manage_users.py create-user --role user`; `uvicorn app.main:app` on a free port.
- **Run**: `POST /v1/chat/completions` with `stream: true`; on the first chunk with non-empty `delta.content`, kill. 3 runs with `kill_tree` (`taskkill /F /T`), 3 with `proc.kill()` alone. Boot once per run (slow; this probe may pass a minute).
- **Record**: chunk-to-kill and kill-to-port-closed times, whether the child interpreter survived `proc.kill()` and for how long, the client's exception, content received, and the `audit_logs` row count for the user after (expected 0: H1 confirmed).
- **Linux**: the local image lacks `anthropic`; do not rebuild. Mark "not verified on Linux" and state the differences: `SIGKILL` vs `TerminateProcess`, no launcher child, `killpg` with `start_new_session` (`_live.py:124`), port reuse.
- **Validate**: verdict on reliability with the recommended kill call for STORY-013.

### Task 5: `insert_audit_log` latency
- 20 warm-up, then 200 sequential keyed inserts with `perf_counter`; p50/p95/max, 3 repeats. Primary (in-network): `MSYS_NO_PATHCONV=1 docker run --rm -v "<WT>/app:/work/app:ro" -v "<scratchpad dir>:/probe:ro" -w /tmp -e PYTHONPATH=/work -e DATABASE_URL=http://172.17.0.2:8080 …harness-ai-harness-ai:latest python /probe/latency.py` (re-read the IP with `docker inspect`; default bridge, no network change). Host `127.0.0.1:8100` as comparison. Do not mount the repo root.
- **Validate**: two p50/p95 pairs with N.

### Task 6: Report and cleanup
- Write the report: conclusion; setup (versions, image digest, commit); one section per AC with the short probe excerpt; a "Not verified list" table marking the five STORY-001 facts **confirmed / refuted (fallback) / not verified** (the sixth, pipeline exits, belongs to STORY-007); "Consequences for STORY-004/008/009/013", stating any PRD text to amend (no PRD edit here).
- Cleanup: `DROP TABLE audit_logs` on every server used (the added column must not leak into tests), container unpaused, no child process or probe container left.
- **Validate**: `git -C <WT> status --short` shows only the report plus this story's plan, story and index files.

## End-to-End Tests

- [ ] Task 4 is the end-to-end run (real app, real route, stub upstream).

## Validation

```bash
"$WT_PYTHON" -c "from app.main import app; print('OK')"
docker inspect -f '{{.State.Paused}} {{.State.Running}}' harness-libsql-wt-0   # false true
git status --short
```

No pytest run is needed: no code or test file changes.

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Probe that proves it |
|---|---|---|
| AC1 upsert `WHERE` true/false/no conflict, in and out of a transaction | 1 | matrix cells × shapes |
| AC2 racing keyed inserts: rows, errors, waiting | 2 | variants 1-4 |
| AC3 `.close()` releases HTTP; timeout vs long stream | 3 | close and timeout cells, server-side log |
| AC4 kill after first chunk, Windows and Linux differences | 4 | six kill runs |
| AC5 report verdicts and p50/p95 | 5, 6 | the report |
