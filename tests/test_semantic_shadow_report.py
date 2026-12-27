"""PRD-024 STORY-013: scripts/semantic_shadow_report.py and its reader.

The script reads `audit_logs` through `database.list_semantic_shadow_rows` and
re-tests the stored similarity; it never calls the HTTP API. Rows are seeded
with `insert_audit_log` against the real PostgreSQL server, then `main([...])` runs
in-process and its output is read back with `capsys`.
"""

import csv
import io
import os
import re
from pathlib import Path

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest

from app.config import settings
from app.db import database
from app.db.database import insert_audit_log
from app.db.errors import StorageError
from app.db.models import AuditLog

# The script only writes DATABASE_URL when --database-url is passed, so the
# import leaves the environment alone.
import scripts.semantic_shadow_report as report  # noqa: E402

_USER = "ana@empresa.com"
_T1 = "2026-12-10T10:00:00Z"
_T2 = "2026-12-12T10:00:00Z"
_T3 = "2026-12-14T10:00:00Z"


def _audit(**fields) -> int:
    row = {
        "timestamp": _T2,
        "user_id": _USER,
        "prompt_hash": "h",
        "profile": "chat",
        **fields,
    }
    return insert_audit_log(AuditLog(**row))


def _flagged(outcome="shadow", similarity=0.97, preview="new question", **fields) -> int:
    """A prior row plus a flagged row that matches it; returns the flagged id."""
    prior = _audit(prompt_preview="old question", timestamp=_T1)
    return _audit(
        semantic_outcome=outcome,
        semantic_similarity=similarity,
        semantic_match_id=prior,
        prompt_preview=preview,
        **fields,
    )


def _listed(out: str) -> set[int]:
    """The audit ids of the lines the text report printed (not the footer)."""
    return {int(m) for m in re.findall(r"^(\d+) 20\d\d-", out, flags=re.MULTILINE)}


def _run(capsys, *argv) -> str:
    assert report.main(list(argv)) == 0
    return capsys.readouterr().out


# --- AC1: one line per flagged row, both previews -----------------------------------


def test_lists_shadow_and_vetoed_rows_with_both_previews(temp_db, capsys, monkeypatch):
    # PRD-024 STORY-012 raised the shipped default to 0.98; pin the threshold so
    # this listing test does not depend on the shipped value (orchestrator fan-in fix).
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_THRESHOLD", 0.95)
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_THRESHOLD_CODE", None)
    shadow = _flagged("shadow", 0.9712, "what is the capital of france")
    vetoed = _flagged("vetoed", 0.9811, "capital of spain")

    out = _run(capsys)

    assert _listed(out) == {shadow, vetoed}
    assert "prompt: what is the capital of france" in out
    assert "match:  old question" in out
    assert "sim=0.9712" in out and "sim=0.9811" in out
    assert "would_hold=yes" in out and "would_hold=no" in out
    assert "2 requests, 1 would hold" in out and "1 vetoed" in out


def test_below_and_blocked_rows_are_not_listed(temp_db, capsys):
    _flagged("below", 0.80)
    _flagged("blocked", 0.99)
    _audit(semantic_outcome="error")
    _audit()

    out = _run(capsys)

    assert out.startswith("no rows")
    assert "0 requests" in out


def test_window_since_until_filters(temp_db, capsys):
    early = _audit(semantic_outcome="shadow", semantic_similarity=0.96, timestamp=_T1)
    mid = _audit(semantic_outcome="shadow", semantic_similarity=0.96, timestamp=_T2)
    late = _audit(semantic_outcome="shadow", semantic_similarity=0.96, timestamp=_T3)

    out = _run(capsys, "--since", "2026-12-12", "--until", "2026-12-14")
    assert _listed(out) == {mid}

    # `since` is inclusive and `until` exclusive, down to the second.
    out = _run(capsys, "--since", _T2, "--until", _T3)
    assert _listed(out) == {mid}


def test_invalid_window_value_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as exit_info:
        report.main(["--since", "yesterday"])
    assert exit_info.value.code == 2
    assert "ISO-8601" in capsys.readouterr().err


def test_default_threshold_is_per_profile(temp_db, capsys, monkeypatch):
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_THRESHOLD", 0.95)
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_THRESHOLD_CODE", 0.97)
    _flagged("shadow", 0.96, "chat row", profile="chat")
    _flagged("shadow", 0.96, "code row", profile="code")

    out = _run(capsys)
    lines = [ln for ln in out.splitlines() if re.match(r"\d+ 20\d\d-", ln)]
    by_profile = {("profile=code" in ln): ln for ln in lines}
    assert "T=0.95 would_hold=yes" in by_profile[False]
    assert "T=0.97 would_hold=no" in by_profile[True]

    # An explicit --threshold overrides every row.
    out = _run(capsys, "--threshold", "0.95")
    assert out.count("would_hold=yes") == 2


def test_unknown_or_null_profile_uses_the_base_threshold(temp_db, capsys, monkeypatch):
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_THRESHOLD", 0.95)
    _flagged("shadow", 0.96, profile=None)
    _flagged("shadow", 0.96, profile="nonesuch")

    assert _run(capsys).count("T=0.95 would_hold=yes") == 2


# --- AC3: --threshold re-tests the stored similarity ---------------------------------


