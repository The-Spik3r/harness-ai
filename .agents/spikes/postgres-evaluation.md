---
topic: storage backend
date: 2026-12-26
conclusion: >
  PostgreSQL (psycopg 3, default durability) is better than libSQL (libsql==0.1.11) on the two defects that
  motivated the question: a write or a stalled server no longer freezes the process (longest heartbeat gap
  17 ms against 10 s with 32 writers), and one thread's rollback no longer discards another's row (0 of 5 lost
  against 5 of 5). Commits are about 4 times faster alone and throughput with 32 writers is about 67 times higher.
  Through the application, one `/query` takes 356 ms instead of 809 ms, and 16 at once 0.8 s instead of 8.7 s.
  The admin summary was 16 % slower as first translated and is about 30 % faster since it counts in one scan.
---

# PostgreSQL as the storage backend: evaluation

## Phase 1: raw drivers, before any implementation

Script: `scripts/bench_storage.py --mode raw` (its docstring says how each measure works).

| Item | Value |
|---|---|
| Host | Windows 11, Docker Desktop (16 CPUs, 19.5 GB for the VM), Python 3.12.10; client on the host, both servers behind Docker's port forwarding |
| libSQL | `ghcr.io/tursodatabase/libsql-server@sha256:6dd3eb27...3a67`, `libsql==0.1.11`, one client shared by every thread, as the app does |
| PostgreSQL | `postgres:17.11@sha256:ff871389...3b4f`, `psycopg==3.3.11` (binary), one connection per thread, `fsync=on`, `synchronous_commit=on` |
| Storage | one named Docker volume each |
| Method | writes: 3 rounds of 10 s per backend, alternating, after a discarded 3 s round; reads: 3 alternating rounds after 5 warm-up calls. Nothing else of this evaluation was running |

### a, b, c: one keyed audit insert plus commit

| Threads | Backend | N | p50 ms | p95 ms | max ms | commits/s (by round) | longest heartbeat gap |
|---|---|---|---|---|---|---|---|
| 1 | libSQL | 193 | 154.9 | 197.6 | 331 | 6.4 (6.4, 6.4, 6.2) | 331 ms |
| 1 | PostgreSQL | 832 | 34.0 | 51.2 | 143 | 27.6 (29.4, 26.1, 27.4) | 6 ms |
| 8 | libSQL | 188 | 785.9 | 3492 | 6950 | 6.2 (6.1, 6.4, 6.3) | 6332 ms |
| 8 | PostgreSQL | 3274 | 66.7 | 106.9 | 203 | 108.6 (110.8, 107.7, 107.4) | 9 ms |
| 32 | libSQL | 198 | 2290 | 7794 | 9975 | 6.6 (6.3, 6.6, 6.8) | 10055 ms |
| 32 | PostgreSQL | 13409 | 67.1 | 109.9 | 281 | 444.3 (432, 483, 418) | 17 ms |

libSQL's throughput does not grow with threads: every commit is one fsync and nothing else in the process runs
meanwhile. PostgreSQL's grows because concurrent commits share an fsync. The absolute times are this host's Docker
storage; an SSD server without Docker Desktop will be faster on both.

### c: server stopped (`docker pause`, 6 s, unpaused by another process), 3 runs each

| Backend | insert + commit took | longest heartbeat gap |
|---|---|---|
| libSQL | 6.3 / 6.3 / 6.3 s | 6.0 / 6.0 / 6.0 s |
| PostgreSQL | 6.1 / 6.1 / 6.1 s | 0.01 / 0.01 / 0.01 s |

With PostgreSQL only the calling thread waits. It still waits, which is measure f.

### d: lost row (A inserts and waits, B rolls back, A commits), 5 runs each

| Backend | A's commit | A's row there? |
|---|---|---|
| libSQL | "ok" 5 of 5 | **no, 5 of 5** |
| PostgreSQL | "ok" 5 of 5 | yes, 5 of 5 |

### e: reads, 50 000 audit rows, 200 users

| Read | N | libSQL p50 / p95 ms | PostgreSQL p50 / p95 ms |
|---|---|---|---|
| user by token hash | 1500 | 2.45 / 2.78 | 1.80 / 2.00 |
| duplicate lookup | 1500 | 2.53 / 2.84 | 1.79 / 1.99 |
| admin summary (16 figures, one statement) | 60 | **211.6 / 233.7** | 246.5 / 280.7 (slower) |

### f: does anything return control while the server is paused (6 s)?

| Setting | Call returned after | Result |
|---|---|---|
| libSQL `connect(timeout=1.0)` | 5.99 s | no; and the process froze 5.99 s |
| PostgreSQL, no setting | 5.99 s | no |
| `statement_timeout=2s` | 5.99 s | **no**: the server enforces it, and the server is what stopped |
| `tcp_user_timeout=2s` + keepalives | 5.99 s | **no**: the paused host's kernel still acknowledges packets |
| client deadline of 2 s on `Connection.wait` (execute) | 2.01 s | yes |
| client deadline of 2 s on `Connection.wait` (commit) | 2.01 s | yes; the outcome of the commit is unknown |
| `connect_timeout=2`, new connection | 2.00 s | yes |

