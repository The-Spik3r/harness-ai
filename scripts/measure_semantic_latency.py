"""What the semantic duplicate step costs a request, measured rather than argued about.

PRD-024 STORY-014, serving PRD section 11 ("p95 of step 4b <= 30 ms, one
lookup") and Risk 3. This is a spike: it *records* numbers and asserts none of
them, exactly as `scripts/measure_usage_latency.py` does. A wall-clock bound
asserted as pass/fail would be a flaky test on a loaded machine.

What is timed is step 4b's work and nothing else, `--runs` times per arm
(app/services/query_pipeline.py, `_semantic_step`):

    token_count(anchor) + embed(anchor)
      + find_semantic_candidates(user, context_hash, model_version, since, limit)
      + best_match(vec, candidates, threshold, anchor)

That is the model forward pass, the one lookup and the dot products over the
candidates, **not** the pipeline (no upstream call, no pattern scan, no audit
write). The three parts are also timed separately so the report says where the
cost sits.

**Arms.** `--counts` (default 0,10,200) is how many prior embedded rows the
caller has inside the window; 200 is `DUPLICATE_SEMANTIC_MAX_CANDIDATES`, the
worst case the lookup can return. Every candidate carries the probe's own veto
hash and a distinct vector, so `best_match` decodes and dots all N: no candidate
is cheaper than the next.

**Seeding goes through the pipeline's own insert path**: `audit_logger.log_query`
writes a plain success row (it passes the prior-query predicates) and
`database.insert_dedup_embedding` stores its embedding, exactly as
`_store_embedding` does. There is no raw INSERT. Each arm uses its own bench
user id (with a per-run nonce), and the lookup is scoped to that user and its
context hash, so no real row can match and no real user can see these.

**What is not timed.** Model load and the boot self-test (`warm_up`) are boot
cost, not request cost, and one full discarded run precedes the timed ones so
the first inference and the client's first round trip are not samples.

The script refuses a non-local `DATABASE_URL` unless told otherwise, and
deletes every row it wrote (`dedup_embeddings`, then `audit_logs`) on the way
out, also when a step raised. Nothing here is asserted as a latency bound, and a
Windows figure is not the CI/Linux container's.

Usage:

    python scripts/fetch_semantic_model.py       # once; the model is git-ignored
    python scripts/measure_semantic_latency.py
    python scripts/measure_semantic_latency.py --runs 50 --counts 0,10,200
    python scripts/measure_semantic_latency.py --database-url postgresql://postgres:harness@127.0.0.1:5433/harness_test
"""

import argparse
import math
import os
import platform
import statistics
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional, Sequence
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# `app.config.settings` is a module-level singleton built at import time, and
# DATABASE_URL has no default, so the endpoint has to be in the environment
# *before* the first `app.` import, not after argparse has run. Same bootstrap
# as scripts/measure_usage_latency.py:73-99, and the same warning: do not
# "tidy" the imports back above it.
_DEFAULT_ENDPOINT = "postgresql://postgres:harness@127.0.0.1:5433/harness_test"


def _database_url(argv: Optional[Sequence[str]]) -> str:
    """--database-url, else HARNESS_TEST_DATABASE_URL, else the dev server."""
    args = list(sys.argv[1:] if argv is None else argv)
    for index, item in enumerate(args):
        if item == "--database-url" and index + 1 < len(args):
            return args[index + 1]
        if item.startswith("--database-url="):
            return item.split("=", 1)[1]
    return os.environ.get("HARNESS_TEST_DATABASE_URL") or _DEFAULT_ENDPOINT


def _bootstrap_environment(argv: Optional[Sequence[str]] = None) -> str:
    endpoint = _database_url(argv)
    os.environ["DATABASE_URL"] = endpoint
    # Required by Settings() with no default; irrelevant to what is measured,
    # because no upstream call and no admin route is made.
    os.environ.setdefault("OPENROUTER_API_KEY", "measurement-stub-key")
    os.environ.setdefault("ADMIN_TOKEN", "measurement-admin-token")
    return endpoint


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]", "0.0.0.0"}


