---
id: PRD-025
slug: audit-completeness
title: Audit Completeness — A Row for Every Release, Written Before the Text Leaves, and No Silent Holes
status: done
base_branch: main
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-26
updated: 2026-12-27
---

> **Target release: 0.7.** The product's founding claim (PRD-001, restated in `docs/roadmap.md:108`) is that *"the audit trail has to show what was attempted, not only what succeeded"*. This PRD takes the known holes in that trail, closes the ones that are holes in the record, and writes down why each remaining one is accepted. It adds no new control and changes no verdict.

## 1. Executive Summary

The audit row of a request is written **after** the request's outcome is known: at step 8 for a success ([app/services/query_pipeline.py:2021-2080](../../../app/services/query_pipeline.py)) and in each failure arm for a failure. On every buffered path that order is the guarantee: nothing is released until the row is committed or fsynced to the PRD-018 journal (PRD-018 D13). **Real-time streaming broke that order on purpose.** With `stream:realtime` granted (PRD-021), text leaves the harness segment by segment, so the reader holds the answer long before the row exists. PRD-021 named the consequence as threat T9 (*"a crash leaves released text unrecorded"*) and chose an `INFO` line at commit as the only mitigation ([query_pipeline.py:1614-1622](../../../app/services/query_pipeline.py)), deferring a write-ahead row as its O3. The same ordering has a second, quieter hole: if, at the end of a stream, the row can be neither committed nor journaled, `log_query` raises `AuditUnavailableError` and the pipeline re-raises it ([query_pipeline.py:2081-2083](../../../app/services/query_pipeline.py)). On the buffered path that refuses the answer. On a real-time stream the answer has already been read.

This PRD adds a **write-ahead audit row for real-time streams**. Immediately before the first non-empty segment is released, the pipeline writes the request's row with `stream_state='open'`, `success=0` and everything already known (user, prompt hash and preview, route, attempt, completion id, release time). When the stream ends, the same row (the same `write_id`) is overwritten with the final values, through a keyed upsert that only ever replaces an `open` or `incomplete` row. A process that dies mid-stream leaves an `open` row. A periodic, idempotent sweep that any instance can run marks it `incomplete`. When the write-ahead row can be neither committed nor journaled, **nothing is released**, so "no release without a record" holds for real-time delivery too. Around this core, the PRD closes three smaller holes: **(1)** a stalled audit write (PRD-018 Risk 2: the driver has no read timeout) is journaled after a deadline instead of waiting on the driver indefinitely. **(2)** An unexpected exception after the upstream call now writes a failure row instead of leaving no row. **(3)** Released reasoning leaves evidence (a hash and a length, never the text). Optionally, MCP `tools/list` and `prompts/get` write discovery rows. Every switch defaults to off, and with all of them off every response is byte-identical to 0.6.0.

**MVP goal:** with `AUDIT_STREAM_WRITE_AHEAD=true`, killing the API process (`SIGKILL` / `TerminateProcess`) after the first real-time segment reaches an OpenAI SDK client leaves exactly one `audit_logs` row for the request, `stream_state='open'`, in 20 of 20 runs, through `/v1` and the chat UI. After the sweep, that row reads `incomplete`. A stream that finishes leaves one row, `stream_state='closed'`, whose other columns are identical to the row 0.6.0 writes for the same request, timestamp included. With the database and the journal both refusing writes, a real-time request releases **zero** content bytes. With every switch off, the full suite passes unmodified and a recorded request issues exactly the statements it issues today.

## 2. Mission

Make "the audit shows everything that was attempted and released" true without an asterisk, or put the asterisk in writing.

Core principles:

- **Record before release, on every path.** The buffered paths already do this. Real-time delivery now does it at the first segment, not at the end (D1, D3).
- **One request, one row, one key.** The write-ahead row and the final row share the `write_id`, so retries, the journal, the drain and a second instance's sweep all converge on one row. The final row always wins over an `open` or `incomplete` one, and never the reverse (D2).
- **An open row is not a success.** It is `success=0` until it is closed, so it never counts as a prior query, never charges anything, and never changes a duplicate verdict (D4).
- **Evidence, not copies.** Reasoning and catalogues leave hashes, lengths and digests. No new store of model or tool text is created (D9, D11).
- **Off is 0.6.0.** No switch changes a response, a verdict or the statements a request issues until an operator turns it on. Each added column is NULL on every row written while its switch is off (D13).
- **Name every residual.** Every hole this PRD does not close appears in Section 6.1, with its reason (D14).

## 3. Target Users

**Security/Compliance Admin (auditor).** Answers "what did user X see on the 14th". Today a real-time answer that was read during a crash, a rolling restart or a balancer failover has no row at all, and the only trace is an `INFO` line in a log that may have been rotated. Needs a row that says "this stream started at 14:02:11 and never finished", findable through `GET /audit`. Needs a written list of what the trail still cannot show.

**Platform Operator.** Runs two or more instances behind the PRD-019 balancer and replaces them with `scripts/rolling_restart.sh`. The drain window is `OPENROUTER_TIMEOUT_SECONDS + 10` (`docs/deployment.md:106`), and a real-time stream can outlive it, because that timeout is per read, not per stream (Section 6.3). Needs a restart that cuts a long stream to leave an `incomplete` row, not a gap. Needs a stalled database to show up as journaled rows and a counter, not as requests that hang until the driver gives up.

**Integrating Developer (`/v1`, real-time role).** Wants first-token latency to stay where PRD-021 put it. Accepts one extra database write before the first token, measured and published (Section 11), as the price of being auditable.

**End user (chat UI).** Sees no change. A chat stream cut by an instance failure (`docs/deployment.md:64`, *"The answer that was in flight is lost"*) is still lost to them, but it is no longer lost to the auditor.

## 4. MVP Scope

### In Scope

**Settings (`app/config.py`)**
- [ ] `AUDIT_STREAM_WRITE_AHEAD: bool = False` (D1, D13)
- [ ] `AUDIT_STREAM_STALE_SECONDS: int = 3600`, at least 300: how long an `open` row may stay open before the sweep marks it `incomplete` (D5)
- [ ] `AUDIT_WRITE_DEADLINE_SECONDS: float = 0`, where `0` means off and otherwise the value is in [1, 60]: after this long, a post-response audit write that has not returned is journaled (D7)
- [ ] `MCP_AUDIT_DISCOVERY: bool = False` (D11)

**Schema (`app/db/models.py`, `app/db/database.py`)**
- [ ] `audit_logs` gains `stream_state TEXT` (`open` | `closed` | `incomplete`), `released_at TEXT`, `stream_owner TEXT`, `reasoning_hash TEXT` and `reasoning_chars INTEGER`. All are nullable with no default and no backfill, and they arrive through `AUDIT_LOGS_ADDED_COLUMNS` ([models.py:81](../../../app/db/models.py)) and `CREATE_AUDIT_LOGS_TABLE` (the PRD-021 F7 path)
- [ ] `idx_audit_logs_stream_state(stream_state, released_at)` for the sweep
- [ ] New table `mcp_discovery` (Section 6.8), created by `CREATE ... IF NOT EXISTS` in `init_db()`
- [ ] `_SUMMARY_SQL` keys for the new columns ([database.py:2573](../../../app/db/database.py)). `_FAILED_ATTEMPTS_WHERE` ([database.py:2326](../../../app/db/database.py)) stops counting `open` rows

**Keyed close (`app/db/database.py`, `app/services/audit_logger.py`, `app/db/audit_journal.py`)**
- [ ] `log_query(..., write_id=None, stream_state=None, released_at=None, stream_owner=None, reasoning_hash=None, reasoning_chars=None)`. A caller-supplied `write_id` is used as is. Otherwise one is minted, as today ([audit_logger.py:209](../../../app/services/audit_logger.py))
- [ ] `_insert_audit_row`: an `open` row is inserted with today's `ON CONFLICT(write_id) DO NOTHING RETURNING id` ([database.py:1610](../../../app/db/database.py)). A `closed` row is inserted with `ON CONFLICT(write_id) DO UPDATE SET … WHERE audit_logs.stream_state IN ('open','incomplete') RETURNING id`, falling back to `SELECT id` as `_keyed_row_id` does (D2)
- [ ] Journal: a `closed` entry may supersede a pending `open` entry with the same `write_id`, which the journal refuses today ([audit_journal.py:323-324](../../../app/db/audit_journal.py)). The drain applies the same precedence through the same `_insert_audit_row` (D6)

