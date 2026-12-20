"""Would-be semantic holds, with both previews, for labelling (PRD-024 STORY-013, F7).

Lists every request the semantic tier recorded as `shadow` (matched at or above
the threshold while the mode was `shadow`) or `vetoed` (matched but a
distinguishing token differed), next to the stored similarity, the row's own
`prompt_preview` and the matched row's. An admin labels each pair "true
duplicate / not" and decides whether to move `DUPLICATE_SEMANTIC_MODE` to
`enforce`.

Usage:
    python scripts/semantic_shadow_report.py
    python scripts/semantic_shadow_report.py --since 2026-12-01 --until 2026-12-15
    python scripts/semantic_shadow_report.py --threshold 0.97
    python scripts/semantic_shadow_report.py --csv --out report.csv
    python scripts/semantic_shadow_report.py --database-url http://127.0.0.1:8080

It reads the database directly through the app's DB layer (the same
DATABASE_URL / TURSO_AUTH_TOKEN the app uses); it never calls the HTTP API.
Exit codes: 0 ok (also with no rows), 1 the database is unreachable, 2 bad
arguments.

Notes:
  * One line per request. A fallback chain writes one audit row per attempt,
    all with the same semantic columns; only the final attempt is listed.
  * `blocked` (enforce) and `below` rows are not listed: this is the shadow
    report. Re-testing is bounded accordingly: raising --threshold is exact,
    lowering it cannot surface rows the tier did not already flag at the
    threshold that ran.
  * The stored similarity is rounded to 4 places while the pipeline compared
    the unrounded value, so a row sitting on the threshold edge can differ.
  * A `vetoed` row never "would hold", at any threshold.
  * The query has no index on request_id / semantic_outcome: meant for a
    bounded window, not a full-table scan of a very large audit log.
  * Previews are the stored, already-redacted text. Embeddings and veto hashes
    are never read.
"""

import argparse
import csv
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence, TextIO

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# `app.config.settings` is a module-level singleton built at import time, and
# DATABASE_URL has no default -- so the endpoint has to be in the environment
# *before* the first `app.` import, not after argparse has run.
# scripts/measure_history_latency.py solves it the same way. Hence this small
# peek at argv ahead of the real parser: do not "tidy" the imports upward.
def _database_url(argv: Optional[Sequence[str]]) -> Optional[str]:
    """--database-url, else None (the environment's DATABASE_URL stands)."""
    args = list(sys.argv[1:] if argv is None else argv)
    for index, item in enumerate(args):
        if item == "--database-url" and index + 1 < len(args):
            return args[index + 1]
        if item.startswith("--database-url="):
            return item.split("=", 1)[1]
    return None


def _bootstrap_environment(argv: Optional[Sequence[str]] = None) -> None:
    endpoint = _database_url(argv)
    if endpoint:
        os.environ["DATABASE_URL"] = endpoint
    # Required by Settings() with no default; irrelevant to a read-only report.
    os.environ.setdefault("OPENROUTER_API_KEY", "report-stub-key")
    os.environ.setdefault("ADMIN_TOKEN", "report-admin-token")


_bootstrap_environment()

from app.config import settings  # noqa: E402
from app.db import database  # noqa: E402
from app.db.errors import StorageError  # noqa: E402
from app.db.models import SemanticShadowRow  # noqa: E402

COLUMNS = (
    "audit_id",
    "timestamp",
    "user",
    "profile",
    "outcome",
    "similarity",
    "threshold",
    "would_hold",
    "match_id",
    "prompt_preview",
    "match_preview",
)
_TEXT_PREVIEW_WIDTH = 60  # terminal only; the CSV keeps the full stored preview


def _would_hold(row: SemanticShadowRow, threshold: float) -> bool:
    """`shadow` at or above the threshold; `vetoed` and NULL never (AC3).

    `>=` mirrors semantic_duplicates' comparison (PRD-024 D7).
    """
    return (
        row.outcome == "shadow"
        and row.similarity is not None
        and row.similarity >= threshold
    )


def _row_threshold(row: SemanticShadowRow, override: Optional[float]) -> float:
    """`--threshold`, else the row's profile threshold (NULL profile: the base)."""
    if override is not None:
        return override
    return settings.semantic_threshold(row.profile or "")