So the implementation needs both: `statement_timeout` for a slow statement (the connection survives) and a client
deadline for a server that does not answer.

### Pool: `psycopg_pool==3.3.4` with the server refusing connections

`getconn(timeout=5)` returned after 5.00 s with `PoolTimeout: couldn't get a connection after 5.00 sec`, with
`reconnect_timeout` at 300 and at 0. A plain `psycopg.connect` fails with the cause (`Connection refused`) as soon as
the operating system reports it. PRD-018 6.6 requires a quick refusal, so the application has its own small pool
(`_Pool` in `app/db/database.py`).

**Decision:** better on freezing and on lost rows, so phase 2 went ahead.

## Phase 3: the application, before and after

`before` is `main` at 9d5f4dd on libSQL; `after` is this branch on PostgreSQL. Same host, containers, settings and
script; each part runs in a process of its own that imports the tree under test, alternating between the two, with
nothing else of this evaluation running. Both servers at default durability.

| Measure | N before / after | Before | After |
|---|---|---|---|
| `insert_audit_log`, 1 thread: p50 / p95 | 176 / 817 | 167 / 209 ms | 35 / 49 ms |
| commits/s, by round | | 5.7, 5.6, 6.2 | 27.7, 26.6, 27.2 |
| 8 threads: p50 / p95 | 161 / 3574 | 876 / 3487 ms | 66 / 86 ms |
| commits/s, by round | | 5.9, 5.0, 4.9 | 135, 110, 110 |
| 32 threads: p50 / p95 | 156 / 13307 | 2223 / 8138 ms | 69 / 88 ms |
| commits/s, by round | | 5.1, 5.1, 5.1 | 442, 439, 442 |
| longest heartbeat gap, 1 / 8 / 32 threads | | 0.31 / 7.3 / 10.1 s | 0.006 / 0.007 / 0.016 s |
| server paused 12 s: the call returned after | 3 / 3 | 12.4 s | 6.0 s, `StorageUnavailableError` |
| server paused 12 s: the process froze for | 3 / 3 | 12.0 s | 0.01 s |
| lost row: reported saved, and absent | 5 / 5 | 5 of 5 | 0 of 5 |
| `find_user_by_token_hash`, 50 000 rows: p50 / p95 | 1500 / 1500 | 2.49 / 2.81 ms | 1.81 / 2.05 ms |
| `find_duplicate_timestamp`: p50 / p95 | 1500 / 1500 | 2.55 / 2.89 ms | 1.83 / 2.07 ms |
| `summary_snapshot`: p50 / p95 | 60 / 60 | 227 / 255 ms | 157 / 172 ms |
| `POST /query`, 1 client: p50 / p95 | 72 / 167 | 809 / 1185 ms | 356 / 399 ms |
| `POST /query`, 16 clients: p50 / p95 | 131 / 1220 | 8689 / 10830 ms | 808 / 988 ms |
| requests/s, 16 clients, by round | | 1.5, 1.9, 1.8 | 19.9, 19.5, 19.7 |
| slowest `/health` during those 16 clients | | 3.4 s | 0.09 s |
| 69 `db` tests, wall time | 1 / 1 | 364.9 s | 18.9 s (10.1 s with `fsync=off`) |

No request or write failed on either side. `/query` ran with default settings (PII redaction on, usage limits on, the
limits raised so they never refused), one user per client, the stub provider answering at once, 50 000 audit rows. What
remains at 16 clients is mostly the process itself (Python, PII redaction), not the database.

Not measured: a server across a network, a Linux host without Docker Desktop, hours of continuous load, or a real provider.
On faster storage both sides will be faster and the ratio of the single-writer rows may differ; the freeze and the lost
row do not depend on the storage.

### Commands

```bash
docker run -d --name harness-libsql-bench -p 8130:8080 -e SQLD_NODE=primary -v harness-libsql-bench-data:/var/lib/sqld \
  ghcr.io/tursodatabase/libsql-server@sha256:6dd3eb276d9d3604e4a48ac4a999a2e267814732d57d7e94c04ba71482333a67
docker run -d --name harness-pg-bench -p 5433:5432 -e POSTGRES_PASSWORD=bench -v harness-pg-bench-data:/var/lib/postgresql/data \
  postgres:17.11@sha256:ff87138949ad9a46f32ff23bd6852b52ce024a13dffe9b4087be98292cdd3b4f
git archive 9d5f4dd | tar -x -C <main>
pip install -r requirements.txt libsql==0.1.11      # both drivers, in a venv of its own
python scripts/bench_storage.py --mode raw --out raw.json
python scripts/bench_storage.py --mode app --before <main> --parts writes,pause,lost,reads --out app.json
python scripts/bench_storage.py --mode app --before <main> --parts e2e --seconds 20 --out e2e.json
# the 69 tests, in <main> with HARNESS_TEST_LIBSQL_URL and here with HARNESS_TEST_DATABASE_URL
python -m pytest -q -m db tests/test_usage_storage.py tests/test_manage_users_cli.py tests/test_audit_stats_prd013.py tests/test_mcp_audit.py
```

## Possible later, not done

pgvector for the semantic tier, partitions or retention for `audit_logs`, row-level security, an index for the register's
order by timestamp, reads without an explicit transaction, PgBouncer.