**Pipeline (`app/services/query_pipeline.py`)**
- [ ] Write-ahead at the first release inside `stream_attempt`, before the first `safe.content(out)` or `safe.reasoning(out)` that carries a non-empty segment ([query_pipeline.py:1636-1648](../../../app/services/query_pipeline.py)), and before the end-of-stream remainders ([:1661-1676](../../../app/services/query_pipeline.py)) when nothing was released earlier (D3)
- [ ] When the open row can be neither committed nor journaled (`AuditUnavailableError`): release nothing, stop reading the upstream, and surface the PRD-018 fault (D3)
- [ ] Every row written for the request after the open row closes that row: the success row, `_log_failed_attempt` for the releasing attempt ([:1457-1499](../../../app/services/query_pipeline.py)) and the step-8 redaction-failure row ([:1962-2003](../../../app/services/query_pipeline.py)). A source-scanning test pins every call site (D4)
- [ ] A last-resort failure row for any exception that leaves `run_conversation` after the upstream call was made and before a row was written, in every mode (D8)
- [ ] `reasoning_hash` / `reasoning_chars` over the reasoning text actually delivered (D9)

**Sweep (`app/db/database.py`, `app/db/journal_drainer.py`)**
- [ ] `sweep_stale_stream_rows(cutoff)`: one idempotent `UPDATE … SET stream_state='incomplete', error_message=? WHERE stream_state='open' AND released_at < ?`. While the switch is on it runs at `init_db()` and, with the breaker closed, every 60 s on the drainer thread (D5). With the switch off neither runs (D13)

**Stalled writes (`app/services/audit_logger.py`, `app/services/action_audit.py`)**
- [ ] With `AUDIT_WRITE_DEADLINE_SECONDS > 0`, `log_query` and `action_audit.record(..., audit_ref=…)` run their insert on a bounded helper executor and wait at most the deadline. On expiry they journal the entry, as on `StorageUnavailableError`, and return. The MCP pre-forward write is never covered (PRD-018 O8) (D7)

**MCP discovery (`app/routers/mcp.py`, `app/services/mcp_gateway.py`)**
- [ ] With `MCP_ENABLED` and `MCP_AUDIT_DISCOVERY`, every `tools/list` and `prompts/get` writes one `mcp_discovery` row before the response is returned, and fails closed (`-32603`) when the row cannot be written (D11)

**Visibility**
- [ ] `GET /audit`: entries gain `stream_state`, `released_at`, `reasoning_hash`, `reasoning_chars`, plus a `?stream_state=` filter. `GET /audit/discovery` (`audit:read:all` / `audit:read:own`). The admin Register marks `OPEN` and `INCOMPLETE` rows. `GET /storage/status` counters `stream_rows_opened`, `stream_rows_closed`, `stream_rows_swept`, `audit_writes_stalled` (no database call, PRD-018 D16)

**Docs**
- [ ] `docs/features.md` *Real-time delivery* and *What is not covered*; `docs/deployment.md` *What a database outage does* → *What is still not covered* rewritten against Section 6.1; `docs/api.md`; `docs/configuration.md`; `.env.example`; `docs/roadmap.md` items ticked

### Out of Scope

- [ ] A **reasoning content store** with its own retention and read permission (D10)
- [ ] Closing **PRD-018 T4** (a resend on another instance before the drain). It is a duplicate-control gap, not a hole in the record. The window is measured and published instead (D12)
- [ ] Interrupting a stalled driver call, or a driver timeout: still PRD-018 Risk 2. This PRD only makes the *record* independent of the stall (D7)
- [ ] OAuth or identity on `/mcp` (0.8), the admin grant editor, PRD-024 follow-ups
- [ ] Rows for refusals that happen before the pipeline (`/v1` validation, the device header, [app/routers/v1.py:465](../../../app/routers/v1.py)) or for storage-unavailable refusals (PRD-018 O7), both accepted in Section 6.1
- [ ] Journaling the MCP `record_outcome` update ([app/services/action_audit.py:401-426](../../../app/services/action_audit.py)), accepted in Section 6.1
- [ ] Recalling released text, or any change to per-segment redaction (PRD-021 D7)
- [ ] Retrying anything after a stream has started (PRD-022): the open row belongs to the attempt that released, and no later attempt exists

## 5. User Stories

1. **As an auditor, I want a real-time answer that was read before a crash to have a row, so that "what did the user see" never comes back empty.**
   *Example:* at 14:02:11 Ana's OpenCode receives the first content chunk of `chatcmpl-harness-rt-5f0c…`. At 14:02:40 the container is OOM-killed. `GET /audit?completion_id=chatcmpl-harness-rt-5f0c…` returns one row: `stream_state: "open"`, `released_at: "2026-12-26T14:02:11Z"`, `success: false`, `response_preview: null`. An hour later it reads `stream_state: "incomplete"`, `error_message: "stream not closed: the process ended or stalled after release (write-ahead row)"`.

2. **As an auditor, I want a stream that finishes normally to leave the same row as before, so that nothing downstream has to learn two shapes.**
   *Example:* the same request completes at 14:02:58. Its row is `stream_state: "closed"`, and its `timestamp` (14:02:58), `success`, `response_hash`, token columns and `completion_id` are what 0.6.0 writes. Its `id` was assigned at 14:02:11, so it is lower than rows written in between, and `GET /audit` orders by `timestamp` ([database.py:2148](../../../app/db/database.py) `list_audit_logs`), as it already must for drained rows (PRD-018 D11).

3. **As a security admin, I want no real-time text released when the harness cannot record it, so that real time is not a way around the audit.**
   *Example:* the breaker is open and the journal is full. Before the first content segment, the open-row insert raises `StorageUnavailableError` with no round trip, the journal append raises `AuditUnavailableError`, and the client receives the role chunk and one SSE `error` event, `storage_unavailable`, with zero content deltas. Today the same request would stream the whole answer and then fail to record it.

4. **As an operator, I want a rolling restart that cuts a long stream to leave a trace, so that a deploy is not an audit gap.**
   *Example:* a reasoning model streams for 200 s. `rolling_restart.sh` sleeps its 130 s drain window and recreates `harness-a`. The stream's row is `open`. At 15:03 the sweep on `harness-b` (any instance with the switch on) marks it `incomplete`. If the stream had in fact finished on a surviving process, its closing upsert would overwrite `incomplete` with `closed`.

5. **As an operator, I want a database that stalls (accepts the connection, then goes silent) to stop holding audit rows hostage.**
   *Example:* `AUDIT_WRITE_DEADLINE_SECONDS=2`. The database stalls at 09:10. A buffered `/query` answer reaches step 8. Its insert has not returned after 2 s, so the row is fsynced to the journal, the answer is released with `audit_id: null, audit_ref: "7f3c…"`, `audit_writes_stalled` counts 1, and a `WARNING` names the user and `write_id`. When the stalled insert finally lands, the drain finds the row by `write_id` and does nothing: `SELECT COUNT(*) … WHERE write_id='7f3c…'` is 1.

6. **As an auditor, I want to know that reasoning was shown and to be able to check a claimed transcript against it, without the harness storing the reasoning.**
   *Example:* a `reasoning:view` role receives 3,214 characters of redacted reasoning. The row has `reasoning_shown: true`, `reasoning_chars: 3214`, `reasoning_hash: "sha256…"`. A user's saved transcript of that reasoning hashes to the same value, and an edited one does not.

7. **As an auditor of MCP use, I want to know which catalogue an agent was shown before it called a tool, so that a poisoned or changed description can be traced to the sessions that saw it.**
   *Example:* with `MCP_AUDIT_DISCOVERY=true`, OpenCode's `tools/list` at 10:00 writes `{method: "tools/list", user_id: "dev1", tool_count: 3, catalogue_digest: "sha256:…", withheld_count: 1, mcp_config_digest: "…"}`. The 10:01 `tools/call` row's user and time place it after that listing.

8. **As an operator, I want every switch off to be 0.6.0, so that upgrading changes nothing until I opt in.**
   *Example:* with the default `.env`, a real-time stream writes one statement at the end, as today, and every new column is NULL. `tools/list` writes nothing. The PRD-014 statement recorder shows the same statements per request as on `main`.

## 6. Core Architecture & Patterns

### 6.1 The hole inventory (D14)

Every known way for an attempt or a release to be missing from the record, on `main` @ `9d5f4dd`:

| # | Hole | Where | This PRD |
|---|---|---|---|
| H1 | The process dies after real-time text was released and before step 8: no row | PRD-021 T9, O3; [query_pipeline.py:1614-1622](../../../app/services/query_pipeline.py) | **Closed** (F1): an `open` row, later `incomplete` |
| H2 | At the end of a real-time stream the row is neither committed nor journaled: `AuditUnavailableError` is re-raised after the text left | [query_pipeline.py:2081-2083](../../../app/services/query_pipeline.py) | **Closed** (F1): the check moves before the first release |
| H3 | An unexpected exception after the upstream call (outside the handled `OpenRouterError` / `PiiRedactorError` / `AuditUnavailableError` arms) leaves no row, although the model was called and may have been charged | [query_pipeline.py:1704, 1856](../../../app/services/query_pipeline.py); `/v1` turns it into `internal_error` ([v1.py:390-410](../../../app/routers/v1.py)) | **Closed** (F4): a last-resort failure row |
| H4 | A stalled audit write is journaled only once the call fails: on PostgreSQL, at the statement timeout plus 1 s, about 6 s (libSQL never failed). The answer waits on the driver, and a process killed during the stall leaves no row (a real-time stream is H1; a buffered request loses the record of a paid call) | PRD-018 Risk 2; `docs/deployment.md:207` | **Closed for the record** (F3); the stall itself is unchanged |
| H5 | Released reasoning leaves only `reasoning_shown` | PRD-021 D8, O2 | **Narrowed** (F5): hash and length. Content store deferred (D10) |
| H6 | `tools/list` / `prompts/get` release a catalogue and instructions with only an `INFO` line | PRD-023 O4; [mcp.py:186-202](../../../app/routers/mcp.py), [mcp_gateway.py:20](../../../app/services/mcp_gateway.py) | **Closed when enabled** (F6) |
| H7 | A resend on another instance before this one drains is answered instead of held | PRD-018 T4 | **Accepted** (D12): both requests have rows, so the record is complete. The duplicate gap is measured |
| H8 | The MCP outcome update is best effort, so an allowed, forwarded call can keep `outcome IS NULL` | [action_audit.py:401-426](../../../app/services/action_audit.py) | **Accepted**: the decision row exists and says "forwarded". NULL is documented as "outcome not recorded". Journaling updates needs a journal format change (Section 13) |
| H9 | Requests refused because storage is unavailable write no row | PRD-018 O7 | **Accepted**: writing them would make the journal a traffic log. The outage shows in `/storage/status`; refused requests are not counted one by one |
| H10 | Refusals before the pipeline (`/v1` body validation, device header) write no row | [v1.py:465](../../../app/routers/v1.py) | **Accepted**: no identity-bound attempt reached a control. Logged |
| H11 | A journaled row on a volume that never returns (an unshared volume, `docker compose down -v`) | PRD-018 Section 6.8; `docs/deployment.md:211` | **Accepted**, as in PRD-018 |

"No known holes" in this PRD's success criteria means: H1–H4 and H6 (enabled) are closed and tested, H5 is narrowed as stated, and H7–H11 are written in `docs/deployment.md` with these reasons.

### 6.2 Request flow for a real-time stream

```
step 7 stream_attempt(route, sent, timeout)                     (PRD-021/022, unchanged up to the first release)
  first upstream event ──► completion_id; safe.committed(id); INFO "realtime stream committed"   (unchanged)
  gate yields first non-empty segment `out`
    if AUDIT_STREAM_WRITE_AHEAD and realtime_request and open_ref is None:
       open_ref = log_query(…known fields…, stream_state='open', success=False,
                            released_at=now, stream_owner=host:pid)              ── commit, or journal fsync
       AuditUnavailableError ──► release nothing; close the upstream; raise ──► SSE error storage_unavailable
    safe.content(out) / safe.reasoning(out); released = True                     (unchanged)
  … end of stream, tails, collect()                                              (unchanged)
step 7b/7c charge, actions                                                       (unchanged)
step 8 log_query(…final fields…, write_id=open_ref.write_id, stream_state='closed')
         ON CONFLICT(write_id) DO UPDATE … WHERE stream_state IN ('open','incomplete')
       any failure row after open_ref (same write_id, stream_state='closed', success=0)
crash anywhere after the open row ──► row stays 'open' ──► sweep after AUDIT_STREAM_STALE_SECONDS ──► 'incomplete'
```

**Why at the first release and not at commit.** PRD-021's *commit* (the first upstream event, [query_pipeline.py:1614-1616](../../../app/services/query_pipeline.py)) can come long before anything is released: the content gate may hold text ([:1636-1639](../../../app/services/query_pipeline.py)), and reasoning without `reasoning:view` is never released. Writing at the first release gives the row an exact meaning: **an `open` or `incomplete` row means text was delivered**. A stream that fails before releasing anything already gets its failure row today and needs no write-ahead. Writing earlier would hide the write's latency behind the model's time to first token. That is Open decision OD1.

