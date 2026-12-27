---
topic: storage backend
date: 2026-12-26
conclusion: >
  PostgreSQL (psycopg 3, default durability) is better than libSQL (libsql==0.1.11) on the two defects that
  motivated the question: a write or a stalled server no longer freezes the process (longest heartbeat gap
  17 ms against 10 s with 32 writers), and one thread's rollback no longer discards another's row (0 of 5 lost
  against 5 of 5). Commits are about 4 times faster alone and throughput with 32 writers is about 67 times higher.
  The admin summary, as first translated, was about 16 % slower.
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
