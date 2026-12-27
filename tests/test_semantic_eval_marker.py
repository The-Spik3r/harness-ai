"""PRD-024 STORY-012: the `semantic_eval` marker is opt-in, like `chaos` and `e2e`.

The eval needs the real ONNX model, so the everyday run and CI must never start it. It runs
when the `-m` expression selects it (the command in the story) or `--run-semantic-eval` is
given. These run in a `pytester` child with a copy of the real `tests/conftest.py`, the way
`tests/test_chaos_marker.py` checks `chaos`.
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

from pathlib import Path

import pytest

pytest_plugins = ("pytester",)

_REPO_ROOT = Path(__file__).resolve().parents[1]

_CHILD = """
import pytest

@pytest.mark.semantic_eval
def test_eval():
    pass

@pytest.mark.chaos
def test_restart():
    pass

@pytest.mark.e2e
def test_live():
    pass

def test_plain():
    pass
"""


def _run(pytester, monkeypatch, *args):
    monkeypatch.setenv("PYTHONPATH", str(_REPO_ROOT))
    monkeypatch.setenv("HARNESS_TEST_DATABASE_URL", "postgresql://postgres:x@127.0.0.1:9/harness_test")
    pytester.makeconftest((_REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    pytester.makepyfile(test_child=_CHILD)
    return pytester.runpytest_subprocess("-p", "no:cacheprovider", "-rs", *args)


def test_semantic_eval_is_skipped_by_default(pytester, monkeypatch):
    result = _run(pytester, monkeypatch)
    result.assert_outcomes(passed=1, skipped=3)
    result.stdout.fnmatch_lines(["*semantic_eval: pass --run-semantic-eval*"])


def test_the_marker_expression_runs_it_and_nothing_else_unskips(pytester, monkeypatch):
    result = _run(pytester, monkeypatch, "-m", "semantic_eval")
    result.assert_outcomes(passed=1, deselected=3)


def test_the_flag_runs_it_and_leaves_the_others_skipped(pytester, monkeypatch):
    result = _run(pytester, monkeypatch, "--run-semantic-eval")
    result.assert_outcomes(passed=2, skipped=2)
    result.stdout.fnmatch_lines(["*chaos: pass --run-chaos*", "*e2e: pass --run-e2e*"])


def test_excluding_it_by_expression_keeps_it_skipped(pytester, monkeypatch):
    result = _run(pytester, monkeypatch, "-m", "not semantic_eval")
    result.assert_outcomes(passed=1, skipped=2, deselected=1)


def test_other_markers_do_not_unskip_it(pytester, monkeypatch):
    result = _run(pytester, monkeypatch, "--run-chaos")
    result.assert_outcomes(passed=2, skipped=2)
    result.stdout.fnmatch_lines(["*semantic_eval: pass --run-semantic-eval*"])


def test_the_marker_is_registered(pytester, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(_REPO_ROOT))
    monkeypatch.setenv("HARNESS_TEST_DATABASE_URL", "postgresql://postgres:x@127.0.0.1:9/harness_test")
    pytester.makeconftest((_REPO_ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    result = pytester.runpytest_subprocess("-p", "no:cacheprovider", "--markers")
    result.stdout.fnmatch_lines(["@pytest.mark.semantic_eval: real-model precision eval*--run-semantic-eval"])
