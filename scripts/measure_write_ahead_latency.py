"""What write-ahead costs the first content chunk, measured rather than argued about.

PRD-025 STORY-014, for the Section 11 quality indicator and Risk 2 (OD1): with
`AUDIT_STREAM_WRITE_AHEAD` on, the p95 time to the first content chunk may grow by
at most the p95 of one `insert_audit_log` plus 2 ms. Like
`scripts/measure_stream_gate_latency.py` it *records* numbers and asserts no latency.

`run_conversation` is driven with a scripted upstream (no model call; a fixed small
delay) and a sink that timestamps the first content chunk. Each iteration takes, in an
order rotated per iteration so all three see the same conditions:

    off     -- request start to first content chunk, the switch off
    on      -- the same with the switch on (the `open` row is recorded first)
    insert  -- one `insert_audit_log` of that `open` row under a new key

The verdict is the PRD's: `added = p95(on) - p95(off)` against `p95(insert) + 2 ms`,
taken as the median over the repetitions. The per-iteration difference (on minus off,
same iteration) is printed beside it and decides nothing.

PII redaction is off in both arms: the analyzer's jitter is common to both and much
larger than the 2 ms allowance, and the write measured is the same.

**Database.** The server is named by `--database-url` (default:
$HARNESS_TEST_DATABASE_URL). `DATABASE_URL` and `.env` are never read as the target,
and without one of the two the script exits 2 before connecting. On that server it
creates a database of its own, `harness_write_ahead_latency_<hex>`, and drops it on
exit; it deletes no rows. The role must be allowed to create databases. A killed run
can leave that database behind.

**Running it.** A figure is representative only on a durable server (`fsync=on`); the
report says so when it is not. On the host, against a throwaway durable server:

    docker run -d --name harness-pg-bench -p 127.0.0.1:<port>:5432 -e POSTGRES_PASSWORD=harness \\
      -e POSTGRES_DB=harness_test \\
      postgres:17.11@sha256:ff87138949ad9a46f32ff23bd6852b52ce024a13dffe9b4087be98292cdd3b4f
    python scripts/measure_write_ahead_latency.py \\
      --database-url postgresql://postgres:harness@127.0.0.1:<port>/harness_test

Inside the Docker network, as `scripts/test-db-in-network.sh` does (no host port
forwarding between the application and the server):

    docker network create harness-test-net        # if it does not exist
    docker network connect harness-test-net harness-pg-bench
    docker compose build harness-ai
    docker run --rm --network harness-test-net "$(docker compose config --images harness-ai)" \\
      python scripts/measure_write_ahead_latency.py \\
      --database-url postgresql://postgres:harness@harness-pg-bench:5432/harness_test \\
      --host-label <host>

Usage:  python scripts/measure_write_ahead_latency.py --database-url URL
        [--runs 50] [--reps 3] [--delay-ms 5] [--host-label NAME]
"""

import argparse
import contextlib
import dataclasses
import math
import os
import platform
import secrets
import shutil
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Iterator, Mapping, Optional, Sequence
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# `app.config.settings` is built at import and DATABASE_URL has no default, so the
# environment gets one *before* the first `app.` import. It is assigned, not
# defaulted, and names nothing that can be reached: a shell or a `.env` that points
# at a live database must not be what an unconfigured call writes to. `main` sets the
# run's own database. Do not "tidy" the imports above this.
_PLACEHOLDER_URL = "postgresql://nobody@127.0.0.1:1/unset"
os.environ["DATABASE_URL"] = _PLACEHOLDER_URL
os.environ.setdefault("OPENROUTER_API_KEY", "measurement-stub-key")
os.environ.setdefault("ADMIN_TOKEN", "measurement-admin-token")

import psycopg  # noqa: E402

from app.config import Settings, settings  # noqa: E402
from app.db import database  # noqa: E402
from app.db.errors import StorageError  # noqa: E402
from app.db.models import AuditLog, User  # noqa: E402
from app.models.messages import Message  # noqa: E402
from app.models.schemas import QuerySuccessResponse  # noqa: E402
from app.services import audit_logger, authz, provider_registry  # noqa: E402
from app.services.identity import Identity, hash_token  # noqa: E402
from app.services.query_pipeline import run_conversation  # noqa: E402
from app.services.upstream import Finish, TextDelta, UsageReport  # noqa: E402

