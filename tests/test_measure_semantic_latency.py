"""PRD-024 STORY-014: the parts of scripts/measure_semantic_latency.py the numbers depend on.

The script is a spike that records numbers and asserts none, so nothing here
asserts a latency. What is tested: importing it and parsing arguments touches
neither the database nor onnxruntime, `--counts` is validated, p95 is
nearest-rank and max is reported, the local-only guard refuses a remote host, a
short run against the suite's dev server prints every arm with the 30 ms verdict
and leaves no row behind, and a run that fails midway still cleans up.
"""

import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import argparse  # noqa: E402

import pytest  # noqa: E402

# The script's bootstrap writes DATABASE_URL into os.environ at import, as it
# must when run as a program. In the suite that would leak into every later
# subprocess's inherited environment, so the previous value is put back.
_saved_database_url = os.environ.get("DATABASE_URL")
import scripts.measure_semantic_latency as bench  # noqa: E402

if _saved_database_url is None:
    os.environ.pop("DATABASE_URL", None)
else:
    os.environ["DATABASE_URL"] = _saved_database_url

from app.db.database import get_connection  # noqa: E402
from tests._semantic_model import model_dir  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _bench_rows() -> tuple[int, int]:
    with get_connection() as conn:
        audit = conn.execute(
            "SELECT COUNT(*) AS n FROM audit_logs WHERE user_id LIKE 'story014-bench%'"
        ).fetchone()["n"]
        embeddings = conn.execute(
            "SELECT COUNT(*) AS n FROM dedup_embeddings WHERE user_id LIKE 'story014-bench%'"
        ).fetchone()["n"]
    return audit, embeddings


def test_importing_the_script_and_parsing_arguments_opens_no_connection():
    """In a fresh interpreter: in this one, other tests have built the client and
    the real-model tests have loaded onnxruntime (PRD-024 AC4, D10)."""
    probe = (
        "import sys\n"
        "import scripts.measure_semantic_latency as bench\n"
        "args = bench._build_parser().parse_args(['--runs', '5', '--counts', '0,10'])\n"
        "assert args.runs == 5 and args.counts == (0, 10), args\n"
        "from app.db import database\n"
        "assert database._pool is None, database._pool\n"
        "assert 'app.services.embedder' not in sys.modules\n"
        "assert 'onnxruntime' not in sys.modules\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize("text, expected", [("0,10,200", (0, 10, 200)), ("7", (7,)), (" 1, 2 ", (1, 2))])
def test_counts_parse(text, expected):
    assert bench._parse_counts(text) == expected


@pytest.mark.parametrize("text", ["", "a,b", "1,-2", "1.5"])
def test_counts_reject_non_integers_and_negatives(text):
    with pytest.raises(argparse.ArgumentTypeError, match="--counts"):
        bench._parse_counts(text)


@pytest.mark.parametrize("n, expected_p95", [(20, 19), (50, 48), (1, 1)])
def test_p95_is_nearest_rank_and_max_is_reported(n, expected_p95):
    samples = bench.Samples("total")
    for value in range(n, 0, -1):  # unsorted on purpose
        samples.add(float(value))

    low, _, p95, high = samples.summary()

    assert (low, p95, high) == (1.0, float(expected_p95), float(n))


def test_the_guard_refuses_a_remote_endpoint_unless_allowed():
    bench._guard_local("postgresql://postgres:harness@127.0.0.1:5433/harness_test", allow_remote=False)
    with pytest.raises(SystemExit, match="non-local"):
        bench._guard_local("postgresql://u:s3cret@db.example.com/prod", allow_remote=False)

    bench._guard_local("postgresql://u:s3cret@db.example.com/prod", allow_remote=True)


def test_seed_sentences_are_distinct_and_carry_the_probes_veto_hash():
    sentences = bench._seed_sentences(200)

    assert len(set(sentences)) == 200
    assert {bench.veto_fingerprint(s) for s in sentences} == {bench.veto_fingerprint(bench._PROBE)}


def test_a_short_run_reports_every_arm_and_cleans_up(capsys):
    model = model_dir()

    assert bench.main(["--runs", "3", "--counts", "0,3", "--model-dir", str(model)]) == 0

    out = capsys.readouterr().out
    assert "p50 ms" in out and "p95 ms" in out and "max ms" in out, out
    assert "30 ms" in out, out
    assert "1 statement (SELECT e.audit_id" in out, out
    for count in ("0", "3"):
        assert any(line.split()[:2] == [count, "3"] for line in out.splitlines()), out
    assert _bench_rows() == (0, 0)


def test_a_run_that_fails_midway_still_cleans_up(monkeypatch, capsys):
    model = model_dir()

    def boom(*_args, **_kwargs):
        raise RuntimeError("lookup exploded")

    monkeypatch.setattr(bench.database, "find_semantic_candidates", boom)

    with pytest.raises(RuntimeError, match="lookup exploded"):
        bench.main(["--runs", "3", "--counts", "3", "--model-dir", str(model)])

    assert _bench_rows() == (0, 0)


def test_a_missing_model_is_a_clear_exit(tmp_path, capsys):
    assert bench.main(["--runs", "3", "--model-dir", str(tmp_path)]) == 1

    err = capsys.readouterr().err
    assert "scripts/fetch_semantic_model.py" in err
    assert "Traceback" not in err