def _guard_local(endpoint: str, allow_remote: bool) -> None:
    if allow_remote:
        return
    host = urlsplit(endpoint).hostname or ""
    if host in _LOCAL_HOSTS:
        return
    raise SystemExit(
        f"Refusing to write to a non-local database: host {host!r}\n"
        "This script writes (and then deletes) audit_logs and dedup_embeddings "
        "rows. Point --database-url at the local PostgreSQL test server, or pass "
        "--allow-remote-database if you are certain."
    )


_ENDPOINT = _bootstrap_environment()

# As a program, the guard runs *here*, before the first `app.` import (Settings()
# would otherwise raise its own traceback for a remote URL without `sslmode`). When
# the tests import the module there is no command line to read, so it does nothing.
if __name__ == "__main__":
    _guard_local(_ENDPOINT, "--allow-remote-database" in sys.argv[1:])

from app.config import settings  # noqa: E402
from app.db import database  # noqa: E402
from app.services import audit_logger  # noqa: E402
from app.services.duplicate_checker import dedup_context_hash, dedup_parts  # noqa: E402
from app.services.semantic_duplicates import (  # noqa: E402
    MAX_WORDPIECES,
    SemanticMatch,
    best_match,
    encode_embedding,
    veto_fingerprint,
)
from app.services.semantic_model import MODEL_VERSION  # noqa: E402

#: The step's own budget (PRD-024 section 11): p95 of step 4b at or under this.
P95_TARGET_MS = 30.0

#: A typical anchor: one sentence, well under the 256-wordpiece window.
_PROBE = "could you please explain how the nightly backup job restores a deleted file"

_SUBJECTS = (
    "the nightly job", "our billing team", "a junior engineer", "the support desk",
    "this small service", "the mobile client", "my old laptop", "the build server",
    "a curious student", "the retail shop",
)
_VERBS = (
    "describes", "restores", "ignores", "summarises", "replaces", "monitors",
    "explains", "rewrites", "archives", "compares",
)
_OBJECTS = (
    "an unused folder", "the weekly report", "every broken link", "a stale cache",
    "the shared calendar", "a long meeting note", "the garden plan", "that quiet server",
    "a recipe for soup", "the travel budget",
)


def _seed_sentences(count: int) -> list[str]:
    """`count` distinct, digit-free sentences (so every veto hash is the probe's)."""
    sentences = [
        f"{subject} {verb} {obj}"
        for subject in _SUBJECTS
        for verb in _VERBS
        for obj in _OBJECTS
    ]
    if count > len(sentences):
        raise ValueError(f"at most {len(sentences)} distinct seed sentences, asked {count}")
    return sentences[:count]


@dataclass(frozen=True)
class _Turn:
    role: str
    content: str


# --------------------------------------------------------------------------
# Recording, copied from scripts/measure_usage_latency.py:150-188
# --------------------------------------------------------------------------


class Recording:
    """A connection proxy that records the SQL issued through it.

    `__enter__`/`__exit__` are not decoration: `database._unit_of_work()` does
    `with conn:`, so a proxy without them turns every write into an
    AttributeError instead of a measurement.
    """

    def __init__(self, conn, statements):
        self._conn = conn
        self._statements = statements

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self._conn.__exit__(*exc_info)

    def execute(self, sql, *parameters):
        self._statements.append(sql)
        return self._conn.execute(sql, *parameters)

    def cursor(self):
        return self._conn.cursor()


def _statements_of(work: Callable[[], object]) -> tuple[object, list[str]]:
    """Runs work(), returning its result and the SQL statements it issued."""
    statements: list[str] = []
    real = database.get_connection
    database.get_connection = lambda: Recording(real(), statements)
    try:
        result = work()
    finally:
        database.get_connection = real
    return result, statements


# --------------------------------------------------------------------------
# Timing, from scripts/measure_usage_latency.py:196-226 (max added)
# --------------------------------------------------------------------------


