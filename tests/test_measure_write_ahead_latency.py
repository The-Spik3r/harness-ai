"""PRD-025 STORY-014: the parts of scripts/measure_write_ahead_latency.py the verdict depends on.

The script records numbers, so nothing here asserts a latency. What is tested without a
database: nearest-rank percentiles, the Section 11 verdict (met, missed, the boundary,
inside the noise, too few runs), what the report carries, that `DATABASE_URL` is never
taken as the server, and that importing the script opens no pool. One short run in a
subprocess checks it takes the measured path and drops the database it created.
"""

import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import psycopg
import pytest

# The script's bootstrap writes DATABASE_URL into os.environ at import, as it
# must when run as a program. In the suite that would leak into every later
# subprocess's inherited environment, so the previous value is put back.
_saved_database_url = os.environ.get("DATABASE_URL")
import scripts.measure_write_ahead_latency as bench  # noqa: E402

if _saved_database_url is None:
    os.environ.pop("DATABASE_URL", None)
else:
    os.environ["DATABASE_URL"] = _saved_database_url

from tests.conftest import _ENDPOINT  # noqa: E402

_REPO_ROOT = Path(__file__).resolve().parents[1]

_FACTS = {
    "host": "bench-host",
    "system": "Linux 6",
    "python": "3.11.0",
    "server_version": "17.11",
    "fsync": "on",
    "synchronous_commit": "on",
    "full_page_writes": "on",
}


def _rep(off, on, insert):
    return {"off": list(off), "on": list(on), "insert": list(insert)}


def _report(on_ms=14.0, *, fsync="on", runs=50, **facts):
    samples = [_rep([10.0] * runs, [on_ms] * runs, [3.0] * runs) for _ in range(3)]
    return bench.report(samples, 5.0, {**_FACTS, "fsync": fsync, **facts})


def test_the_percentile_is_nearest_rank():
    values = [float(n) for n in range(20, 0, -1)]
    assert bench.percentile(values, 0.5) == 10.0
    assert bench.percentile(values, 0.95) == 19.0  # sorted[ceil(0.95 * 20) - 1]
    assert bench.percentile([7.0], 0.95) == 7.0


@pytest.mark.parametrize(
    "on_p95, word",
    [(14.0, "MET"), (15.0, "MET"), (15.5, "MISSED"), (40.0, "MISSED")],
)
def test_the_verdict_is_added_p95_against_insert_p95_plus_two(on_p95, word):
    """off 10, insert 3: the budget is 5 ms, and reaching it exactly still meets it."""
    result = bench.verdict([(10.0, on_p95, 3.0)] * 3, 50)
    assert result.word == word
    assert result.added == (on_p95 - 10.0,) * 3
    assert result.margins == (on_p95 - 15.0,) * 3


def test_the_median_repetition_decides_and_a_disagreement_is_inside_the_noise():
    result = bench.verdict([(10.0, 14.0, 3.0), (10.0, 13.0, 3.0), (10.0, 18.0, 3.0)], 50)
    assert (result.word, result.inside_noise) == ("MET", True)


def test_a_margin_wider_than_the_spread_is_outside_the_noise():
    result = bench.verdict([(10.0, 25.0, 3.0), (10.0, 26.0, 3.0), (10.0, 27.0, 3.0)], 50)
    assert (result.word, result.inside_noise) == ("MISSED", False)


def test_fewer_than_fifty_runs_gives_no_verdict():
    assert bench.verdict([(10.0, 14.0, 3.0)], 49).word == "NOT A MEASUREMENT (fewer than 50 runs)"


def test_the_report_carries_the_raw_figures_the_host_and_the_server():
    text = _report()
    assert "host: bench-host (Linux 6, Python 3.11.0)" in text
    assert "server: PostgreSQL 17.11; fsync=on; synchronous_commit=on; full_page_writes=on" in text
    for arm in bench.ARMS:
        assert sum(line.split()[0:1] == [arm] for line in text.splitlines()) == 4  # 3 reps + pooled
    assert "added p95 (p95 on - p95 off) = 4.00 ms; budget (p95 insert + 2) = 5.00 ms" in text
    assert text.splitlines()[-1] == "verdict: MET"


def test_the_paired_difference_is_printed_beside_the_added_p95():
    """Same iteration, on minus off: 2 and 1 here, while the two p95s differ by 1."""
    text = bench.report([_rep([10.0, 20.0], [12.0, 21.0], [3.0, 3.0])], 5.0, _FACTS)
    assert "added p95 (p95 on - p95 off) = 1.00 ms" in text
    assert "paired on - off, same iteration: median = 1.50 ms; p95 = 2.00 ms" in text


def test_a_server_without_fsync_is_marked_not_representative():
    assert _report(fsync="off").splitlines()[-1] == "verdict: MET -- NOT REPRESENTATIVE: fsync=off"


def test_the_report_is_ascii():
    """Piped output on Windows is cp1252 (README, Running Tests)."""
    _report(host="caf\u00e9 \u2192 bench").encode("ascii")


def test_only_the_server_the_run_is_told_to_use_is_taken():
    env = {"HARNESS_TEST_DATABASE_URL": "postgresql://test"}
    assert bench.target_url("postgresql://flag", env) == "postgresql://flag"
    assert bench.target_url(None, env) == "postgresql://test"
    with pytest.raises(ValueError, match="DATABASE_URL and .env are not used"):
        bench.target_url(None, {"DATABASE_URL": "postgresql://live"})


def test_without_a_named_server_the_script_exits_2(monkeypatch, capsys):
    monkeypatch.delenv("HARNESS_TEST_DATABASE_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://live")
    assert bench.main([]) == 2
    assert "No test server named" in capsys.readouterr().err


def test_importing_the_script_opens_no_pool_and_names_no_real_server():
    code = (
        "import scripts.measure_write_ahead_latency as b\n"
        "from app.config import settings\n"
        "from app.db import database\n"
        "print(database._pool is None, settings.DATABASE_URL)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], cwd=str(_REPO_ROOT), env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True, text=True, timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.split() == ["True", bench._PLACEHOLDER_URL], completed.stdout


def _bench_databases() -> set[str]:
    with psycopg.connect(_ENDPOINT, autocommit=True) as conn:
        rows = conn.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE 'harness_write_ahead_latency_%'"
        ).fetchall()
    return {row[0] for row in rows}


def test_a_short_run_reports_the_three_arms_and_drops_its_database():
    before = _bench_databases()
    completed = subprocess.run(
        [
            sys.executable, "scripts/measure_write_ahead_latency.py",
            "--runs", "2", "--reps", "1", "--database-url", _ENDPOINT,
        ],
        cwd=str(_REPO_ROOT), env={**os.environ, "PYTHONUTF8": "1"},
        capture_output=True, text=True, timeout=180,
    )
    assert completed.returncode == 0, completed.stderr
    lines = completed.stdout.splitlines()
    for arm in bench.ARMS:
        assert any(line.split()[:2] == [arm, "n=2"] for line in lines), completed.stdout
    assert lines[-1].startswith("verdict: NOT A MEASUREMENT"), completed.stdout
    assert _bench_databases() <= before
