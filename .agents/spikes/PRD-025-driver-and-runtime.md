---
prd: PRD-025
story: STORY-001
feature: F1
date: 2026-12-26
conclusion: >
  The upsert WHERE works as hoped. But libsql==0.1.11 holds the GIL during execute, commit, rollback and the first
  execute of a new client, so a stalled call freezes the whole process and `fut.result(timeout=)` (PRD 6.6,
  STORY-009) cannot work. Threads share one transaction through the shared client: one thread's commit() commits, and
  its rollback() discards, another's uncommitted insert, which then reports success. httpx timeouts do not bound a
  live stream except through the OpenAI-compatible adapter's own deadline, and the Anthropic adapter's `except
  httpx.*` arms never match (the SDK uses httpx2). `.close()` releases the upstream on both adapters. Kill
  mid-stream is reliable on Windows. One insert_audit_log costs about 290 ms p50 / 380 ms p95 here (commit-bound).
---

# PRD-025 STORY-001: driver and runtime spike

## Conclusion

Facts in order of consequence, each with the PRD text it contradicts.

1. **A stalled driver call holds the GIL.** Every Python thread stops until it returns: event loop, `/health`, other
   requests, SSE streams, watchdog threads. A helper *process* works (section 2b).
   Contradicts 6.6 ("`fut.result(timeout=d)` ... timeout", "the stalled call keeps running; when it lands"; "identity
   reads and gate checks still wait" understates it: everything waits), D7, F3 and STORY-009 AC 1 and AC 5.
   **STORY-009's design cannot work as written.**
2. **The shared client shares one transaction between threads.** B's `commit()` commits A's insert; B's `rollback()`
   discards it, A's `commit()` then succeeds silently and A returns an id for a row that does not exist.
   Contradicts `database.py:175` ("one client serializes its own callers", cited by 6.6) and weakens D3 ("commit or
   journal fsync, else nothing leaves"): a returned `AuditRef` does not prove durability under concurrency. This
   predates PRD-025.
3. **Upsert `WHERE`: confirmed.** True returns the id and updates; false returns no row, no error, row untouched.
   The Risk 1 fallback is not needed. The PRD 6.2 suffix needs one guard so an `open` never overwrites (section 1).
4. **Timeouts.** Raw httpx and the Anthropic adapter have no total bound (confirms 6.3 for those). The
   OpenAI-compatible adapter does (contradicts 6.3, "bounds each operation, not the stream as a whole"), but only
   between events: a comments-only stream is not cut.
5. **Anthropic adapter bug.** A mid-stream read timeout or dropped connection escapes as a raw `httpx2` exception,
   not `UpstreamError`. It therefore skips `query_pipeline`'s `except (OpenRouterError, PiiRedactorError)` arm.
6. **Generator close** releases the upstream on both adapters. **Kill** is reliable on Windows; `audit_logs` has 0
   rows for the killed request (H1 confirmed). **Insert cost** is p50 288-333 ms, p95 377-442 ms.

## Setup

| Item | Value |
|---|---|
| Date | 2026-12-26 |
| Repo `HEAD` | `deed4ad` on `wt/PRD-025/STORY-001`; nothing under `app/`, `tests/` or `scripts/` changed |
| Driver / libraries | `libsql 0.1.11`, `httpx 0.28.1`, `anthropic 2.11.0`, `httpx2 2.16.0`; host Python 3.12.10, Windows 11 |
| Server | `ghcr.io/tursodatabase/libsql-server@sha256:6dd3eb27...3a67`, Docker 29.7.2; own containers `harness-libsql-wt-0` (:8100) and `-b` (:8110) |
| Access | `app.db.database`'s wrapper and `_unit_of_work`; read-backs from a fresh process and client |
| Stall | `docker pause`, unpaused by a **separate process** (a thread could not run it) |
| Load | Other story slots were running tests on the host. All timings are "under load" |
| Scripts | session scratchpad `spike001/`, not committed |

## 1. Upsert `WHERE` (AC 1)

The app's real `_insert_audit_row` statement with `_ON_WRITE_ID_CONFLICT` replaced by
`ON CONFLICT(write_id) DO UPDATE SET stream_state='closed', success=excluded.success, response_preview=...
WHERE audit_logs.stream_state IN ('open','incomplete') RETURNING id`.

| Existing row | `RETURNING` | Row afterwards | Error |
|---|---|---|---|
| none | new id | inserted | none |
| `open` / `incomplete` | the row's id | updated, same id | none |
| `closed` | no row; `_keyed_row_id`'s `SELECT` returns the id | untouched | none |
| `stream_state IS NULL` | no row, `SELECT` returns the id | untouched | none |

Same result in all three shapes: lone statement plus commit, inside `_unit_of_work`, and raw `RETURNING` plus
`SELECT` inside one unit. "Outside a transaction" means one statement: the driver opens an implicit transaction for
DML (`in_transaction` False before, True before `commit`). `cursor.rowcount` read 0 after an
`INSERT ... RETURNING` that did write, so do not use it there; a plain `UPDATE` reports 1 / 0 correctly. A
conflicting insert still consumes an `AUTOINCREMENT` value, so ids have gaps.

### SQL for STORY-004

For an entry with `stream_state` not None (`cols` = the insert column list of `_INSERT_AUDIT_LOG_SQL`):

```python
_ON_WRITE_ID_CLOSE = (
    " ON CONFLICT(write_id) DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in cols if c not in ("write_id", "released_at", "stream_owner"))
    + " WHERE excluded.stream_state = 'closed'"
      " AND audit_logs.stream_state IN ('open','incomplete')"
      " RETURNING id"
)
```

An entry with `stream_state` None keeps `_ON_WRITE_ID_CONFLICT` (D13). `excluded.stream_state = 'closed'` is what
makes an incoming `open` a no-op over `open` / `incomplete` (PRD 6.4); without it a late `open` would overwrite.
Verified with all 52 `SET` columns (today's 52 minus `write_id`, plus `stream_state`): `open` over `open`, `closed`
over `open`, `closed` over `closed`, `open` over `closed`, `open` over `incomplete`, `closed` over `incomplete` all
matched the 6.4 table. `released_at` and `stream_owner` do not exist yet, so their exclusion was not run.

## 2. Racing keyed inserts and the GIL (AC 2)

### 2a. Which calls hold the GIL

A thread ticks every 100 ms; `max gap` is the longest silence during the call. Server paused about 6 s.

| Call | Call time | Heartbeat max gap | Verdict |
|---|---|---|---|
| control: `sleep`, `urllib` GET against the paused server | 2.0 / 4.3 s | 0.11 s | releases |
| `execute` SELECT | 5.70 s | 5.70 s | **holds** |
| `execute` INSERT (first DML; inside an open transaction) | 5.80 / 5.75 s | same | **holds** |
| `commit` | 6.08 s | 6.08 s | **holds** |
| `rollback` | 5.66 s | 5.66 s | **holds** |
| `libsql.connect` alone | 0 s | n/a | local, no network |
| first `execute` on a new client (also with `timeout=1.0`) | 5.66 / 5.73 s | same | **holds**; `timeout` does not bound it |
| connect to a black-hole address | 2.12 s | 2.12 s | **holds** |
| `fetchone` (SELECT, INSERT RETURNING) | 0 s | n/a | buffered at `execute`; large result sets not measured |

It is not only stalls: 20 healthy `insert_audit_log` calls had median 0.36 s and a median heartbeat gap of 0.36 s.
Every driver call freezes the process for its whole duration.

The design itself, run three times with the server paused about 8 s:
`ex.submit(db.insert_audit_log, e).result(timeout=2)` **returned the id after 7.98 / 7.98 / 8.16 s**; no
`TimeoutError` was raised.

Consequence for tests: a chaos test that unpauses from a thread or fixture of the stalled process deadlocks. The
unpause must come from another process.

### 2b. Alternatives probed (not designed)

| Probe | Result |
|---|---|
| Persistent helper process does the write; parent waits 2 s on a queue | parent timed out at 2.01 s, heartbeat max gap 0.11 s: **works** |
| ... then helper left alive | write landed after unpause, 1 row |
| ... then helper killed (stalled in `execute`, or in `commit`) | 0 rows after unpause (1 + 3 runs). Observed, not a guarantee: a `COMMIT` the server already holds could still apply |
| Helper cost on a healthy server, 50 writes | boot 0.36 s; p50 328 ms vs 312 direct, p95 641 vs 422 (under load) |
| Same INSERT over `/v2/pipeline` with `httpx`, `timeout=2` | `ReadTimeout`, heartbeat max gap 0.11 s, 0 rows after unpause |
| Watchdog thread | cannot run. A watchdog process can only observe or kill, not free the stalled thread |

### 2c. Shared client, A holding an uncommitted keyed insert (3 runs each, A parked in Python before commit)

| B does | B waits? | A's row | A's result |
|---|---|---|---|
| same-key `insert_audit_log` | no (0.17-0.41 s), same id | visible to a fresh process **before A commits** | ok, 1 row |
| other-key insert | no | committed by B | ok |
| read-only `_session()` | no; B sees A's uncommitted row | committed by B's exit | ok |
| `_session()` whose body raises | no | **discarded** | **returns an id; 0 rows** |

A natural run (4 writers x 15 inserts, 2 threads with raising sessions, nothing parked) lost 0 of 60. The mechanism
is demonstrated; how often it happens in production is not measured.

- **A stalled inside a driver call:** B does not wait on a lock; B does not run at all. With B scheduled 1 s into a
  7 s stall it started only after A returned (7.7 s), and a following read likewise. So a stalled call also blocks
  the next request's reads, and **in one process B cannot journal A's row while A is stalled**. A's late landing
  "after B journaled" needs a helper process: then it is one row, and the drain's keyed insert is a no-op
  (`DO NOTHING`) or, for a `closed` entry, overwrites only `open` / `incomplete`.
- **Racing keyed inserts:** paused (3 runs with `DO NOTHING`, 3 with the upsert) and `Barrier`-released (30 runs):
  one row, both callers got the same id, no driver error.
- **B in another process (own client):** B waits about 4.9 s on the server's writer lock and then succeeds; the
  server aborts A's idle transaction, and A's `commit` raises `TRANSACTION_TIMEOUT` (other key) or `cannot commit -
  no transaction is active` (same key), classified `outcome_unknown`. PRD-018's spike never produced
  `TRANSACTION_TIMEOUT`; this does.

## 3. Generator close and timeouts (AC 3)

Local SSE server, a frame every 0.3 s for 8 s; adapters built without an injected client.

**Close:** `gen.close()` after 1 or 2 events, generator still referenced: the server saw FIN at 0.00 s, both
adapters. Control without `close()`: still open after 3 s.

**`timeout_seconds=2`:**

| Client | data every 0.3 s | only keepalive comments / pings | silence |
|---|---|---|---|
| raw `httpx` `iter_lines` | completed at 8.39 s | not run | not run |
| OpenAI-compatible | `UpstreamError` timeout at 2.16 s | **not cut**, ran 8.39 s | `UpstreamError` timeout at 2.30 s |
| Anthropic | **completed at 8.09 s** | **completed at 8.1 s** (both) | raw `httpx2.ReadTimeout` at 2.03 s |

**Anthropic exception bug.** `anthropic 2.11.0` is built on `httpx2`; `anthropic.py` `_events()` catches
`httpx.TimeoutException` / `httpx.TransportError`, which never match. A server that drops the chunked body gives
`httpx2.RemoteProtocolError` (not an `OpenRouterError`); the same server gives the OpenAI-compatible adapter
`UpstreamError(kind="transport")`. Not run through the pipeline; by reading, such a fault writes no failure row
today (an H3 path reachable by an ordinary upstream fault). A fix must import `httpx2` in that module, which
`tests/test_mcp_upstream_import_graph.py` currently allows only for `mcp_upstream.py`.

## 4. Kill mid-stream (AC 4)

Real API (`uvicorn app.main:app`, file registry, `STREAMING_ENABLED`, `RBAC_ENABLED`), stub upstream, kill on the
first non-empty `delta.content` (8 of 2149 characters). Server B.

| Kill | Runs | Kill call returned | Child interpreter alive | Port closed | Client saw | `audit_logs` rows |
|---|---|---|---|---|---|---|
| `taskkill /F /T` | 3 | ~110 ms | no | <= 1.02 s | `ReadError` WinError 10054 | 0 |
| `proc.kill()` | 3 | ~0 ms | no | <= 1.02 s | same | 0 |

Positive control (same setup, not killed): 1 row. The port figure is an upper bound (the probe's connect timeout is
1 s). The venv launcher's child died with it in all runs. For STORY-013 use `_live.kill_tree`; boot is about 8 s per
run.

**Linux: not verified** (the local image has no `anthropic`, so it cannot run the current API). What differs:
`SIGKILL` instead of `TerminateProcess`; no launcher child; `kill_tree` uses `killpg`, which needs
`start_new_session=True` (`_live.py:124`); the port may be reusable at a different time.

## 5. `insert_audit_log` latency (AC 5)

20 warm-up, then 200 sequential keyed inserts, 3 repeats; under load.

| Path | p50 (ms) | p95 (ms) | max (ms) |
|---|---|---|---|
| in-network container (Python 3.11) | 287.9 / 288.3 / 298.6 | 387.5 / 383.7 / 376.5 | 774 |
| host via `127.0.0.1:8100` | 299.0 / 332.2 / 332.9 | 379.2 / 433.8 / 441.9 | 822 |

Split, in-network, 40 runs: `SELECT 1` 1.3 ms, INSERT `execute` 2.2 ms, **`commit` 341 ms**. The cost is the commit
on this host's Docker storage. STORY-014 publishes the clean figure. With finding 1, a write-ahead row would freeze
every stream in the process for that commit time, not only delay its own first token.

## Not verified list

| Fact (PRD 15) | Verdict |
|---|---|
| Upsert `WHERE` and no-row `RETURNING` | **confirmed**; no fallback |
| Racing keyed inserts: one row, no driver error | **confirmed**; but see 2c (shared transaction) and 2a (GIL) |
| httpx timeout does not bound a live stream | **confirmed** for httpx and Anthropic; **refuted** for the OpenAI-compatible adapter while data events arrive |
| `.close()` releases HTTP on both adapters | **confirmed** |
| One insert's cost | **measured** (section 5), under load |
| Kill after the first chunk is reliable | **confirmed** on Windows; **not verified** on Linux / CI |
| Exits from `run_conversation` after the upstream call | not this story (STORY-007); see the Anthropic path above |

## Consequences (PRD text is not edited here)

- **STORY-004:** use the suffix in section 1. Amend 6.2 to carry the `excluded.stream_state` guard. Its journal
  precedence does not depend on findings 1 or 2.
- **STORY-008:** nothing measured here changes it.
- **STORY-009 / 6.6 / D7 / F3:** redesign before planning. The write must leave the process (helper process) or
  stop using the blocking driver (HTTP pipeline); both are new designs with their own journal and ownership rules.
  "Within 2.5 s" holds only if *every* blocking call on that path is out of process; an in-process driver call by
  any other request still freezes it. The alternative is to drop STORY-009 and record the stall as not covered.
- **STORY-006:** the open row's write blocks the whole process for one commit. Finding 2 applies to it too: a
  concurrent refusal can discard the open row after `log_query` returned. Decide whether PRD-025 serialises
  `_session()` (a process-wide lock around the transaction; with the GIL already held per call, the added cost is
  expected to be small, not measured) before D3 is claimed.
- **STORY-007:** the Anthropic `httpx2` escape is one concrete unexpected exit; fixing the adapter is separate.
- **STORY-013:** unpause and any stall watchdog must run in another process.