def _cells(row: SemanticShadowRow, override: Optional[float]) -> list[str]:
    threshold = _row_threshold(row, override)
    return [
        str(row.audit_id),
        row.timestamp,
        row.user_id,
        row.profile or "",
        row.outcome,
        "" if row.similarity is None else f"{row.similarity:.4f}",
        f"{threshold:g}",
        "yes" if _would_hold(row, threshold) else "no",
        "" if row.match_id is None else str(row.match_id),
        row.prompt_preview or "",
        row.match_preview or "",
    ]


def _one_line(text: str) -> str:
    """Collapse whitespace and cut to the terminal width (text output only)."""
    flat = re.sub(r"\s+", " ", text).strip()
    if len(flat) > _TEXT_PREVIEW_WIDTH:
        return flat[: _TEXT_PREVIEW_WIDTH - 3] + "..."
    return flat


def render_text(
    rows: Sequence[SemanticShadowRow], override: Optional[float], out: TextIO
) -> None:
    holds = 0
    vetoed = 0
    for row in rows:
        cells = _cells(row, override)
        holds += cells[7] == "yes"
        vetoed += row.outcome == "vetoed"
        cells[9] = _one_line(cells[9])
        cells[10] = _one_line(cells[10])
        out.write(
            "{0} {1} user={2} profile={3} {4} sim={5} T={6} would_hold={7} "
            "match={8}\n    prompt: {9}\n    match:  {10}\n".format(*cells)
        )
    if not rows:
        out.write("no rows\n")
    label = "T per row (profile threshold)" if override is None else f"{override:g}"
    out.write(
        f"{len(rows)} requests, {holds} would hold at {label}, {vetoed} vetoed\n"
    )


def render_csv(
    rows: Sequence[SemanticShadowRow], override: Optional[float], out: TextIO
) -> None:
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(COLUMNS)
    for row in rows:
        writer.writerow(_cells(row, override))


def _iso_bound(value: str) -> str:
    """An ISO-8601 instant or date, normalised to the stored `...Z` form."""
    example = "e.g. 2026-12-01 or 2026-12-01T09:30:00Z"
    try:
        if "T" in value:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")
        parsed = datetime.strptime(value, "%Y-%m-%d")
        return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{value!r} is not an ISO-8601 date or timestamp ({example})"
        ) from None


def _threshold(value: str) -> float:
    """`> 0` and `<= 1`, as DUPLICATE_SEMANTIC_THRESHOLD (app/config.py)."""
    message = (
        f"--threshold must be greater than 0 and at most 1, got {value}. "
        "Example: --threshold 0.95."
    )
    try:
        number = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(message) from None
    if not (0 < number <= 1):
        raise argparse.ArgumentTypeError(message)
    return number


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "List the requests the semantic duplicate tier flagged shadow or "
            "vetoed, with both previews, for labelling (PRD-024 STORY-013). "
            "Re-tests rows the tier already flagged at the configured "
            "threshold: raising --threshold is exact, lowering is bounded. "
            "The stored similarity is rounded to 4 places; a row on the "
            "threshold edge can differ from the pipeline's decision."
        )
    )
    parser.add_argument(
        "--since", type=_iso_bound, help="inclusive lower bound (ISO-8601 date or timestamp)"
    )
    parser.add_argument(
        "--until", type=_iso_bound, help="exclusive upper bound (ISO-8601 date or timestamp)"
    )
    parser.add_argument(
        "--threshold",
        type=_threshold,
        help="re-test every row at this cosine threshold (default: each row's profile threshold)",
    )
    parser.add_argument("--csv", action="store_true", help="CSV instead of text")
    parser.add_argument("--out", help="write to this file (UTF-8) instead of stdout")
    parser.add_argument(
        "--database-url",
        help="libSQL endpoint; read before argparse runs (default: $DATABASE_URL)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        rows = database.list_semantic_shadow_rows(args.since, args.until)
    except StorageError as exc:
        print(
            "semantic_shadow_report: cannot read the database at DATABASE_URL "
            f"({type(exc).__name__}). Check DATABASE_URL / TURSO_AUTH_TOKEN and "
            "that the server is up.",
            file=sys.stderr,
        )
        return 1
    render = render_csv if args.csv else render_text
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="") as handle:
            render(rows, args.threshold, handle)
    else:
        render(rows, args.threshold, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
