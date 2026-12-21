"""PRD-024 STORY-007: the pinned model identity, its provisioning (fetch script, Dockerfile, CI)
and the require-the-model test helper. No network, no real model, no database."""

import hashlib
import importlib.util
import io
import pathlib
import re

import pytest
import yaml

from app.services import semantic_model
from tests import _semantic_model
from tests.test_dockerfile_healthcheck import _logical_lines

_REPO = pathlib.Path(__file__).resolve().parents[1]
_SPIKE = (_REPO / ".agents/PRDs/PRD-024-semantic-duplicates/SPIKE.md").read_text(encoding="utf-8")
_CI = _REPO / ".github/workflows/ci.yml"


def _load_script():
    spec = importlib.util.spec_from_file_location("fetch_semantic_model", _REPO / "scripts/fetch_semantic_model.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_pins_equal_the_spike_findings():
    for value in (
        semantic_model.MODEL_REVISION,
        semantic_model.MODEL_URL,
        semantic_model.MODEL_SHA256,
        semantic_model.TOKENIZER_URL,
        semantic_model.TOKENIZER_SHA256,
    ):
        assert value in _SPIKE, value
    assert semantic_model.MODEL_URL.endswith(f"/{semantic_model.MODEL_REVISION}/onnx/model.onnx")
    assert semantic_model.MODEL_VERSION == "minilm-l6-v2@6fd5d72fe458"
    assert semantic_model.EMBEDDING_DIM == 384
    assert semantic_model.DEFAULT_MODEL_DIR == "models/minilm-l6-v2"


def test_resolve_model_dir_anchors_relative_paths_at_the_repo_root(tmp_path):
    assert semantic_model.resolve_model_dir("models/x") == _REPO / "models" / "x"
    assert semantic_model.resolve_model_dir(str(tmp_path)) == tmp_path


def test_ci_caches_fetches_and_requires_model():
    steps = yaml.safe_load(_CI.read_text(encoding="utf-8"))["jobs"]["test"]["steps"]
    names = [s.get("name", "") for s in steps]
    cache = next(s for s in steps if s.get("uses", "").startswith("actions/cache@"))
    fetch = next(s for s in steps if s.get("name") == "Fetch semantic model")
    run_tests = next(s for s in steps if s.get("name") == "Run tests")

    assert cache["with"]["path"] == "models/minilm-l6-v2"
    assert "hashFiles('app/services/semantic_model.py')" in cache["with"]["key"]
    assert "scripts/fetch_semantic_model.py" in fetch["run"]
    assert steps.index(cache) < steps.index(fetch) < steps.index(run_tests), names
    assert str(run_tests["env"]["HARNESS_REQUIRE_SEMANTIC_MODEL"]) == "1"
    # tests/test_caddy_pin.py selects its install step by this substring.
    assert [n for n in names if "Caddy" in n] == ["Install pinned Caddy"]


def test_dockerfile_runs_fetch_and_sets_model_dir():
    lines = _logical_lines()
    final = lines.index("FROM python:3.11-slim")
    fetch = [i for i, l in enumerate(lines) if "fetch_semantic_model.py" in l and l.startswith("RUN")]
    assert len(fetch) == 1 and fetch[0] > final
    assert "--dir /opt/models/minilm-l6-v2" in lines[fetch[0]]
    assert "ENV DUPLICATE_SEMANTIC_MODEL_DIR=/opt/models/minilm-l6-v2" in lines
    copy_all = lines.index("COPY . .", final)
    spacy = next(i for i, l in enumerate(lines) if "spacy download" in l)
    # After the spaCy layer, before the code copy: a code edit must not redo the download.
    assert spacy < fetch[0] < copy_all
    assert "COPY app/services/semantic_model.py app/services/semantic_model.py" in lines[:copy_all]
    assert "COPY scripts/fetch_semantic_model.py scripts/fetch_semantic_model.py" in lines[:copy_all]


def test_model_dir_is_ignored_by_git_and_docker():
    for name in (".gitignore", ".dockerignore"):
        lines = [l.strip() for l in (_REPO / name).read_text(encoding="utf-8").splitlines()]
        assert "models/" in lines, name


def test_helper_skips_or_fails_when_model_absent(monkeypatch, tmp_path):
    monkeypatch.setattr(semantic_model, "DEFAULT_MODEL_DIR", str(tmp_path / "nowhere"))

    monkeypatch.delenv("HARNESS_REQUIRE_SEMANTIC_MODEL", raising=False)
    with pytest.raises(pytest.skip.Exception, match="semantic model"):
        _semantic_model.model_dir()

    monkeypatch.setenv("HARNESS_REQUIRE_SEMANTIC_MODEL", "1")
    with pytest.raises(pytest.fail.Exception, match="semantic model"):
        _semantic_model.model_dir()


# ---- the fetch script, with a fake opener (no network) ----

class _Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _patched_pins(monkeypatch, script, payloads):
    """Point the script's pins at tiny payloads so nothing large is hashed."""
    files = tuple(
        (name, f"https://example.invalid/{name}", hashlib.sha256(data).hexdigest())
        for name, data in payloads.items()
    )
    real_load = script._load_pins

    def fake_load():
        pins = real_load()
        monkeypatch.setattr(pins, "FILES", files)
        return pins

    monkeypatch.setattr(script, "_load_pins", fake_load)


def test_fetch_downloads_then_skips(monkeypatch, tmp_path, capsys):
    script = _load_script()
    payloads = {"a.bin": b"alpha", "b.bin": b"beta"}
    _patched_pins(monkeypatch, script, payloads)
    calls = []

    def opener(url):
        calls.append(url)
        return _Response(payloads[url.rsplit("/", 1)[1]])

    assert script.main(["--dir", str(tmp_path)], opener=opener) == 0
    assert (tmp_path / "a.bin").read_bytes() == b"alpha"
    assert len(calls) == 2 and not list(tmp_path.glob("*.part"))

    # Second run: present and verified, so nothing is downloaded.
    assert script.main(["--dir", str(tmp_path)], opener=opener) == 0
    assert len(calls) == 2
    assert capsys.readouterr().out.count("skipped") == 2


def test_fetch_refuses_a_hash_mismatch_and_leaves_no_file(monkeypatch, tmp_path, capsys):
    script = _load_script()
    _patched_pins(monkeypatch, script, {"a.bin": b"alpha"})

    assert script.main(["--dir", str(tmp_path)], opener=lambda url: _Response(b"tampered")) == 1
    assert list(tmp_path.iterdir()) == []
    assert "hash mismatch" in capsys.readouterr().out


def test_fetch_replaces_a_corrupt_existing_file(monkeypatch, tmp_path):
    script = _load_script()
    _patched_pins(monkeypatch, script, {"a.bin": b"alpha"})
    (tmp_path / "a.bin").write_bytes(b"corrupt")

    assert script.main(["--dir", str(tmp_path)], opener=lambda url: _Response(b"alpha")) == 0
    assert (tmp_path / "a.bin").read_bytes() == b"alpha"


def test_fetch_script_needs_no_app_import():
    text = (_REPO / "scripts/fetch_semantic_model.py").read_text(encoding="utf-8")
    assert not re.search(r"(?m)^\s*(from|import)\s+app\b", text)