class Samples:
    """Wall-clock samples for one call, summarised the way the report needs."""

    def __init__(self, label: str):
        self.label = label
        self.values: list[float] = []

    def add(self, milliseconds: float) -> None:
        self.values.append(milliseconds)

    @property
    def n(self) -> int:
        return len(self.values)

    def summary(self) -> tuple[float, float, float, float]:
        """(min, p50, p95, max) in milliseconds.

        p50 is the median. p95 is the *nearest-rank* percentile,
        sorted[ceil(0.95 * n) - 1], the same method as
        measure_usage_latency.py so the scripts' numbers compare.
        """
        ordered = sorted(self.values)
        p95 = ordered[math.ceil(0.95 * len(ordered)) - 1]
        return min(ordered), statistics.median(ordered), p95, max(ordered)


def _timed(work: Callable[[], object]) -> tuple[object, float]:
    """(result, elapsed_ms)."""
    started = time.perf_counter()
    result = work()
    return result, (time.perf_counter() - started) * 1000


# --------------------------------------------------------------------------
# Measurement
# --------------------------------------------------------------------------


class BenchError(RuntimeError):
    """The run cannot mean what its report would say."""


def _parse_counts(text: str) -> tuple[int, ...]:
    try:
        counts = tuple(int(part) for part in text.split(",") if part.strip() != "")
    except ValueError:
        raise argparse.ArgumentTypeError(f"--counts must be integers, got {text!r}")
    if not counts or any(c < 0 for c in counts):
        raise argparse.ArgumentTypeError(
            f"--counts must be a non-empty list of integers >= 0, got {text!r}"
        )
    return counts


def _since() -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seed(embedder, user_id: str, context_hash: str, count: int) -> None:
    """`count` rows through the pipeline's own path: log_query, then insert_dedup_embedding."""
    for sentence in _seed_sentences(count):
        ref = audit_logger.log_query(
            user_id,
            sentence,
            success=True,
            streamed_realtime=False,
            reasoning_shown=False,
        )
        if ref.audit_id is None or ref.timestamp is None:
            raise BenchError(
                "log_query wrote a journal-only row (audit_id is None); it would "
                "not be a lookup candidate, so the arm would measure nothing."
            )
        database.insert_dedup_embedding(
            ref.audit_id,
            user_id,
            context_hash,
            ref.timestamp,
            MODEL_VERSION,
            veto_fingerprint(sentence),
            encode_embedding(embedder.embed(sentence)),
        )


def _step(embedder, user_id: str, context_hash: str, limit: int, parts: dict[str, Samples]):
    """One run of step 4b's work, each part timed and the whole summed by the caller."""
    anchor = _PROBE
    threshold = settings.semantic_threshold("chat")
    since = _since()

    _, tokens_ms = _timed(lambda: embedder.token_count(anchor))
    vec, embed_ms = _timed(lambda: embedder.embed(anchor))
    candidates, lookup_ms = _timed(
        lambda: database.find_semantic_candidates(
            user_id, context_hash, MODEL_VERSION, since, limit
        )
    )
    decision, match_ms = _timed(lambda: best_match(vec, candidates, threshold, anchor))
    parts["embed"].add(tokens_ms + embed_ms)
    parts["lookup"].add(lookup_ms)
    parts["match"].add(match_ms)
    parts["total"].add(tokens_ms + embed_ms + lookup_ms + match_ms)
    return candidates, decision