ARMS = ("off", "on", "insert")
#: Section 11: added p95 <= insert p95 + this.
_ALLOWANCE_MS = 2.0
#: Fewer runs than this and no verdict is given.
_MIN_RUNS = 50
_WARMUP = 3
_USER_ID = "bench"
_MODEL = "bench/model"
_REGISTRY = """
version: 1
default_model: bench/model
providers:
  - name: bench
    label: Bench
    type: openai_compatible
    base_url: http://127.0.0.1:9/v1
    insecure_http: true
    estimate_chars_per_token: 1
    models:
      - id: bench/model
        upstream: bench-model
        capabilities: {streaming: true}
"""
#: Set over the code defaults for the run, and printed with the figures.
_PINNED = {
    "DB_BOOTSTRAP_ENABLED": True,
    "STREAMING_ENABLED": True,
    "USAGE_LIMITS_ENABLED": True,
    "USAGE_REQUESTS_PER_MINUTE": "*=1000000",
    "USAGE_DAILY_TOKEN_BUDGET": "*=1000000000",
    "AUDIT_WRITE_DEADLINE_SECONDS": 0,
    "DUPLICATE_SEMANTIC_MODE": "off",
    "PII_REDACTION_ENABLED": False,
}


class Unusable(RuntimeError):
    """A run that did not take the path being measured: the numbers would mean nothing."""


# --------------------------------------------------------------------------
# Figures: pure, no database
# --------------------------------------------------------------------------


def percentile(values: Sequence[float], q: float) -> float:
    """Nearest-rank: sorted[ceil(q * n) - 1]."""
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))]


@dataclasses.dataclass(frozen=True)
class Verdict:
    word: str
    inside_noise: bool
    added: tuple[float, ...]
    margins: tuple[float, ...]


def verdict(reps: Sequence[tuple[float, float, float]], runs: int) -> Verdict:
    """The target of Section 11 over `reps` of `(off_p95, on_p95, insert_p95)` in ms.

    MET when the median margin (added p95 minus the budget) is not above zero. The
    result is inside the noise when the margins spread at least as wide as that
    median is far from zero, which includes repetitions that disagree.
    """
    added = tuple(on - off for off, on, _ in reps)
    margins = tuple(
        extra - (insert + _ALLOWANCE_MS) for extra, (_, _, insert) in zip(added, reps)
    )
    middle = statistics.median(margins)
    inside_noise = max(margins) - min(margins) >= abs(middle)
    if runs < _MIN_RUNS:
        word = f"NOT A MEASUREMENT (fewer than {_MIN_RUNS} runs)"
    else:
        word = "MET" if middle <= 0 else "MISSED"
    return Verdict(word, inside_noise, added, margins)


def _line(label: str, values: Sequence[float]) -> str:
    return (
        f"    {label:<7} n={len(values):<5} p50={percentile(values, .5):8.2f} ms  "
        f"p95={percentile(values, .95):8.2f} ms  max={max(values):8.2f} ms"
    )


def _block(title: str, samples: Mapping[str, Sequence[float]]) -> list[str]:
    off, on, insert = (percentile(samples[arm], .95) for arm in ARMS)
    paired = [b - a for a, b in zip(samples["off"], samples["on"])]
    return [
        f"  {title}",
        *(_line(arm, samples[arm]) for arm in ARMS),
        f"    added p95 (p95 on - p95 off) = {on - off:.2f} ms; "
        f"budget (p95 insert + {_ALLOWANCE_MS:g}) = {insert + _ALLOWANCE_MS:.2f} ms",
        f"    paired on - off, same iteration: median = {statistics.median(paired):.2f} ms; "
        f"p95 = {percentile(paired, .95):.2f} ms",
    ]


def report(
    samples: Sequence[Mapping[str, Sequence[float]]],
    delay_ms: float,
    facts: Mapping[str, str],
) -> str:
    """The text of one run: `samples` holds one `{arm: [ms]}` per repetition, the
    lists in iteration order. ASCII only."""
    runs = len(samples[0]["off"])
    reps = [tuple(percentile(rep[arm], .95) for arm in ARMS) for rep in samples]
    result = verdict(reps, runs)
    pooled = {arm: [v for rep in samples for v in rep[arm]] for arm in ARMS}

    lines = [
        "Write-ahead: time to the first content chunk (PRD-025 STORY-014)",
        f"host: {facts['host']} ({facts['system']}, Python {facts['python']})",
        f"server: PostgreSQL {facts['server_version']}; fsync={facts['fsync']}; "
        f"synchronous_commit={facts['synchronous_commit']}; "
        f"full_page_writes={facts['full_page_writes']}",
        f"runs: {runs} per arm x {len(samples)} repetitions, interleaved, "
        f"{_WARMUP} warm-up iterations discarded; upstream delay {delay_ms:g} ms",
        "settings: " + " ".join(f"{name}={value}" for name, value in _PINNED.items()),
        "off/on = request start to first content chunk; insert = one insert_audit_log",
    ]
    for number, rep in enumerate(samples, 1):
        lines += _block(f"repetition {number}", rep)
    lines += _block("pooled", pooled)
    lines += [
        f"added p95 over {len(samples)} repetitions: "
        f"median = {statistics.median(result.added):.2f} ms; "
        f"min = {min(result.added):.2f} ms; max = {max(result.added):.2f} ms",
        f"target: added p95 <= insert p95 + {_ALLOWANCE_MS:g} ms; margin (added - budget): "
        f"median = {statistics.median(result.margins):.2f} ms; "
        f"min = {min(result.margins):.2f} ms; max = {max(result.margins):.2f} ms",
    ]
    last = f"verdict: {result.word}"
    if result.inside_noise:
        last += " (inside the noise)"
    if facts["fsync"] != "on":
        last += f" -- NOT REPRESENTATIVE: fsync={facts['fsync']}"
    lines.append(last)
    return "\n".join(lines).encode("ascii", "backslashreplace").decode("ascii")


