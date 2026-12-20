"""PRD-024 D10 / STORY-007: with DUPLICATE_SEMANTIC_MODE=off nothing imports the embedder or its
wheels; with it on, both ingresses run the boot check and a bad model stops them."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app
from app.services import embedder
from tests.conftest import child_db_env

REPO_ROOT = Path(__file__).resolve().parents[1]

_OFF_SCRIPT = r"""
import json, sys
from fastapi.testclient import TestClient
from app.main import app
with TestClient(app) as client:
    status = client.get("/health").status_code
watched = ("onnxruntime", "tokenizers", "app.services.embedder")
print(json.dumps({"status": status, "loaded": [m for m in watched if m in sys.modules]}))
"""

_CHAT_UI_SCRIPT = r"""
import json
try:
    import chat_ui.chat_ui
    print(json.dumps({"ok": True}))
except Exception as exc:
    print(json.dumps({"ok": False, "type": type(exc).__name__, "message": str(exc)}))
"""


def _env(database_url_factory, name, **extra):
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(REPO_ROOT / "chat_ui"), str(REPO_ROOT)])}
    env.update(child_db_env(database_url_factory(name)))
    env.update({"OPENROUTER_API_KEY": "test-key", "ADMIN_TOKEN": "test-token"})
    # The fixture database has no seeded users, so the RBAC bootstrap guard would fire.
    env.update({"RBAC_ENABLED": "false", "PII_NLP_MODEL": "en_core_web_sm"})
    env.update({"PATTERNS_FILE": "", "ACTION_POLICY_FILE": "", "PROVIDERS_FILE": "", **extra})
    return env


def _run(script, cwd, env):
    proc = subprocess.run([sys.executable, "-c", script], cwd=str(cwd), env=env, capture_output=True, text=True)
    assert proc.returncode == 0 and proc.stdout.strip(), f"{proc.stdout}\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_off_mode_boot_imports_neither_embedder_nor_onnxruntime(database_url_factory):
    env = _env(database_url_factory, "semantic_off", DUPLICATE_SEMANTIC_MODE="off")
    result = _run(_OFF_SCRIPT, REPO_ROOT, env)
    # numpy is not asserted: the PII stack (spaCy/Presidio) imports it at runtime anyway;
    # the AST guard in test_prd024_spike_facts.py keeps app/ from importing it elsewhere.
    assert result == {"status": 200, "loaded": []}


@pytest.fixture
def _boot(temp_db, monkeypatch):
    # Same reasons as tests/test_main.py::_small_model_and_reset: no seeded users, and a
    # small spaCy model; nothing here is about the PII analyzer.
    monkeypatch.setattr(settings, "RBAC_ENABLED", False)
    monkeypatch.setattr(settings, "PII_REDACTION_ENABLED", False)


def test_lifespan_calls_warm_up_when_on(_boot, monkeypatch):
    calls = []
    monkeypatch.setattr(embedder, "warm_up", lambda model_dir: calls.append(model_dir))
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_MODE", "shadow")
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_MODEL_DIR", "some/dir")
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
    assert calls == ["some/dir"]


def test_lifespan_does_not_call_warm_up_when_off(_boot, monkeypatch):
    calls = []
    monkeypatch.setattr(embedder, "warm_up", lambda model_dir: calls.append(model_dir))
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_MODE", "off")
    with TestClient(app) as client:
        client.get("/health")
    assert calls == []


def test_a_raising_warm_up_stops_startup(_boot, monkeypatch):
    def boom(model_dir):
        raise embedder.SemanticModelError("DUPLICATE_SEMANTIC_MODEL_DIR=x: missing file: model.onnx")

    monkeypatch.setattr(embedder, "warm_up", boom)
    monkeypatch.setattr(settings, "DUPLICATE_SEMANTIC_MODE", "enforce")
    with pytest.raises(embedder.SemanticModelError):
        with TestClient(app):
            pass


def test_chat_ui_boot_stops_on_bad_model(database_url_factory, tmp_path):
    env = _env(
        database_url_factory,
        "semantic_chat_ui",
        DUPLICATE_SEMANTIC_MODE="shadow",
        DUPLICATE_SEMANTIC_MODEL_DIR=str(tmp_path / "no-model"),
    )
    result = _run(_CHAT_UI_SCRIPT, REPO_ROOT / "chat_ui", env)
    assert result["ok"] is False
    assert result["type"] == "SemanticModelError"
    assert "DUPLICATE_SEMANTIC_MODEL_DIR=" in result["message"] and "missing file" in result["message"]