def _measure_arm(embedder, count: int, runs: int, prefix: str, bench_ids: list[str]):
    """(parts, candidates seen, lookup statements, matched) for one candidate count."""
    user_id = f"{prefix}-{uuid.uuid4().hex[:8]}"
    bench_ids.append(user_id)  # before seeding: cleanup must see a half-seeded arm
    parts = {name: Samples(name) for name in ("total", "embed", "lookup", "match")}
    turn = [_Turn("user", _PROBE)]
    context_hash = dedup_context_hash(user_id, dedup_parts(user_id, turn))
    limit = settings.DUPLICATE_SEMANTIC_MAX_CANDIDATES
    _seed(embedder, user_id, context_hash, count)

    # Warm-up, discarded: the first inference and the client's first round trip.
    _step(embedder, user_id, context_hash, limit, {n: Samples(n) for n in parts})

    seen = 0
    matched = False
    for _ in range(runs):
        candidates, decision = _step(embedder, user_id, context_hash, limit, parts)
        seen = len(candidates)
        matched = matched or isinstance(decision, SemanticMatch)
    if seen != min(count, limit):
        raise BenchError(
            f"arm {count}: the lookup returned {seen} candidates, expected "
            f"{min(count, limit)}; the seeded rows are not reaching the lookup."
        )

    _, statements = _statements_of(
        lambda: database.find_semantic_candidates(
            user_id, context_hash, MODEL_VERSION, _since(), limit
        )
    )
    return parts, seen, statements, matched


def _cleanup(bench_ids: Sequence[str]) -> tuple[int, int]:
    """Deletes every row the bench wrote: (dedup_embeddings, audit_logs) counts.

    Raw, because neither table has a public delete (same justification as
    `_cleanup` in scripts/measure_usage_latency.py). Scoped to the
    nonce-suffixed bench ids, so no one else's row can match. Embeddings go
    first: they join to the audit rows.
    """
    embeddings = audit_rows = 0
    with database.get_connection() as conn:
        for user_id in bench_ids:
            embeddings += conn.execute(
                "DELETE FROM dedup_embeddings WHERE user_id = %s", (user_id,)
            ).rowcount
            audit_rows += conn.execute(
                "DELETE FROM audit_logs WHERE user_id = %s", (user_id,)
            ).rowcount
    return embeddings, audit_rows


def _first_words(statements: Sequence[str]) -> str:
    return ", ".join(" ".join(s.split()[:3]) for s in statements) or "(none)"