def target_url(args_url: Optional[str], env: Mapping[str, str]) -> str:
    """The server this run was told to use. `DATABASE_URL` is deliberately not one."""
    url = args_url or env.get("HARNESS_TEST_DATABASE_URL")
    if not url:
        raise ValueError(
            "No test server named. Pass --database-url or set HARNESS_TEST_DATABASE_URL "
            "(DATABASE_URL and .env are not used)."
        )
    return url


# --------------------------------------------------------------------------
# The measured world
# --------------------------------------------------------------------------


@contextlib.contextmanager
def _own_database(server_url: str) -> Iterator[tuple[str, str]]:
    """`(url, name)` of a new, empty database on that server, dropped on the way out.

    No localhost rule, unlike scripts/measure_mcp_latency.py: the in-network run
    names the server by its container name (PRD-025 Section 11).
    """
    parts = urlsplit(server_url)
    name = f"harness_write_ahead_latency_{secrets.token_hex(4)}"
    with psycopg.connect(server_url, autocommit=True) as server:
        server.execute(f"CREATE DATABASE {name}")
        try:
            yield parts._replace(path=f"/{name}").geturl(), name
        finally:
            server.execute(f"DROP DATABASE {name} WITH (FORCE)")


def _server_facts(database_url: str, name: str) -> dict[str, str]:
    with psycopg.connect(database_url, autocommit=True) as conn:
        # A `dbname=` in the URL's query would win over the path set above.
        if conn.execute("SELECT current_database()").fetchone()[0] != name:
            raise Unusable("the URL does not lead to the database created for the run")
        return {
            setting: conn.execute(f"SHOW {setting}").fetchone()[0]
            for setting in ("server_version", "fsync", "synchronous_commit", "full_page_writes")
        }


def _configure(workdir: Path, database_url: str) -> Identity:
    """Settings, registry, schema and a bench identity for the run."""
    # Code defaults and the shell's environment only: whatever `.env` set at import
    # (switches, provider files, keys) is overwritten.
    fresh = Settings(_env_file=None, DATABASE_URL=database_url)
    for field in Settings.model_fields:
        setattr(settings, field, getattr(fresh, field))
    for field, value in _PINNED.items():
        setattr(settings, field, value)
    registry = workdir / "providers.yaml"
    registry.write_text(_REGISTRY, encoding="utf-8")
    settings.PROVIDERS_FILE = str(registry)
    provider_registry.load()
    authz.ROLE_PERMISSIONS = {
        "user": {authz.PERMISSION_QUERY_SUBMIT, authz.PERMISSION_STREAM_REALTIME}
    }
    database.init_db()
    database.insert_user(
        User(user_id=_USER_ID, role="user", token_hash=hash_token(secrets.token_hex(16)))
    )
    return Identity(user_id=_USER_ID, role="user")


class _FirstContent:
    """A `DeliverySink` that keeps the instant of the first content chunk."""

    def __init__(self):
        self.first: Optional[float] = None

    def stage(self, name) -> None:
        pass

    def phase(self, name, action_kind=None) -> None:
        pass

    def content(self, text: str) -> None:
        if self.first is None:
            self.first = time.perf_counter()

    def reasoning(self, text: str) -> None:
        pass

    def committed(self, completion_id: str) -> None:
        pass


def _no_buffered_call(*args, **kwargs):
    raise Unusable("the request took the buffered path")


