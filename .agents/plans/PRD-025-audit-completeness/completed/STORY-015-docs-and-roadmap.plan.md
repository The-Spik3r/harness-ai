---
story: STORY-015
prd: PRD-025
slug: docs-and-roadmap
title: "Docs, deployment notes and roadmap"
type: ENHANCEMENT
complexity: small
epic_branch: epic/PRD-025-audit-completeness
created: 2026-12-27
---

# Plan: Docs, deployment notes and roadmap

## Summary

Documentation only: no `app/`, no tests, no CHANGELOG, no version bump. Describe the merged code, fix the sentences it made false, add the hole inventory, a "turn it on" passage and a rollback note.

- Story: `.agents/stories/PRD-025-audit-completeness/STORY-015-docs-and-roadmap.md`
- PRD sections: 6.1, 9.3, 10, D12, D14. Figures: STORY-013 and STORY-014 reports only.

## Design Decisions (binding, verified against the code)

- **One home per table.** Inventory, turn-it-on, rollback and full figures live in `docs/deployment.md`; other files say one or two sentences and link.
- **Switches** (`app/config.py:532,594-603,956-978,1311`): `AUDIT_STREAM_WRITE_AHEAD` false (warning, not error, without `STREAMING_ENABLED`); `AUDIT_WRITE_DEADLINE_SECONDS` 0, or 1 to 60; `MCP_AUDIT_DISCOVERY` false, ignored without MCP; `AUDIT_STREAM_STALE_SECONDS` 3600, at least 300 (an age, not a switch). Three switches.
- **Status in the inventory is per configuration.** H1, **H2**, H4, H6 are open until their switch is on. The design point names H1, H4, H6; H2 also needs write-ahead (PRD 6.1: "Closed (F1)"), so say four.
- **H9 wording:** PRD says "counted in `/storage/status`". A call refused by an open breaker raises without a counter (`app/db/database.py:1077`). Write: the outage shows there (breaker, `exhausted`); refused requests are not counted one by one.
- **Rollback (the story's note is only partly true).** 0.6.0 stores in libSQL; this tree stores in PostgreSQL (`docs/decisions.md:66`: no way back for new data). So:
  - Journal, true for 0.6.0: every line carries the five keys, null included (`audit_journal.py:146-159`); `v0.6.0` `_decode` raises on an unknown key and `_load` leaves the whole file (`held_back_files` +1), the last line included.
  - "Leftover `open` rows count as failed attempts" applies only to a build that reads the same PostgreSQL database without PRD-025 (`e0ac8b3:app/db/database.py:2111`, which still reports 0.6.0). The 0.6.0 tag never sees those rows. Say both.
  - Steps: stop new traffic; wait until `/storage/status` on **every** instance shows `journal.entries`, `held_back_entries`, `held_back_files` = 0; then swap. To the 0.6.0 tag: it uses the old libSQL database; rows written since the move stay in PostgreSQL (`pg_dump` first).
  - `success_rate` dips while a stream is open (0.7 behaviour, `success=0`): put it in `api.md` `/stats`, not only in rollback.
- **`docs/decisions.md`: no entry.** Its scope is "one entry per architecture change" with options and evidence; PRD-025 changes no architecture, and its decisions are in the PRD.
- **Voice:** plain, short sentences. Do not write "Ten of them" or "25 rules" in `features.md`/`roadmap.md` (guard). Do not add a row to the nine-setting MCP table in `features.md` (guard counts it).

## Figures (copy exactly; date 2026-12-27)

- **First token** (Windows 11 dev box, container inside the Docker Desktop network, PostgreSQL 17.11, `fsync=on`, 50 and 200 runs x 3): median paired cost about 30 ms; added p95 35 to 43 ms; budget (p95 of one insert + 2 ms) 65 to 68 ms: met, inside the noise. One insert: median about 36 ms. From the Windows host over the port forward: added p95 51 ms against 50: missed by 1 ms, inside the noise. It is one durable commit, so it follows the disk; says nothing about another host.
- **T4 window** (paused local server, one instance, 20 journaled rows, five recoveries): 0.3 to 6.8 s, median 2.1 s. Mostly what is left of the breaker's 10 s open period; grows with the backlog.
- **Kill mid-stream:** 40 of 40 leave one `open` row with the switch on (`incomplete` after the sweep); none with it off.

## Skills In Use

None apply.

## Sentences made false (or incomplete enough to mislead)

| File:line | Now says | Replacement |
|---|---|---|
| `docs/deployment.md:201` | audit writes are all `ON CONFLICT(write_id) DO NOTHING` | They are, except a stream's closing write, which overwrites its own `open`/`incomplete` row and nothing else |
| `docs/deployment.md:213` | post-start failure "today that case is not reachable" | Reachable for a real-time stream with write-ahead on: role chunk, `storage_unavailable` error, `[DONE]`, no content. Also a close that can be neither committed nor journaled (error, no `[DONE]`; the row stays `open`) |
| `docs/deployment.md:216` | the journal serves only the post-response write | Also a stream's `open` row, before its first release, and its close |
| `docs/deployment.md:223` | drainer writes one idempotent transaction each | Add: a journaled `closed` entry supersedes a pending `open` one |
| `docs/deployment.md:229-237` | "What is still not covered" | Rewrite (Task 1) |
| `docs/features.md:284` | stalled connection ends only by the driver, "no read timeout"; | It ends by the statement timeout plus 1 s (about 6 s); `AUDIT_WRITE_DEADLINE_SECONDS` journals the row sooner. Keep the rest of the list |
| `docs/features.md:361` | reasoning "never persisted" | Its text is never persisted; its hash and length are |
| `docs/features.md:365` | a crash mid-stream leaves released text unrecorded | True only with write-ahead off (the default). On: an `open` row exists before the first byte, later `incomplete` |
| `docs/api.md:256` | `reasoning_shown` only | Add that `reasoning_hash`/`reasoning_chars` are the evidence; an `open`/`incomplete` row can be `true` with both null |
| `docs/api.md:307` | `outcome` null when denied and not forwarded | Also an allowed, forwarded call whose outcome update failed: "outcome not recorded" (H8) |
| `docs/roadmap.md:37` | not covered: "and a stalled driver call" | A stalled call is journaled with `AUDIT_WRITE_DEADLINE_SECONDS` |
| `docs/roadmap.md:45` | PRD-025 "draft with no stories yet" | Task 5 |
| `docs/roadmap.md:66,95` | write-ahead and discovery rows unticked | Task 5 |
| `.env.example:318` | discovery row for `tools/list` only | `tools/list` and `prompts/get` |

`README.md`: nothing is false. `docs/configuration.md` has no false sentence; it lacks the four rows.

## Files to Change

| File | Action | Purpose |
|---|---|---|
| `docs/deployment.md` | UPDATE | inventory, turn it on, rollback, figures, false sentences |
| `docs/features.md` | UPDATE | behaviour of the four settings |
| `docs/api.md` | UPDATE | fields, filter, endpoint, counters, SSE event |
| `docs/configuration.md`, `.env.example` | UPDATE | four settings |
| `docs/roadmap.md` | UPDATE | ticks |
| `README.md` | UPDATE | one pointer sentence |

## Tasks

### Task 1: `docs/deployment.md`
- Turn the bold lead at line 229 into `#### What is still not covered` (gives the anchor). Under it a table: #, hole, status, switch, reason, one row each for H1-H11. Lead sentence: "With the default settings H1, H2, H4 and H6 are open." H1-H2: closed by `AUDIT_STREAM_WRITE_AHEAD`. H3: closed, no switch (failure row `internal error after the upstream call: <ClassName>`, `query_pipeline.py:822,1920`). H4: closed for the record by the deadline; the call still ends by itself. H5: narrowed (hash, length, no switch). H6: closed by `MCP_AUDIT_DISCOVERY`. H7-H11: accepted, reasons from PRD 6.1 (H7 with the T4 window and D12; H9 as above).
- Keep the existing non-inventory bullets (stall timing, Windows connect, `delete_chat_session`, four chat UI calls, encryption, no failover... the last is stale since PRD-022: say failover needs `PROVIDER_CHAINS_FILE`, link Provider outages). Merge the T4 and `down -v` bullets into H7/H11.
- Add "Limits of what is closed", each with its reason: long live stream reads `incomplete` until it closes; `open`/`incomplete` may say `reasoning_shown` with no hash; digest covers names and descriptions, not `inputSchema`; deadline expiry plus failed journal append: request refused, abandoned insert may still land as success, so a retry can be held as duplicate; refused write-ahead spends uncharged upstream tokens; fault after the success row leaves `success=1`; `[DONE]` follows the write-ahead refusal only; last-resort row has no tokens, response or PII fields (STORY-007); turning write-ahead off stops the sweep, so `open` rows stay.
- `#### Turn on audit completeness`: table switch / recommended (`true`, `2`, `true`; stale 3600, above your longest stream) / cost / watch. Costs: first-token figures; deadline: a journaled row (`audit_id: null`), journal space, abandoned writes hold a thread and connection until they end (`audit_deadline.py`), never the MCP pre-forward write; discovery: one insert per `tools/list`/`prompts/get`, fail closed (`-32603`, nothing sent), never journaled, not usage-limited, no retention. Watch `stream_rows_opened/closed/swept`, `audit_writes_stalled`, `journal.entries`, `held_back_*`; per process, reset on restart. Sweep: boot and every 60 s, only while write-ahead on. Multi-instance: same settings everywhere; an instance with write-ahead on may sweep any instance's rows; stale age above the longest stream of any instance; a recreated instance's cut streams become `incomplete`; a journaled `open` row is visible only once drained.
- Restate the kill figure in the H1 row.
- `#### Rolling back from 0.7`: as in Design Decisions.
- Line ~41-55: one sentence: five new `audit_logs` columns (hash, not reasoning text; `stream_owner` is `host:pid`) and the `mcp_discovery` table, no retention.
- Fix lines 201, 213, 216, 223.

### Task 2: `docs/features.md`
- Real-time delivery (315-381): paragraph "Write-ahead row" (before first content or reasoning; commit or journal fsync, else nothing leaves; `open` → `closed`/`incomplete`; sweep), one sentence with median cost linking to deployment; reasoning hash and length (no switch); fix 361, 365; Audit paragraph 376 adds `stream_state`, `OPEN`/`INCOMPLETE` marks in the Register.
- Database outages: fix 284, add the deadline in one sentence, link.
- MCP "Operating it" (~1070): discovery bullet (methods, stored: servers, counts, catalogue digest, prompt name, config digest; never description or instruction text; fail closed; `GET /audit/discovery`).

### Task 3: `docs/api.md`
- Line 3: add `GET /audit/discovery`.
- `GET /audit`: four fields plus `stream_owner` in example and a field table; key absent without `audit:read:all` (`schemas.py:366-386`); `?stream_state=open|closed|incomplete`, anything else 422 (`admin.py:47,63`); `success` is false while open.
- New `### GET /audit/discovery` after `/audit/actions`: permissions as `/audit`; `limit` 1-500 default 100, `user_id`, `method=tools/list|prompts/get`, `since` (ISO-8601 date or timestamp; else 422 `since must be an ISO-8601 date or timestamp`); example from PRD 10 plus `id`…`mcp_config_digest` (`schemas.py:474-496`); `total` counts all matches (`admin.py:275-350`).
- `/stats`: `success_rate` dips while a stream is open; open rows are not failed attempts.
- `/storage/status`: four counters in the example (`storage_counters.py:53-57`) and one bullet.
- `/v1` streamed and errors (506-605): the write-ahead `storage_unavailable` event followed by `[DONE]` (`v1.py:440-446`); table row 596 adds "or a stream's write-ahead row could not be recorded".
- Fix 256, 307.

### Task 4: `docs/configuration.md`, `.env.example`, `README.md`
- Rows after `AUDIT_BUFFER_MAX_BYTES` (line 40) for the three audit settings and after `MCP_ALLOWED_ORIGINS` for `MCP_AUDIT_DISCOVERY`: `| NAME | No | \`default\` | purpose, validation |` with defaults `false`, `3600`, `0`, `false`.
- `.env.example` 318-320, 366-377: fix `prompts/get`; add one cost/recommendation line each, linking nothing new.
- `README.md` after line 230: one sentence: audit completeness switches, off by default, link `docs/deployment.md#turn-on-audit-completeness`.

### Task 5: `docs/roadmap.md`
- Add to Shipped: `[x] Audit completeness — PRD-025`, linking features and deployment, "three switches off by default". Remove line 45. Fix 37.
- Line 66: tick ("with `AUDIT_STREAM_WRITE_AHEAD`"). Line 95: tick ("with `MCP_AUDIT_DISCOVERY`"). Line 67 (reasoning store) stays open; add "only a hash and length are kept".
- Line 63 "Still not covered" list stays.

## Validation

Guards that exist: `test_mcp_docs.py` (settings rows, rule counts, relative links and `#anchor`s of `features`, `roadmap`, `configuration`, `api`, `README`), `test_semantic_docs.py`, `test_providers_docs.py`, `test_config.py` (`.env.example`). `test_version.py` is not affected. No guard covers `deployment.md` links, so run the same checker on every doc by hand:

```bash
cd "$WT_DIR" && export HARNESS_TEST_DATABASE_URL=$URL DATABASE_URL=$URL PYTHONUTF8=1
"$WT_PYTHON" -m pytest -q -p no:cacheprovider tests/test_mcp_docs.py tests/test_semantic_docs.py tests/test_providers_docs.py tests/test_config.py
"$WT_PYTHON" -c "from tests.test_mcp_docs import _broken_links as b, ROOT; [print(p.name, b(p)) for p in [*sorted((ROOT/'docs').glob('*.md')), ROOT/'README.md']]"
```

Every list must be empty. Then `git diff --stat` shows only the files above plus story, plan, report, index.

## End-to-End Tests

- [ ] None: no code changes. Re-read each new claim against the cited `file:line`.

## Acceptance Criteria → Tasks → Tests

| AC | Task(s) | Proof |
|---|---|---|
| AC1 inventory, T4 window, long stream | 1 | review; link check |
| AC2 settings, fields, endpoint, counters, event, cost | 2, 3, 4 | `test_config.py`, `test_mcp_docs.py`, review |
| AC3 roadmap | 5 | review; link check |
| AC4 guards and links | all | the two commands above |

## Risks

- Claims drifting from the code: cite and re-open each line.
- The rollback note contradicts the orchestrator's earlier wording: follow the code, report it.
