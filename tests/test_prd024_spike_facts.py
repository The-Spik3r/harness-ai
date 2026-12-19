"""PRD-024 STORY-001: facts from the semantic-duplicates spike, kept as offline tests.

The findings live in `.agents/PRDs/PRD-024-semantic-duplicates/SPIKE.md`. These tests pin
the parts that must not drift silently: the two new dependency pins, the import boundary
(the app imports neither wheel while the feature is off, D10), the git-ignored model
directory, the shape of the seed corpus (F6) and the model version string STORY-007 builds.
No network, no model file (it is not in CI), no database.
"""

import ast
import importlib.metadata
import re
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CORPUS = _REPO_ROOT / "tests" / "fixtures" / "semantic_duplicates_corpus.yaml"

_HARD_NEGATIVE_CLASSES = {
    "identifier",
    "number",
    "quote",
    "negation",
    "entity",
    "language",
    "scope",
    "long-prefix",
}


def test_pins_are_exact_and_installed():
    text = (_REPO_ROOT / "requirements.txt").read_text(encoding="utf-8")

    assert re.search(r"(?m)^onnxruntime==1\.32\.0\s*$", text)
    assert re.search(r"(?m)^tokenizers==0\.23\.3\s*$", text)
    assert importlib.metadata.version("onnxruntime") == "1.32.0"
    assert importlib.metadata.version("tokenizers") == "0.23.3"
    # The pins this story must not have moved.
    assert re.search(r"(?m)^libsql==0\.1\.11\s*$", text)
    assert re.search(r"(?m)^spacy==3\.8\.16\s*$", text)


def test_app_never_imports_onnxruntime_or_tokenizers():
    """PRD-024 D10: with the feature off the app imports neither wheel nor numpy."""
    offenders = []
    for path in (_REPO_ROOT / "app").rglob("*.py"):
        # STORY-007 registers `app/services/embedder.py` here as the one sanctioned importer
        # of onnxruntime / tokenizers (lazily); until then nothing under app/ may import them.
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                names = [node.module]
            for name in names:
                if name.split(".")[0] in {"onnxruntime", "tokenizers", "numpy"}:
                    offenders.append(f"{path.relative_to(_REPO_ROOT).as_posix()}: {name}")
    assert offenders == []


def test_model_dir_is_git_ignored():
    """The downloaded ONNX model (about 90 MB) must never be committed."""
    lines = (_REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "models/" in [line.strip() for line in lines]


def test_seed_corpus_schema():
    pairs = yaml.safe_load(_CORPUS.read_text(encoding="utf-8"))

    assert len(pairs) == 60
    for pair in pairs:
        assert set(pair) == {"a", "b", "label", "profile", "class", "note"}
        assert pair["label"] in {"hold", "answer"}
        assert pair["profile"] in {"chat", "code"}
        assert pair["class"] in _HARD_NEGATIVE_CLASSES | {"paraphrase"}
        assert all(str(pair[k]).strip() for k in ("a", "b", "note"))

    hard = [p for p in pairs if p["class"] != "paraphrase"]
    paraphrases = [p for p in pairs if p["class"] == "paraphrase"]
    assert len(hard) >= 36
    assert all(p["label"] == "answer" for p in hard)
    assert paraphrases and all(p["label"] == "hold" for p in paraphrases)
    assert {p["class"] for p in hard} == _HARD_NEGATIVE_CLASSES


def test_model_version_string():
    """Documents the string STORY-007 builds: the first 12 hex of the model's SHA-256."""
    model_sha256 = "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452"
    assert "minilm-l6-v2@" + model_sha256[:12] == "minilm-l6-v2@6fd5d72fe458"