class _Bench:
    """One arm at a time, each checked for having taken the path it stands for."""

    def __init__(self, identity: Identity, delay_ms: float):
        self._identity = identity
        self._delay = delay_ms / 1000
        self._written: list[AuditLog] = []
        self.open_row: Optional[AuditLog] = None

    def recording(self, insert):
        def wrapped(entry: AuditLog) -> int:
            self._written.append(entry)
            return insert(entry)

        return wrapped

    def _upstream(self, messages, model, api_key, **kwargs):
        time.sleep(self._delay)
        yield TextDelta("A scripted answer. ")
        yield TextDelta("Its second half.")
        yield Finish("stop")
        yield UsageReport(prompt_tokens=3, completion_tokens=4, total_tokens=7)

    def _request(self, write_ahead: bool) -> float:
        settings.AUDIT_STREAM_WRITE_AHEAD = write_ahead
        self._written.clear()
        sink = _FirstContent()
        # A new prompt each time, or the duplicate check answers instead.
        prompt = f"measure {uuid.uuid4().hex}"
        started = time.perf_counter()
        result = run_conversation(
            self._identity,
            [Message("user", prompt)],
            "bench",
            _MODEL,
            None,
            call_openrouter=_no_buffered_call,
            stream_upstream=self._upstream,
            ingress="v1",
            streamed=True,
            sink=sink,
        )
        if sink.first is None or not isinstance(result, QuerySuccessResponse):
            raise Unusable(f"the request was not answered: {type(result).__name__}")
        opened = [entry for entry in self._written if entry.stream_state == "open"]
        if len(opened) != int(write_ahead):
            raise Unusable(
                f"{len(opened)} open rows with write-ahead {'on' if write_ahead else 'off'}"
            )
        if opened:
            self.open_row = opened[0]
        return (sink.first - started) * 1000

    def _insert(self) -> float:
        entry = dataclasses.replace(
            self.open_row, write_id=uuid.uuid4().hex, request_id=str(uuid.uuid4())
        )
        started = time.perf_counter()
        database.insert_audit_log(entry)
        return (time.perf_counter() - started) * 1000

    def iteration(self, index: int) -> dict[str, float]:
        turn = index % len(ARMS)
        work = {
            "off": lambda: self._request(False),
            "on": lambda: self._request(True),
            "insert": self._insert,
        }
        return {arm: work[arm]() for arm in ARMS[turn:] + ARMS[:turn]}

    def warm_up(self) -> None:
        # The first `on` request supplies the row the insert arm repeats.
        self._request(True)
        for index in range(_WARMUP):
            self.iteration(index)


def _measure(bench: _Bench, runs: int, reps: int) -> list[dict[str, list[float]]]:
    real_insert = audit_logger.insert_audit_log
    audit_logger.insert_audit_log = bench.recording(real_insert)
    try:
        bench.warm_up()
        samples = []
        for _ in range(reps):
            taken: dict[str, list[float]] = {arm: [] for arm in ARMS}
            for index in range(runs):
                for arm, value in bench.iteration(index).items():
                    taken[arm].append(value)
            samples.append(taken)
        return samples
    finally:
        audit_logger.insert_audit_log = real_insert


def _run(server_url: str, args: argparse.Namespace) -> str:
    workdir = Path(tempfile.mkdtemp(prefix="harness-write-ahead-"))
    try:
        with _own_database(server_url) as (database_url, name):
            facts = _server_facts(database_url, name)
            try:
                identity = _configure(workdir, database_url)
                samples = _measure(_Bench(identity, args.delay_ms), args.runs, args.reps)
            finally:
                if settings.DATABASE_URL == database_url:
                    database._renew_pool()
                provider_registry.reset()
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    node = platform.node()
    facts.update(
        host=f"{args.host_label} (node {node})" if args.host_label else node,
        system=f"{platform.system()} {platform.release()}",
        python=platform.python_version(),
    )
    return report(samples, args.delay_ms, facts)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure what AUDIT_STREAM_WRITE_AHEAD adds to the time to the first content "
            "chunk (PRD-025 STORY-014). Records numbers; asserts none."
        )
    )
    parser.add_argument(
        "--database-url",
        help="a PostgreSQL test server, as a role that may create databases "
        "(default: $HARNESS_TEST_DATABASE_URL; DATABASE_URL is never used)",
    )
    parser.add_argument("--runs", type=int, default=_MIN_RUNS, help="timed runs per arm (default 50)")
    parser.add_argument("--reps", type=int, default=3, help="repetitions of --runs (default 3)")
    parser.add_argument("--delay-ms", type=float, default=5.0, help="scripted upstream delay (default 5)")
    parser.add_argument("--host-label", help="name of the machine; in a container the node is its id")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.runs < 1 or args.reps < 1:
        parser.error("--runs and --reps must be at least 1")
    try:
        server_url = target_url(args.database_url, os.environ)
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    try:
        print(_run(server_url, args))
    except Unusable as exc:
        print(f"There is no report: {exc}", file=sys.stderr)
        return 1
    except (psycopg.Error, StorageError) as exc:
        # The class only: driver text can name the server and the user.
        print(f"There is no report, the database failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