def _report(
    results: dict[int, tuple[dict[str, Samples], int, list[str], bool]],
    runs: int,
    endpoint: str,
    onnxruntime_version: str,
    wordpieces: int,
) -> str:
    lines = [
        "",
        "--- PRD-024 STORY-014 semantic step-4b latency ---",
        f"  endpoint     : {database._safe_endpoint(endpoint)}",
        f"  host         : {platform.node()} ({platform.system()} {platform.release()}), "
        f"{os.cpu_count()} logical CPUs ({platform.processor() or 'cpu unknown'})",
        f"  python       : {platform.python_version()}, onnxruntime {onnxruntime_version}",
        f"  model        : {MODEL_VERSION}",
        f"  anchor       : {wordpieces} wordpieces (window {MAX_WORDPIECES})",
        f"  runs         : {runs} timed per arm, after 1 discarded warm-up run",
        "  timed        : token_count + embed + find_semantic_candidates + best_match",
        "",
        "  p50 is the median; p95 is nearest-rank, sorted[ceil(0.95*n)-1].",
        "  No latency here is asserted as a pass/fail bound.",
        "",
        f"  {'cands':>5} {'n':>4} {'min ms':>8} {'p50 ms':>8} {'p95 ms':>8} {'max ms':>8}"
        f" | {'embed p50':>9} {'lookup p50':>10} {'match p50':>9} | lookup SQL",
    ]
    verdicts = []
    for count, (parts, seen, statements, _matched) in results.items():
        low, p50, p95, high = parts["total"].summary()
        embed_p50 = parts["embed"].summary()[1]
        lookup_p50 = parts["lookup"].summary()[1]
        match_p50 = parts["match"].summary()[1]
        lines.append(
            f"  {count:>5} {parts['total'].n:>4} {low:>8.2f} {p50:>8.2f} {p95:>8.2f} {high:>8.2f}"
            f" | {embed_p50:>9.2f} {lookup_p50:>10.2f} {match_p50:>9.2f}"
            f" | {len(statements)} statement ({_first_words(statements)})"
        )
        verdicts.append(
            f"  p95 <= {P95_TARGET_MS:.0f} ms at {count} candidates: "
            f"{'met' if p95 <= P95_TARGET_MS else 'NOT met'} ({p95:.2f} ms)"
        )
    lines.extend(["", *verdicts, ""])
    return "\n".join(lines)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _measure_command(args: argparse.Namespace) -> int:
    if args.runs < 1:
        print("--runs must be at least 1", file=sys.stderr)
        return 1

    _guard_local(_ENDPOINT, args.allow_remote_database)

    model_dir = Path(args.model_dir)
    if not (model_dir / "model.onnx").is_file() or not (model_dir / "tokenizer.json").is_file():
        print(
            f"Semantic model not found in {model_dir}. Run "
            "`python scripts/fetch_semantic_model.py` first (or pass --model-dir).",
            file=sys.stderr,
        )
        return 1

    # Imported here, never at module top: importing this script must stay free
    # of onnxruntime (and of the model), and the embedder is the one module
    # that imports it (PRD-024 D10).
    import onnxruntime

    from app.services import embedder

    embedder.warm_up(str(model_dir))
    wordpieces = embedder.token_count(_PROBE)
    if wordpieces > MAX_WORDPIECES:
        print(f"The probe is {wordpieces} wordpieces, over the {MAX_WORDPIECES} window.", file=sys.stderr)
        return 1

    database.init_db()  # converges dedup_embeddings; a no-op on a current schema
    bench_ids: list[str] = []
    try:
        results = {}
        for count in args.counts:
            results[count] = _measure_arm(embedder, count, args.runs, args.user_id, bench_ids)
        wrong = {c: len(r[2]) for c, r in results.items() if len(r[2]) != 1}
        if wrong:
            print(
                f"Expected one lookup statement per request; observed {wrong}. "
                "The lookup changed, so these numbers would not mean what the "
                "report says.",
                file=sys.stderr,
            )
            return 1
        print(_report(results, args.runs, _ENDPOINT, onnxruntime.__version__, wordpieces))
    except BenchError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        if args.keep:
            print(f"  kept the rows of {len(bench_ids)} bench user(s) (--keep)")
        else:
            embeddings, audit_rows = _cleanup(bench_ids)
            print(
                f"  cleaned up {len(bench_ids)} bench user(s): {embeddings} "
                f"dedup_embeddings row(s), {audit_rows} audit_logs row(s)"
            )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Measure min/p50/p95/max of the semantic duplicate step (PRD-024 "
            "STORY-014) at several candidate counts. Records numbers; asserts none."
        )
    )
    parser.add_argument("--runs", type=int, default=50, help="timed runs per arm (default 50)")
    parser.add_argument(
        "--counts",
        type=_parse_counts,
        default=(0, 10, 200),
        help="candidate counts to measure, comma separated (default 0,10,200)",
    )
    parser.add_argument(
        "--database-url",
        default=_ENDPOINT,
        help=(
            "PostgreSQL URL to measure against; read before argparse runs "
            "(default: $HARNESS_TEST_DATABASE_URL or " + _DEFAULT_ENDPOINT + ")"
        ),
    )
    parser.add_argument(
        "--model-dir",
        default=os.environ.get("DUPLICATE_SEMANTIC_MODEL_DIR", "models/minilm-l6-v2"),
        help="directory holding model.onnx and tokenizer.json (default: "
        "$DUPLICATE_SEMANTIC_MODEL_DIR or models/minilm-l6-v2)",
    )
    parser.add_argument(
        "--user-id",
        default="story014-bench",
        help="bench user id prefix; a per-run nonce is appended (default story014-bench)",
    )
    parser.add_argument("--keep", action="store_true", help="leave the bench rows behind")
    parser.add_argument(
        "--allow-remote-database",
        action="store_true",
        help="write to a non-local DATABASE_URL (refused by default)",
    )
    parser.set_defaults(func=_measure_command)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