**What "realtime_request" covers.** `released` flips only on a realtime request ([:1633-1648](../../../app/services/query_pipeline.py)). A progress-only chat stream releases phase words, never content (PRD-021 D13), and a buffered `reasoning:view` response delivers reasoning with the answer, after the row. Neither needs a write-ahead row. Both ingresses that stream in real time (`/v1` and the chat UI's sink) go through this one closure, so one change covers both.

### 6.3 Why an age sweep and not a liveness check

Nothing bounds the length of a stream. The provider timeout reaches `httpx.Client(timeout=…)` ([app/services/upstream/openai_compatible.py:134-143](../../../app/services/upstream/openai_compatible.py)), where it bounds each operation, not the stream as a whole (httpx semantics; *not measured here*). So "older than the timeout" does not prove that the owner is dead. No shared notion of instance liveness exists either. PRD-019 instances share only the database and, optionally, the journal volume. The design therefore makes a wrong guess harmless instead of trying to avoid one:

- The sweep only ever moves `open` → `incomplete` and sets `error_message`. It never deletes and never touches a `closed` row.
- A closing upsert overwrites `open` **and** `incomplete` (D2). A stream that outlives `AUDIT_STREAM_STALE_SECONDS` therefore reads `incomplete` for a while and is then corrected by its own close.
- The `UPDATE` is idempotent and keyed on state. Two instances sweeping at the same moment write the same values.

`stream_owner` (`<host>:<pid>`, the identity `GET /storage/status` already reports as `instance`) is recorded for forensics only. Nothing decides on it.

### 6.4 Precedence: one row per `write_id`, final wins (D2, D6)

| Existing row | Incoming `open` | Incoming `closed` |
|---|---|---|
| none | insert | insert |
| `open` | no-op (a replay) | **overwrite every column** except `id`, `released_at` and `stream_owner` |
| `incomplete` | no-op | **overwrite** (a long stream, or a late drain) |
| `closed` | no-op | no-op (a replay); `RETURNING` yields nothing → `SELECT id` |
| legacy (`stream_state IS NULL`) | not reachable (`write_id` is unique per request) | not reachable |

The rule holds wherever a row is written: the live path, a retry inside `_unit_of_work`, the deadline's late landing (F3) and the journal drain, which reuses `_insert_audit_row` ([database.py:3725-3770](../../../app/db/database.py)). The orderings it must survive are tested one by one (Section 11): open-journaled then close-direct; close-journaled then open-drained; sweep before close; close before sweep; stalled open landing after close.

**Supersede during a drain (amended when the stories were written).** `mark_drained(write_id)` removes whatever entry is pending for the key. If a `closed` entry supersedes the `open` one between the drainer's read and its `mark_drained`, the close would be dropped. The drain therefore marks the exact entry it drained, and a superseding `closed` entry stays pending. A held-back `open` does not hold back its `closed`.

`timestamp` is the close's timestamp, the time the request ended, exactly as 0.6.0 stamps it in `log_query` ([audit_logger.py:154](../../../app/services/audit_logger.py)). The duplicate window and the PRD-024 embedding prune therefore read the same value as today. While the row is `open`, `timestamp` equals `released_at`.

### 6.5 The duplicate rule and the counters (D4)

An `open` row has `success = 0`, so `_PRIOR_QUERY_PREDICATES` ([database.py:1776-1782](../../../app/db/database.py)) excludes it with no change to their text. Two source-scanning tests pin that text verbatim (PRD-024 Section 6.3), and it stays byte-identical. The journal overlay's `_is_prior_query` ([audit_journal.py:688-698](../../../app/db/audit_journal.py)) excludes it by the same field. The effect on a resend during a live stream is today's: today no row exists yet, and with this PRD the row exists but does not count. That answers PRD-021 O3's objection (*"it changes every row's lifecycle and the duplicate rule"*): the lifecycle changes only for real-time rows with the switch on, and the duplicate rule does not change at all.

The summary needs one change: `_FAILED_ATTEMPTS_WHERE = "attempt IS NOT NULL AND success = 0"` ([database.py:2326](../../../app/db/database.py)) would count every live stream as a failed attempt. It gains `AND (stream_state IS NULL OR stream_state <> 'open')`. An `incomplete` row still counts as a failure, which it is. `successful_queries` ([:2644](../../../app/db/database.py)) needs nothing. With the switch off no `open` row exists, so every figure is unchanged.

### 6.6 Stalled writes (F3, D7)

```
log_query(entry) with AUDIT_WRITE_DEADLINE_SECONDS = d > 0
  fut = _audit_write_executor.submit(insert_audit_log, entry)
  fut.result(timeout=d) ── returns ─────────────► AuditRef(id, write_id)            (today)
                        ── StorageUnavailableError ► journal (today)
                        ── timeout ──► fut.cancel()  (wins only if not yet started)
                                       audit_journal.append(entry, decisions)  ──► AuditRef(None, write_id)
                                       WARNING "audit write stalled; journaled", counter += 1
  the stalled call keeps running; when it lands, the drain's keyed insert is a no-op (6.4)
```

- **Why this is safe.** The audit insert is idempotent by `write_id` (PRD-018 D4). The journaled copy and the late copy are the same row, so whichever commits second becomes a no-op (or, for a close, overwrites only an `open` row). A stall therefore never produces two rows and never loses one.
- **What it does not do.** It does not cut the driver call, which ends by its own time limit (`DB_STATEMENT_TIMEOUT_SECONDS` + 1 s, about 6 s by default) and leaves the process running meanwhile. Identity reads and gate checks still wait for theirs. Those are not holes: nothing is released or forwarded while they wait. The deadline only stops the **record** of an answer that is already paid for from waiting with them.
- **Bounded.** `_audit_write_executor` has `PIPELINE_MAX_WORKERS` threads, since no more audit writes can be in flight than pipeline workers. A submission queued behind stalled threads still times out and is journaled, and its `cancel()` then succeeds, so no stale work is left in the queue. The journal's headroom check already reserves one entry per worker (`_JOURNAL_ENTRY_RESERVE_BYTES`, [audit_journal.py:90](../../../app/db/audit_journal.py)). A write-ahead stream needs two small entries, and the startup validator already requires `× 2` ([config.py:1135](../../../app/config.py)).
- **Scope.** Only writes that PRD-018 D13 lets the journal satisfy: `log_query`, and `action_audit.record(..., audit_ref=…)` at step 8. The MCP pre-forward `record(…, mcp=…)` without `audit_ref` is never covered (PRD-018 O8, PRD-023 T9). A stall there delays the forward, and nothing executes unrecorded.

### 6.7 Multi-instance and the breaker

- **PRD-019.** The open row is in the shared database, so the admin console on any instance sees it. Any instance with the switch on sweeps, and the sweep is idempotent. A journaled `open` entry on a shared volume is adopted by the sibling or the replacement (PRD-018 Section 6.8), drained, and swept. On an unshared volume of an instance that never returns, it is lost with that volume (H11, accepted as for every journaled row).
- **Breaker open at first release.** `_unit_of_work` raises `StorageUnavailableError` before any network call (PRD-018 D7), so the open row is journaled at fsync cost, with no round trip. The stream continues. When the journal also fails, nothing is released (H2).
- **Sweep and breaker.** The sweep runs on the drainer thread only while the breaker is closed ([journal_drainer.py:91-103](../../../app/db/journal_drainer.py) `_storage_ready`), so it never probes a down database. A sweep failure feeds the breaker like any operation.
- **Deadline and breaker.** An expired deadline is not reported to the breaker: the call has not failed. Whether a stall should open the breaker is Open decision OD4.
- **PRD-022.** Nothing is retried after release ([query_pipeline.py:1808](../../../app/services/query_pipeline.py) reads `released` live), so the open row always belongs to the last attempt. Earlier failed attempts keep their own rows, and `request_id` groups them as today.

### 6.8 Discovery rows (F6, D11)

```sql
CREATE TABLE IF NOT EXISTS mcp_discovery (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  timestamp TEXT NOT NULL, user_id TEXT NOT NULL, role TEXT,
  method TEXT NOT NULL,                -- 'tools/list' | 'prompts/get'
  skills TEXT,                         -- held skill ids, sorted, comma-joined
  servers TEXT,                        -- servers that contributed, sorted
  tool_count INTEGER, withheld_count INTEGER,
  catalogue_digest TEXT,               -- sha256 over sorted "name=sha256(description)" (the INFO line's hashes)
  prompt_name TEXT,                    -- prompts/get only
  mcp_config_digest TEXT NOT NULL,
  write_id TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_mcp_discovery_user_ts ON mcp_discovery(user_id, timestamp);
```

Descriptions, schemas and instructions are not stored. The digest is the INFO line's per-tool hashes ([mcp.py:192-200](../../../app/routers/mcp.py)) combined into one value, so a stored digest can be matched against the one a server is serving now. The row is written before the result is returned. If it cannot be written, `-32603` is returned and nothing is listed: the catalogue is a release, and a release needs a record. During an outage, user tokens already fail at the identity read (PRD-018), so this refuses almost nothing that 0.6.0 would answer.

### 6.9 Directory structure (files touched)

```
app/
  config.py                      # four settings + validators
  db/models.py                   # five audit columns, index, mcp_discovery DDL, AuditLog fields
  db/database.py                 # keyed close upsert, sweep, _SUMMARY_SQL keys, _FAILED_ATTEMPTS_WHERE, discovery insert/list
  db/audit_journal.py            # closed-supersedes-open; drain precedence
  db/journal_drainer.py          # periodic sweep tick
  services/audit_logger.py       # write_id/stream_state passthrough, deadline executor
  services/action_audit.py       # deadline on record(audit_ref=…)
  services/query_pipeline.py     # write-ahead at first release, closing arms, last-resort row, reasoning evidence
  services/mcp_gateway.py, routers/mcp.py   # discovery rows
  routers/admin.py, models/schemas.py       # /audit fields + filter, /audit/discovery, storage counters
chat_ui/chat_ui/admin_state.py, components  # Register OPEN / INCOMPLETE marks
tests/  test_audit_write_ahead_*.py, test_audit_precedence.py, test_audit_stale_sweep.py,
        test_audit_write_deadline.py, test_pipeline_exit_rows.py, test_reasoning_evidence.py,
        test_mcp_discovery.py, test_audit_completeness_off_is_today.py, e2e/test_kill_mid_stream.py
scripts/measure_write_ahead_latency.py
```

### 6.10 Patterns followed

- **Required keyword per row-writing arm.** PRD-021 made `streamed_realtime` / `reasoning_shown` keyword-only and required ([audit_logger.py:120-128](../../../app/services/audit_logger.py)), and a test scans every call site. The closing `write_id` follows the same discipline: after `open_ref` is set, a call site that forgets it would write a second row, so the scanning test fails the build first.
- **Additive, nullable columns through `AUDIT_LOGS_ADDED_COLUMNS`**, with no code in `_add_missing_columns()` (the PRD-013/020/021/024 path).
- **One seam for driver behaviour.** The upsert and the sweep live in `database.py` beside `_insert_audit_row`. No consumer learns SQL.
- **Constants for behaviour whose wrong value restores a defect** (PRD-018 O6): the sweep interval (60 s) and the precedence rule are constants. Only the stale age and the deadline are settings, because they are deployment facts.

## 7. Tools/Features

**F1 — Write-ahead row for real-time streams.** Section 6.2. The open row carries every field the pipeline already has at release: `_route_fields(route)`, `semantic.row_fields`, `request_id`, `attempt`, `route_model`, `completion_id`, `streamed_realtime=1`, `reasoning_shown` (true when the first release was reasoning), `pii_input_relaxed`, the input PII entities, `dedup_key`, `conversation_key`, `profile`, `ingress`, `message_count` and `has_tool_calls` (the request half). `response`, the token columns and `usage_estimated` stay NULL until the close. Fail closed when the row can be neither committed nor journaled: the upstream iterator is closed (`.close()` on the generator, which runs the adapter's `finally` and releases the HTTP stream) and `AuditUnavailableError` propagates. `/v1` sends it as the post-commit `storage_unavailable` SSE event ([v1.py:390-420](../../../app/routers/v1.py)), and the chat UI shows its existing "could not record this answer" copy. Nothing was released, so nothing is charged (the PRD-021 T6 rule).

**F2 — Keyed close and precedence.** Section 6.4. A new `_ON_WRITE_ID_CLOSE` SQL suffix beside `_ON_WRITE_ID_CONFLICT` ([database.py:1610](../../../app/db/database.py)). `_insert_audit_row` picks the suffix from `entry.stream_state`. The `DO UPDATE SET` list is generated from the same column tuple as `_INSERT_AUDIT_LOG_SQL` ([:1612-1634](../../../app/db/database.py)), so a column added later cannot be missed. A test asserts that the `SET` list equals the insert columns minus `write_id`, `released_at` and `stream_owner` (Section 6.4).

**F3 — Audit write deadline.** Section 6.6.

**F4 — Last-resort failure row.** `run_conversation` tracks `upstream_called` (set immediately before the first `call_openrouter` / `stream_upstream` / `chain.run`) and `row_written`, which means *the current attempt has its final row*: it is reset when an attempt starts and set when a final row for it returns. The `open` row does not set it, and an earlier chain attempt's row does not cover a later attempt (amended when the stories were written). An `except BaseException` arm at the outermost level writes, when `upstream_called and not row_written`, one row: `success=0`, `error_message="internal error after the upstream call"` (the class name only, never the message: T16 of PRD-023), the current route and attempt fields, and the open row's `write_id` when there is one. It then re-raises. The arm never masks the original exception: a failure inside it is logged at `ERROR` and dropped. It runs in every mode, because it is reachable only on a path that is a bug today (D8). STORY-007 starts by enumerating every exit after the upstream call and adds a fault-injection test per exit, so "every exit writes a row" is a tested property, not a hope.

**F5 — Reasoning evidence.** `stream_attempt` accumulates the reasoning segments it hands to `safe.reasoning` (and the end remainder). The buffered `reasoning:view` path uses `reasoning_text`, the redacted whole that is delivered ([query_pipeline.py:1683-1685](../../../app/services/query_pipeline.py)). On the success row, `reasoning_hash = hash_prompt(delivered)` (SHA-256 hex, [duplicate_checker.py:24-25](../../../app/services/duplicate_checker.py)) and `reasoning_chars = len(delivered)`. Both are NULL when no reasoning was delivered. The text itself still never reaches `log_query` (PRD-021 D8; [:2155-2157](../../../app/services/query_pipeline.py) stays private). On a mid-stream failure the failure row carries the evidence of what was delivered so far.

**F6 — MCP discovery rows.** Section 6.8. `tools/list` and `prompts/get` only. `prompts/list` returns names that are derivable from the skills, so it is not recorded. `initialize` and `ping` carry no content.

**F7 — Stale sweep.** Section 6.3. `error_message = "stream not closed: the process ended or stalled after release (write-ahead row)"`. One `INFO` line per sweep that changed rows, with the count only.

**F8 — Visibility.** `GET /audit` entries gain the four fields. With every switch off they are `null`, the precedent PRD-021 F7 and PRD-022 F8 set for added audit fields (see OD6). `?stream_state=open|closed|incomplete`, exact match, ANDed with the scoping. `GET /audit/discovery?user_id=&method=&since=`. The Register marks `OPEN` (amber) and `INCOMPLETE` (red) beside the existing `LIVE` marker, following the existing marker component. frontend-design: *"Let each element do exactly one job"*, so the mark states the row's state and nothing else.

## 8. Technology Stack

| Layer | Technology | Use in this PRD |
|---|---|---|
| Runtime | Python 3.11 | `concurrent.futures.ThreadPoolExecutor` for the deadline; no new dependency |
| Storage | PostgreSQL 17, `psycopg` 3.3.11, one pooled connection per unit of work (PR #39) | `INSERT … ON CONFLICT(write_id) DO UPDATE … WHERE … RETURNING id`: a false `WHERE` returns no row and no error, so a keyed `SELECT` answers the id, as `_keyed_row_id` does today |
| Journal | PRD-018 `audit_journal` (JSON Lines, fsync, per-process lock) | one new rule: a `closed` entry supersedes a pending `open` entry |
| Upstream | PRD-020/022 adapters, `httpx` | unchanged; generator `.close()` on fail-closed |
| Tests | pytest, `db` marker, PRD-014 recorder, PRD-018 `_FaultyClient`, `--run-chaos`, stub upstream `stream: {delay_ms, fail_after}` (`scripts/stub_openrouter.py:72-78`) | kill-mid-stream e2e runs the API in a subprocess |

**No new dependencies.**

Skill constraints: `.agents/skills/` holds only `frontend-design`. It applies to the Register marks only (Section 7 F8, Section 11), with the quality floor *"visible keyboard focus, reduced motion respected"* for any new control. The marks add none.

## 9. Security & Configuration

### 9.1 Authentication & authorization

Unchanged. `GET /audit`'s new fields and filter follow `audit:read:all` / `audit:read:own` ([admin.py:44-60](../../../app/routers/admin.py)). `GET /audit/discovery` uses the same pair. `stream_owner` is exposed only through `audit:read:all`, because it names infrastructure.

### 9.2 Threat reasoning

| # | Threat | Treatment |
|---|---|---|
| T1 | **An open row read as an answer.** A reader or a control treats an in-flight stream as a success or a prior query | `success = 0` until closed. `_PRIOR_QUERY_PREDICATES` and the overlay exclude it unchanged. `_FAILED_ATTEMPTS_WHERE` skips `open`. The API and the Register say `OPEN` explicitly |
| T2 | **Released, not recorded** (H1, H2) | Record at the first release: commit, or journal fsync. Neither → nothing released. A test asserts that the commit or fsync is observed before the first `sink.content` call (a recording sink with a hook on the storage fake) |
| T3 | **The sweep erases or falsifies a real answer.** A sweep from another instance marks a live long stream `incomplete` | The sweep never deletes and never touches `closed`. The close overwrites `incomplete` (D2). The worst case is a temporary, self-correcting label, which the docs state |
| T4 | **Two rows for one request** (deadline, retry, drain, sweep races) | One `write_id`, a `UNIQUE` index ([models.py:238](../../../app/db/models.py)) and the precedence table in Section 6.4, each ordering tested |
| T5 | **Downgrade by a replay.** A late `open` (stalled, or drained after the close) reverts a `closed` row | `open` is always `DO NOTHING` on conflict |
| T6 | **Latency as a disincentive.** Operators leave the switch off because it costs first-token time | Measured and published (Section 11). OD1 offers hiding it behind upstream latency |
| T7 | **Helper-thread exhaustion under a stall** (F3) | A bounded executor, a timed-out submission is journaled anyway, a queued one is cancelled. A stall cannot hold more threads than there are pipeline workers |
| T8 | **The stall deadline hides an outage.** Rows quietly go to the journal | A `WARNING` per expiry, the `audit_writes_stalled` counter, and `journal.entries` in `/storage/status`. OD4 would let a stall open the breaker |
| T9 | **The reasoning hash as a disclosure.** A confirmation attack on short, guessable reasoning | The same class as `prompt_hash` and `response_hash`, which are already stored and exposed. The input is the *redacted* delivered text. Content is not stored (D10) |
| T10 | **Discovery write amplification.** A client spams `tools/list` | Off by default. It requires `mcp:connect`. One indexed insert per call. Coalescing is OD5. `usage_limits` does not admit `tools/list` today, so this is stated as a residual |
| T11 | **The last-resort row leaks exception text** (F4) | Class name only, as PRD-023 T16 does for gateway errors |
| T12 | **Journal disclosure** (PRD-018 T6) | An open entry holds less than the final one (no response). Same file modes, same volume |
| T13 | **A crash before the open row commits.** The first segment is released only after the commit or the fsync returns | The window is zero by construction, unlike today's whole stream |

Invariants, each asserted by a test:

- With every switch off: no new column is written non-NULL, `mcp_discovery` stays empty, a real-time stream issues the same statements as on `main` (recorder), and every `/query`, `/v1` and chat response is byte-identical.
- With write-ahead on: no `sink.content` or `sink.reasoning` call with non-empty text happens before the open row is committed or journaled.
- Exactly one `audit_logs` row per `write_id` after any interleaving in Section 6.4.
- `_PRIOR_QUERY_PREDICATES` and `find_duplicate_timestamp`'s SQL are byte-identical to `main`.
- No retry of an upstream attempt after release (the PRD-022 assertion still passes).
- The MCP pre-forward write never journals, even with the deadline on.

### 9.3 Configuration

| Variable | Default | Validation | Purpose |
|---|---|---|---|
| `AUDIT_STREAM_WRITE_AHEAD` | `false` | bool. A warning (not an error) when `true` with `STREAMING_ENABLED=false` | F1 |
| `AUDIT_STREAM_STALE_SECONDS` | `3600` | ≥ 300 | F7 |
| `AUDIT_WRITE_DEADLINE_SECONDS` | `0` (off) | `0` or in [1, 60] | F3. Recommended `2` (amended for PostgreSQL: a call on a silent server fails by itself after about 6 s) |
| `MCP_AUDIT_DISCOVERY` | `false` | bool. Ignored unless `MCP_ENABLED` | F6 |

Every error names the variable, the rule and an example, as the existing validators do ([config.py:612-656](../../../app/config.py)).

### 9.4 Out of scope (security)

Storing reasoning text; signing or chaining audit rows (tamper evidence is a separate concern from completeness); encrypting the journal; cross-instance duplicate visibility (T4 of PRD-018).

## 10. API Specification

**`GET /audit`.** Each entry gains:

```json
{"stream_state": "open", "released_at": "2026-12-26T14:02:11Z",
 "reasoning_hash": null, "reasoning_chars": null}
```

`?stream_state=open|closed|incomplete` (exact match; anything else is 422). `stream_owner` appears only under `audit:read:all`.

**`GET /audit/discovery`** (`audit:read:all`, or `audit:read:own` scoped to the caller):

```json
{"total": 1, "entries": [{"id": 9, "timestamp": "2026-12-26T10:00:03Z", "user_id": "dev1", "role": "dev",
  "method": "tools/list", "skills": "open-pull-request", "servers": "github", "tool_count": 3,
  "withheld_count": 1, "catalogue_digest": "sha256:…", "prompt_name": null, "mcp_config_digest": "…"}]}
```

**`GET /storage/status`.** `counters` gains `stream_rows_opened`, `stream_rows_closed`, `stream_rows_swept`, `audit_writes_stalled` (process-local, no database call).

**`/v1` real-time, fail closed (H2).** `200 text/event-stream`, the role chunk, then `data: {"error": {"type": "api_error", "code": "storage_unavailable", …}}` and `[DONE]`, with zero content deltas. PRD-018 Section 6.7 listed this event as *"not reachable today"*. It becomes reachable, and the docs say so.

**Internal API:**

```python
log_query(..., write_id: str | None = None, stream_state: Literal["open","closed"] | None = None,
          released_at: str | None = None, stream_owner: str | None = None,
          reasoning_hash: str | None = None, reasoning_chars: int | None = None) -> AuditRef
database.sweep_stale_stream_rows(cutoff: str, message: str) -> int
database.insert_mcp_discovery(row: McpDiscoveryRow) -> int ; database.list_mcp_discovery(...) -> list
audit_journal.append(entry, decisions, *, supersede_open: bool = False) -> None
```

## 11. Success Criteria

### MVP definition

- [ ] **H1:** `tests/e2e/test_kill_mid_stream.py` (opt-in, like `e2e`): the API runs in a subprocess against the stub upstream (`delay_ms: 200`). The test kills it after the client received ≥ 1 content chunk, 20 runs for `/v1` and 20 for the chat sink. **20/20** each leave exactly one row for the `completion_id`, `stream_state='open'`, and **0** runs leave none. After a forced-clock sweep the row reads `incomplete`
- [ ] **H2:** with the `_FaultyClient` refusing every write and the journal full, **0** content bytes reach the client on `/v1` real time, and the event sequence is role chunk, `storage_unavailable`, `[DONE]`
- [ ] **H3:** for every exit enumerated by STORY-007, an injected exception after the upstream call leaves exactly one row with `success=0`
- [ ] **H4 (opt-in `--run-chaos`):** with `AUDIT_WRITE_DEADLINE_SECONDS=2` and `docker pause` on the dev server mid-step-8, the buffered response is released within **2.5 s** of step 8, journaled. After unpause, `COUNT(*) WHERE write_id = ?` is **1**, in 5/5 runs
- [ ] **Off:** the full suite passes with no test modified except the Section 6.9 additions. The PRD-014 recorder shows the same statement list per request type as `main`

### Functional requirements

- [ ] A finished real-time stream: `stream_state='closed'`, and every other column equals the `main` row for the same scripted request, except `id`, `released_at` and `stream_owner` (`test_audit_completeness_off_is_today.py` compares column by column)
- [ ] The five orderings of Section 6.4 each end with one row, the `closed` values when a close happened, and `open`/`incomplete` otherwise
- [ ] A close after a sweep overwrites `incomplete`. A sweep after a close changes nothing
- [ ] An open row is never a prior query: a resend during the stream is answered, as on `main`. After the close it is held, as on `main`
- [ ] `/stats` and the provider status count no `open` row as a failed attempt
- [ ] A fallback chain: earlier failed attempts keep their own rows. Only the releasing attempt has `stream_state` set
- [ ] Reasoning: `reasoning_hash` equals SHA-256 of the concatenated text the recording sink received, on the real-time and the buffered `reasoning:view` paths. NULL without reasoning
- [ ] Deadline off: no helper executor is created (`threading.enumerate()` check). Deadline on and the database healthy: no entry is journaled across the suite
- [ ] The MCP pre-forward write with the deadline on and a stalled fake: the call is not forwarded until the write returns, and nothing is journaled
- [ ] Discovery on: one row per `tools/list` / `prompts/get`. A storage failure gives `-32603` and lists nothing. Off: the table stays empty and the responses are byte-identical
- [ ] `GET /audit?stream_state=open` respects `audit:read:own`. `stream_owner` is absent under `audit:read:own`
- [ ] The `DO UPDATE SET` column list equals `_INSERT_AUDIT_LOG_SQL`'s minus `write_id`, `released_at` and `stream_owner` (F2 test)

### Quality indicators

- [ ] **First-token cost** of write-ahead, measured with `scripts/measure_write_ahead_latency.py` (50 runs, in-network dev server, the `measure_stream_gate_latency.py` method) and published in `docs/features.md`. **Target:** p95 added time to first content chunk ≤ the p95 of one `insert_audit_log` on the same host + 2 ms. *Unmeasured today*
- [ ] Healthy-path statements: +1 per real-time request with write-ahead on, +0 otherwise. +1 per discovery call with discovery on
- [ ] **PRD-018 T4 window measured:** time from the database's recovery to this instance's last drained row, with the breaker at its 10 s open period, published in `docs/deployment.md` (D12)
- [ ] Three in-network `-m db` runs green (`scripts/test-db-in-network.sh`)
- [ ] frontend-design floor on the Register marks: legible at 360 px and not colour-only (a text label)

## 12. Implementation Phases

### Phase 1 — Verify and configure (STORY-001, STORY-002)
**Goal:** the driver and runtime facts this PRD marks unverified are settled before any SQL lands.
**Deliverables:** STORY-001 (spike, small). On the pinned driver and server: `ON CONFLICT(write_id) DO UPDATE SET … WHERE … RETURNING id` returns the id when the `WHERE` holds and no row when it does not. A driver call that is still running in thread A, while thread B's identical keyed insert runs, ends with one row and no driver error. `generator.close()` on the OpenAI-compatible and Anthropic streaming adapters releases the HTTP stream. httpx's per-operation timeout on a stream that keeps sending is confirmed or refuted. Kill-mid-stream is feasible on Windows and Linux runners. One `insert_audit_log` costs p50/p95 in-network. STORY-002 (small): the four settings and validators.
**Validation:** spike report under `.agents/spikes/PRD-025-*.md`. Settings tests. The full suite green.

### Phase 2 — Schema, keyed close, sweep (STORY-003 – STORY-005)
**Goal:** one row per `write_id`, final wins, everywhere a row can be written, with nothing in the pipeline calling it yet.
**Deliverables:** STORY-003 (medium): five columns, index, `AuditLog`, `_row_to_audit_log`, `_SUMMARY_SQL` keys, `_FAILED_ATTEMPTS_WHERE`, convergence on a pre-PRD database. STORY-004 (large): `log_query` passthrough, the close suffix, the generated `SET` list, the journal supersede rule, drain precedence, and the five-ordering suite. STORY-005 (small): `sweep_stale_stream_rows`, at `init_db()` and on the drainer tick.
**Validation:** precedence suite; `-m db` convergence; overlay parity test unchanged.

### Phase 3 — The pipeline (STORY-006 – STORY-008)
**Goal:** H1, H2, H3 closed; reasoning evidence on rows.
**Deliverables:** STORY-006 (large): write-ahead at first release, fail closed, every closing arm passes the open `write_id`, the call-site scanning test, the chain test, the `/v1` and chat paths. STORY-007 (medium): exit inventory, the last-resort row, one fault-injection test per exit. STORY-008 (small): reasoning hash and length.
**Validation:** Section 11 functional requirements for these; off-is-today replay green.

### Phase 4 — Stalls (STORY-009)
**Goal:** H4 closed for the record.
**Deliverables:** STORY-009 (medium): the deadline executor in `log_query` and `record(audit_ref=…)`, cancel on timeout, the counter, the WARNING, and the guard that excludes the MCP pre-forward write. Pure tests with a blocking fake. The opt-in chaos test with `docker pause`.
**Validation:** H4 criterion; no journaling on a healthy suite run.

### Phase 5 — MCP discovery (STORY-010, STORY-011)
**Goal:** H6 closed when enabled.
**Deliverables:** STORY-010 (medium): the `mcp_discovery` table, the writes on `tools/list` and `prompts/get`, fail closed. STORY-011 (small): `GET /audit/discovery`.
**Validation:** discovery criteria; off is byte-identical.

### Phase 6 — Visible, proven, documented (STORY-012 – STORY-015)
**Deliverables:** STORY-012 (medium): `GET /audit` fields and filter, the Register marks, the storage counters. STORY-013 (medium): the success-criteria suite, the kill-mid-stream e2e, the T4 window measurement. STORY-014 (small): `measure_write_ahead_latency.py` and the published figure. STORY-015 (small): `docs/features.md`, `docs/deployment.md` (*What is still not covered* rewritten from Section 6.1), `docs/api.md`, `docs/configuration.md`, `.env.example`, roadmap items ticked (write-ahead row, `tools/list` discovery rows; the reasoning store stays open).
**Validation:** every MVP criterion green; figures published.

**Dependencies (amended when the stories were written, to widen the DAG):** 004 ← 001, 002, 003; 005 ← 002, 003; 006 ← 004, 005; 007 ← 006; 008 ← 006; 009 ← 002, 004; 010 ← 002, 003; 011 ← 010; 012 ← 006, 008, 011; 013 ← 006, 007, 008, 009, 010; 014 ← 006; 015 ← 012, 013, 014. The storage counters ship with STORY-002 instead of STORY-012.

## 13. Future Considerations

- **A reasoning store** (D10): its own table, a retention bound like `dedup_embeddings` (PRD-024 D5), a `reasoning:read` permission held by no built-in role, and a console view. It is a privacy design first and a completeness feature second.
- **Released-content evidence.** `response_hash` is the raw upstream text. A `released_hash` over what the reader actually received (redacted, plus denial notes) would let a transcript be checked the way F5 checks reasoning.
- **Journaled updates**, so `record_outcome` (H8) and `mark_audit_log_failed` can be buffered like inserts.
- **Write-ahead for buffered requests**: an intent row before the upstream call, so a crash during a paid call leaves a trace even though nothing was released. Today the last-resort row (F4) covers live processes only.
- **A stall class for the breaker** (OD4).
- **Cross-instance duplicate visibility** (PRD-018 T4), if the measured window proves material.
- **Tamper evidence**: a hash chain or signed checkpoints over `audit_logs`, which answers "was a row removed", a question completeness cannot answer.

## 14. Risks & Mitigations

| # | Risk | Likelihood / Impact | Mitigation |
|---|---|---|---|
| 1 | **The upsert `WHERE` behaves differently on the pinned driver/server** (no `RETURNING` row, or an error) | Low / High | STORY-001 verifies it before STORY-004. Fallback: `UPDATE … WHERE write_id=? AND stream_state IN (…)`, then a keyed insert, in one unit of work |
| 2 | **First-token latency** is high on a slow database link | Medium / Medium | Measured, with a target. Off by default. OD1 (prefetch at stream start) is the lever |
| 3 | **A missed closing arm writes a second row** | Medium / High | The call-site scanning test. The `UNIQUE` index turns a second insert with the same `write_id` into a conflict, never a second row. STORY-007's exit inventory |
| 4 | **The last-resort arm masks the original exception** or runs twice | Low / Medium | It re-raises the original. Its own failure is logged and dropped. A `row_written` flag guards it |
| 5 | **Kill-mid-stream tests are flaky on CI** (Windows `TerminateProcess`, timing) | Medium / Low | Opt-in marker. The deterministic core (an open row exists before the first sink call) is a non-`db` unit test with a recording sink |
| 6 | **The sweep threshold mislabels long streams** | Medium / Low | Self-correcting (T3). Configurable. The docs state it |
| 7 | **Discovery rows add noise** that no one reads | Medium / Low | Off by default. One row per call. OD5 coalescing |

## 15. Appendix

### Decisions

| # | Question | Decision | Why |
|---|---|---|---|
| D1 | Close PRD-021 T9? | **Yes: a write-ahead row for real-time streams, behind `AUDIT_STREAM_WRITE_AHEAD` (off).** | H1 is the largest hole in the record. Off keeps 0.6.0's statements and latency |
| D2 | One row or two? | **One row, one `write_id`.** `open` inserts are `DO NOTHING`. `closed` inserts upsert over `open`/`incomplete` only. | Every writer (live, retry, deadline, drain, sweep) converges without coordination. No second table to join |
| D3 | When is it written, and what if it cannot be? | **Immediately before the first non-empty released segment. Commit or journal fsync; neither → release nothing.** | An `open`/`incomplete` row then means "text was delivered". Closes H2 by moving the PRD-018 D13 check before the release |
| D4 | Duplicate rule and counters | **`success=0` while open; `_PRIOR_QUERY_PREDICATES` untouched; `_FAILED_ATTEMPTS_WHERE` skips `open`.** | PRD-021 O3's objection is met without editing the pinned predicate text |
| D5 | Detecting a dead stream | **An age sweep (`AUDIT_STREAM_STALE_SECONDS`, 3600), from any instance, at boot and every 60 s while on; never deletes; the close overwrites `incomplete`.** | No bound on stream length and no shared liveness exist (Section 6.3). A wrong guess is self-correcting |
| D6 | The journal | **A `closed` entry may supersede a pending `open` entry for the same `write_id`. The drain applies D2.** | The journal refuses duplicate pending keys today ([audit_journal.py:323-324](../../../app/db/audit_journal.py)) |
| D7 | The stalled driver call (PRD-018 "not covered") | **Close it for the record: `AUDIT_WRITE_DEADLINE_SECONDS` (off) journals a post-response audit write that has not returned, on a bounded helper executor. The call itself is not interrupted. Never for the MCP pre-forward write.** | Idempotence by `write_id` makes the late landing harmless. Interrupting the driver stays unsafe (PRD-018 Risk 2) |
| D8 | Unexpected exceptions after the upstream call | **A last-resort failure row in every mode, class name only, re-raising.** | Reachable only on a path that is a bug today, so no healthy response changes. It closes H3 |
| D9 | Reasoning in the record | **`reasoning_hash` + `reasoning_chars` of the delivered (redacted) reasoning. No switch.** | Evidence without content. Additive NULL columns, the PRD-021 F7 precedent |
| D10 | A reasoning audit store | **Deferred.** | It needs its own retention, read permission, UI and threat review, and it would double the PRD. D9 already makes "reasoning was released, and which" checkable. Reasoning is more sensitive than the answer (PRD-021 T3) |
| D11 | `tools/list` discovery rows | **Included, behind `MCP_AUDIT_DISCOVERY` (off): `tools/list` and `prompts/get`, digests not text, written before the response, fail closed.** | A catalogue and instructions are releases that shape what the agent does. Small, self-contained, no change with the switch off. Reverses PRD-023 O4 only as an opt-in |
| D12 | PRD-018 T4 | **Not closed; measured and documented.** | Both requests are recorded, so it is not a hole in the record. Closing it needs cross-instance state that does not exist while the database is down. The window is bounded by the breaker's 10 s open period plus the drain (PRD-018 D6, D11) |
| D13 | Defaults | **All four switches off. New columns NULL when off. `GET /audit` gains null-valued keys (PRD-021/022 precedent).** | The house rule for behaviour changes |
| D14 | "No known holes" | **Every hole in Section 6.1 is closed, narrowed or accepted in writing, and the deployment docs carry that table.** | A completeness claim is only as good as its list of exceptions |

### Open decisions (proposed default)

- **OD1 — Write the open row at stream start, in the background, and wait for it at the first release** (hiding its latency behind the model's time to first token). *Proposed default: no*, write at the first release. The prefetch variant makes an `open` row mean "a stream started", not "text was delivered", and the sweep would then mark streams that released nothing. Revisit if the measured cost misses the target.
- **OD2 — Default `AUDIT_STREAM_WRITE_AHEAD` to `true` in 1.0.** *Proposed default: yes, once the latency figure is published and one release has shipped it opt-in.*
- **OD3 — Default `AUDIT_WRITE_DEADLINE_SECONDS`.** *Proposed default: `0` (off) in 0.7, `2` recommended in the docs, and on by default in 1.0.*
- **OD4 — Should a deadline expiry count as a breaker failure?** *Proposed default: no.* It would turn a stall into fast 503s, which is a resilience change outside this PRD's theme.
- **OD5 — Coalesce discovery rows** (one per user, catalogue digest and `MCP_TOOLS_CACHE_SECONDS` window). *Proposed default: no*, one row per call. Coalescing needs a read before the write.
- **OD6 — `GET /audit` byte compatibility.** *Proposed default: add the four keys with `null` values (PRD-021 F7 / PRD-022 F8 precedent).* Alternative: omit null keys, so a client comparing bodies byte for byte sees no change while every switch is off.
- **OD7 — Last-resort row behind a switch.** *Proposed default: no switch* (D8). Alternative: gate it with `AUDIT_STREAM_WRITE_AHEAD` for strict "off is 0.6.0" on bug paths too.
- **OD8 — Expose `stream_owner` to `audit:read:own`.** *Proposed default: no.*

### Evidence (verified against `main` @ `9d5f4dd`)

- `app/services/audit_logger.py:19-35` `AuditRef(audit_id, write_id, timestamp)`; `:120-128` `streamed_realtime`/`reasoning_shown` keyword-only and required; `:153-210` one `timestamp` and one `write_id` per call (`:154`, `:209`); `:218-234` journal only on `StorageUnavailableError`, `AuditUnavailableError` propagates.
- `app/services/query_pipeline.py:1417-1441` commit id and `committed` signal; `:1425-1431` `released` / `reasoning_sent`; `:1544-1549` the window closes where `released` flips; `:1614-1622` commit `INFO` line; `:1631-1648` `released` flips on gate output, not on receipt; `:1658-1682` end-of-stream remainders; `:1683-1685` buffered reasoning redacted whole; `:1704-1724` mid-stream fault arm catches only `OpenRouterError`/`PiiRedactorError`; `:1457-1499` `_log_failed_attempt`; `:1761-1773` `on_attempt_failed`; `:1808` chain reads `released` live; `:1856-1870` single-call failure row; `:1962-2003` step-8 redaction-failure row; `:2021-2080` success row; `:2081-2083` `AuditUnavailableError` re-raised when no decisions; `:2102-2126` `record` then `mark_audit_log_failed`; `:2128-2130` embedding after the action audit; `:2155-2157` reasoning kept private.
- `app/db/database.py:175` "one client serializes its own callers"; `:1610` `_ON_WRITE_ID_CONFLICT`; `:1612-1634` `_INSERT_AUDIT_LOG_SQL`; `:1676-1745` `_insert_audit_row`; `:1748-1766` `insert_audit_log` (`IDEMPOTENT` when keyed); `:1776-1782` `_PRIOR_QUERY_PREDICATES`; `:1992-2010` `mark_audit_log_failed`; `:2325-2326` `_FALLBACK_ANSWERS_WHERE` / `_FAILED_ATTEMPTS_WHERE`; `:2573` `_SUMMARY_SQL`, `:2644` `successful_queries`; `:3725-3770` `drain_journal_entry` reuses `_insert_audit_row`; `:1532-1534` the boot-time sweep precedent (PRD-024).
- `app/db/audit_journal.py:90` `_JOURNAL_ENTRY_RESERVE_BYTES = 65536`; `:323-324` a second pending entry with the same `write_id` is a `ValueError`; `:688-698` `_is_prior_query`.
- `app/db/journal_drainer.py:91-103` `_storage_ready` / `drain_once`; `:146-150` tick loop with `stop.wait`.
- `app/db/models.py:81` `AUDIT_LOGS_ADDED_COLUMNS`; `:238` `idx_audit_logs_write_id` unique; `:601` `AuditLog`.
- `app/config.py:300` `OPENROUTER_TIMEOUT_SECONDS = 120.0`; `:320` `PIPELINE_MAX_WORKERS = 32`; `:459` `STREAMING_ENABLED = False`; `:526-531` `AUDIT_BUFFER_*`; `:1135` journal minimum `× 2`.
- `app/services/upstream/openai_compatible.py:134-143` provider timeout → `httpx.Client(timeout=…)`.
- `app/routers/v1.py:185-216` `_CommitSink` (commit on the first event); `:390-420` `_sse_outcome` sends post-commit faults as one SSE error event; `:465` pre-pipeline refusals write no row; `:532-560` real-time `StreamingResponse`.
- `app/routers/mcp.py:186-202` `tools/list` writes no row, `INFO` with per-tool description hashes; `:226`, `:239` prompts `INFO` only. `app/services/mcp_gateway.py:20` "Nothing is written to the database (O4)"; `:533-546` record before forward, no journal.
- `app/services/action_audit.py:401-426` `record_outcome` best effort.
- `app/services/duplicate_checker.py:24-25` `hash_prompt` is SHA-256 hex.
- `app/models/schemas.py:345-348` the PRD-021 real-time fields on the `/audit` entry; `app/routers/admin.py:44` `GET /audit`.
- `docs/deployment.md:64` "The answer that was in flight is lost"; `:106` drain window = `OPENROUTER_TIMEOUT_SECONDS + 10`; `:204-208` T4 and stalls not covered. `docs/roadmap.md:37, 65, 66, 94` the open items this PRD takes.
- PRD-021: T9, D8, D14, O2, O3. PRD-018: T4, Risk 2, D13, O7, O8, Section 6.8. PRD-023: T9, O4, D21.

### Not verified (settled in STORY-001 or by the named story)

- `INSERT … ON CONFLICT(write_id) DO UPDATE SET … WHERE … RETURNING id` on PostgreSQL, in particular whether a false `WHERE` yields no `RETURNING` row without an error. Only `DO UPDATE … RETURNING` without a `WHERE` is verified (`admit_usage`).
- That a keyed insert still running on a stalled call, raced by an identical insert from another thread through the shared client, ends with one row and no driver error.
- That `httpx`'s timeout does not bound a stream that keeps sending (read from httpx's documented semantics, not measured here).
- That closing the upstream generator releases the HTTP stream on both adapters (OpenAI-compatible and Anthropic).
- The cost of one audit insert in-network, and so the first-token cost of D3.
- That `SIGKILL` / `TerminateProcess` of the API subprocess can be timed reliably after the first chunk on the Windows development host and on CI.
- The set of exits from `run_conversation` after the upstream call. H3 was found by reading the exception arms. STORY-007 enumerates the exits rather than trusting that reading.

### Related documents

- PRD-018 (database resilience): `write_id`, the journal, D13, T4, Risk 2, O7, O8.
- PRD-019 (multi-instance): the shared database and volume, rolling restart, failover.
- PRD-021 (real-time streaming): T9, O2, O3, D8, D14. This PRD resolves O3 and narrows O2.
- PRD-022 (fallback): nothing retried after release; one row per attempt.
- PRD-023 (MCP): O4 (discovery), T9 (pre-forward write never journaled).
- PRD-014: the statement recorder used for the off-is-today assertion.

### Dependencies

- Depends on: PRD-018, PRD-021, PRD-022, PRD-023 (all done).
- Blocks: none. 1.0's "audit complete" claim rests on it.

**Skills referenced:** frontend-design (the Register marks only: "Let each element do exactly one job"; the quality floor). `.agents/skills/` was scanned. It holds no other skill.
