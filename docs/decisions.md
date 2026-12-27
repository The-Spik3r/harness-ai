# Architecture decisions

Why the harness is built the way it is: one entry per architecture change, with the problem, the options, the evidence and the price paid.

← Back to the [README](../README.md).

**Adding an entry.** Newest first, numbered in order. Copy the headings below: status, context, options, decision, benefits, costs, when to revisit. State measurements with the conditions they were taken under. When a later decision replaces an entry, change only its status and link the new one, so the original reasoning stays readable.

| # | Decision | Date | Status |
|---|---|---|---|
| [2](#2-postgresql-replaces-libsql--turso) | PostgreSQL replaces libSQL / Turso | 2026-12-27 | Accepted |
| [1](#1-turso-libsql-replaces-the-local-sqlite-file) | Turso (libSQL) replaces the local SQLite file | 2026-09-02 | Superseded by 2 |

---

## 2. PostgreSQL replaces libSQL / Turso

**Status:** accepted, 2026-12-27. Replaces [decision 1](#1-turso-libsql-replaces-the-local-sqlite-file).

### Context

Every request reads and writes the database several times: identity, usage limits, duplicate check, token charge and audit row. The audit row is the product's main promise, and with the libSQL driver (`libsql==0.1.11`) it had two defects:

1. **A slow database call froze the whole process.** The driver keeps Python's global lock while it waits for the server, so no other thread runs, not even a health check. No timeout set in the application could cut the call short.
2. **A row reported as saved could be lost.** All threads shared one client, and so one transaction. If one thread rolled back, another thread's pending row went with it, and that thread's commit still succeeded.

Writes also did not scale. Threads committed one at a time, at about 5 commits per second in our test setup however many there were.

### Options

| Option | Why it was or was not chosen |
|---|---|
| Keep libSQL and put a lock around each transaction | Fixes the lost row. The freeze stays, because it is inside the driver, and writes stay serial. |
| Keep libSQL in a separate process | Would isolate the freeze, but adds a service of our own to build and operate, and writes still do not scale. |
| **PostgreSQL 17 with psycopg 3** | Chosen. Each unit of work gets its own connection and transaction, and the driver releases the global lock while it waits. |

### Evidence

Before and after, through the application's own code, on one Windows machine with Docker Desktop, default durability on both servers and a stub model provider. The absolute times belong to that machine. Method, sample sizes and commands: [evaluation](../.agents/spikes/postgres-evaluation.md).

| Measure | libSQL | PostgreSQL |
|---|---|---|
| `POST /query`, 1 client, median | 809 ms | 356 ms |
| `POST /query`, 16 clients at once, median | 8.7 s | 0.81 s |
| Requests per second, 16 clients | 1.7 | 19.7 |
| Audit commits per second, 32 threads | 5.1 | 441 |
| Admin summary over 50,000 rows, median | 227 ms | 157 ms |
| Process frozen while the database was paused for 12 s | 12.0 s | 0.01 s |
| Rows reported as saved but lost, in 5 forced attempts | 5 | 0 |

### Benefits

- **The audit trail is trustworthy under concurrency**: a commit that succeeds means the row is there.
- **A database problem stays contained.** Only the calls that need the database wait, and they end with a clear error after a timeout (about 6 s by default) instead of stopping everyone.
- **More users per instance**, because commits from different threads run at the same time.
- **Failures are easier to classify.** PostgreSQL returns standard error codes, where the libSQL driver only gave message texts to match, so the code knows more reliably when a retry is safe.
- **Upgrades are safer**: schema changes run in one transaction, and two instances starting together take turns.
- **Standard tools**: `pg_dump`, `psql`, and a choice of managed providers.
- **Room to grow**: vector search for semantic duplicates, partitions for audit retention and row-level security are available. None is in use today.

### Costs

- **We run the database now.** Backups are the operator's job, and `docker compose down -v` deletes the data. See [Backup and restore](deployment.md#backup-and-restore).
- **Connections are a budget**: up to 36 per instance against the server's default of 100, so a third instance needs one of the two limits changed.
- **Races became visible.** One shared connection used to hide them. The ones we found are closed and tested in `tests/test_db_concurrency.py`. One known gap remains from before: two identical requests at the same instant can both reach the provider.
- **There is no way back for new data.** Rows written to PostgreSQL are not copied to libSQL.
- **Small behaviour changes**: a connection lost during a commit leaves its outcome unknown, so usage counters are not retried then; and NUL characters in text are stored as `U+FFFD`.

### When to revisit

- Backups and upgrades become a burden: move to a managed PostgreSQL. Only `DATABASE_URL` changes.
- Three or more instances: size the connection limits, or test a pooler such as PgBouncer. It has not been tested.

Not verified when this was decided: a remote server over TLS, and hours of continuous load.

---

## 1. Turso (libSQL) replaces the local SQLite file

**Status:** superseded by [decision 2](#2-postgresql-replaces-libsql--turso). Decided 2026-09-02 in [PRD-007](../.agents/PRDs/PRD-007-turso-migration/PRD.md); this entry was written afterwards, from that document.

### Context

All state lived in one SQLite file on a Docker volume. It belonged to one container on one host, had no managed backup, and could not be shared safely by instances on different hosts.

### Decision and benefits

Move to Turso, a database reached over the network that speaks SQLite's SQL. The queries and the schema carried over almost unchanged, several instances could share one database, and backups came with the service.

### Costs

Every query became a network round trip, and the application depended on a young driver. The test of that driver covered its behaviour call by call, not many threads writing at once, which is where the two defects behind decision 2 were found.