def test_threshold_retests_stored_similarity(temp_db, capsys):
    _flagged("shadow", 0.951)

    assert "would_hold=yes" in _run(capsys, "--threshold", "0.95")
    assert "would_hold=no" in _run(capsys, "--threshold", "0.96")


def test_vetoed_row_never_would_hold_even_at_low_threshold(temp_db, capsys):
    _flagged("vetoed", 0.99)

    out = _run(capsys, "--threshold", "0.5")
    assert "would_hold=no" in out and "0 would hold" in out


def test_null_similarity_does_not_crash(temp_db, capsys):
    _audit(semantic_outcome="shadow", semantic_similarity=None)

    out = _run(capsys)
    assert "would_hold=no" in out and "sim=" in out


def test_missing_matched_row_prints_an_empty_match_preview(temp_db, capsys):
    _audit(semantic_outcome="shadow", semantic_similarity=0.97, semantic_match_id=999999)

    out = _run(capsys)
    assert "match:  \n" in out


@pytest.mark.parametrize("value", ["0", "1.5", "abc", "-0.2", "nan"])
def test_threshold_outside_zero_one_is_a_usage_error(value, capsys):
    with pytest.raises(SystemExit) as exit_info:
        report.main(["--threshold", value])
    assert exit_info.value.code == 2
    assert "greater than 0 and at most 1" in capsys.readouterr().err


# --- AC2: CSV ---------------------------------------------------------------------------


def test_csv_to_stdout_and_out_have_the_text_columns(temp_db, capsys, tmp_path):
    _flagged("shadow", 0.9712, 'quote " comma, and\nnewline')

    stdout_rows = list(csv.DictReader(io.StringIO(_run(capsys, "--csv"))))
    assert tuple(stdout_rows[0]) == report.COLUMNS
    assert stdout_rows[0]["prompt_preview"] == 'quote " comma, and\nnewline'
    assert stdout_rows[0]["match_preview"] == "old question"

    target = tmp_path / "x.csv"
    assert _run(capsys, "--csv", "--out", str(target)) == ""
    with open(target, encoding="utf-8", newline="") as handle:
        file_rows = list(csv.DictReader(handle))
    assert file_rows == stdout_rows

    # The text output carries the same values for the short fields.
    text = _run(capsys)
    row = stdout_rows[0]
    for key in ("audit_id", "timestamp", "outcome", "similarity", "threshold", "would_hold"):
        assert row[key] in text


# --- double counting (STORY-008 decision) ----------------------------------------------


def _chain(request_id, similarity=0.97, outcome="shadow", timestamp=_T2):
    prior = _audit(prompt_preview="old question", timestamp=_T1)
    return [
        _audit(
            request_id=request_id,
            attempt=attempt,
            semantic_outcome=outcome,
            semantic_similarity=similarity,
            semantic_match_id=prior,
            prompt_preview=f"attempt {attempt}",
            timestamp=timestamp,
        )
        for attempt in (1, 2, 3)
    ]


def test_fallback_chain_counts_once(temp_db, capsys):
    ids = _chain("req-1")
    single = _audit(semantic_outcome="shadow", semantic_similarity=0.97)

    out = _run(capsys)

    assert "2 requests" in out
    assert _listed(out) == {ids[2], single}
    assert "prompt: attempt 3" in out


def test_chain_straddling_since_counts_once(temp_db, capsys):
    _audit(
        request_id="req-2", attempt=1, semantic_outcome="shadow",
        semantic_similarity=0.97, timestamp="2026-12-11T23:59:59Z",
    )
    last = _audit(
        request_id="req-2", attempt=2, semantic_outcome="shadow",
        semantic_similarity=0.97, timestamp="2026-12-12T00:00:01Z",
    )

    out = _run(capsys, "--since", "2026-12-12")
    assert "1 requests" in out and _listed(out) == {last}

    # The kept row is the chain's last attempt even when it falls outside the window.
    out = _run(capsys, "--until", "2026-12-12")
    assert "0 requests" in out and _listed(out) == set()


# --- AC4: DB-direct, clear failure -----------------------------------------------------


def test_script_never_imports_an_http_client():
    source = Path(report.__file__).read_text(encoding="utf-8")
    imports = re.findall(r"^\s*(?:import|from)\s+([\w.]+)", source, flags=re.MULTILINE)
    for banned in ("httpx", "requests", "urllib.request", "aiohttp", "fastapi"):
        assert banned not in imports
    assert "TestClient" not in source


def test_unreachable_database_exits_nonzero_with_message(monkeypatch, capsys):
    def boom(since, until):
        raise StorageError("secret detail that must not leak")

    monkeypatch.setattr(database, "list_semantic_shadow_rows", boom)

    assert report.main([]) == 1
    captured = capsys.readouterr()
    assert "DATABASE_URL" in captured.err
    assert "StorageError" in captured.err
    assert "Traceback" not in captured.err
    assert "secret detail" not in captured.err
    assert captured.out == ""


def test_reader_selects_no_embedding_or_veto_columns():
    import inspect

    source = inspect.getsource(database.list_semantic_shadow_rows)
    assert "embedding" not in source.replace("Embeddings", "")
    assert "veto_hash" not in source.replace("`veto_hash`", "")
    assert "SELECT *" not in source
