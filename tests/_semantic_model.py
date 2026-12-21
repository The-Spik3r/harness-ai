"""Shared helper for tests that need the real semantic model (PRD-024 F2, STORY-007).

The ONNX model and tokenizer are fetched, never committed (`scripts/fetch_semantic_model.py`).
Locally a missing or corrupt copy skips the test; CI sets `HARNESS_REQUIRE_SEMANTIC_MODEL=1`,
so there it FAILS: a skipped real-model test proves nothing. Mirrors `tests/_caddy.py`.
"""

import os
from pathlib import Path

import pytest

from app.services import semantic_model


def model_dir() -> Path:
    """The model directory when both files are present with the pinned hashes, else skip/fail.

    The flag is read at call time so tests can monkeypatch it.
    """
    directory = semantic_model.resolve_model_dir(semantic_model.DEFAULT_MODEL_DIR)
    problem = None
    for name, _url, expected in semantic_model.FILES:
        path = directory / name
        if not path.is_file():
            problem = f"{path} is missing"
        elif semantic_model.sha256_file(path) != expected:
            problem = f"{path} does not match the pinned SHA-256"
        if problem:
            break
    if problem is None:
        return directory
    reason = f"semantic model missing: {problem}; run python scripts/fetch_semantic_model.py"
    if os.environ.get("HARNESS_REQUIRE_SEMANTIC_MODEL") == "1":
        pytest.fail(reason + " (HARNESS_REQUIRE_SEMANTIC_MODEL=1)")
    pytest.skip(reason)
