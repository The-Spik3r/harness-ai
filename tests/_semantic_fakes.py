"""Shared fake embedder for the PRD-024 pipeline and door tests (STORY-008, STORY-009).

A non-test module, like `tests/_semantic_model.py`: a test file imports
`fake_embedder` from here (with `# noqa: F401`, it is a fixture) instead of from
another test module, so no test module is imported for its side effects.
The fake replaces `embed`, `token_count` and `MODEL_VERSION` by name in
`query_pipeline`, so nothing here imports the real embedder or onnxruntime.
"""

import hashlib
import math
from array import array

import pytest

import app.services.query_pipeline as query_pipeline

DIM = 64


class Fake:
    """Deterministic bag-of-words embedder: same words, same unit vector.

    Tokens with a digit are ignored, so two prompts that differ only in a number
    embed identically and the lexical veto is what tells them apart.
    """

    def __init__(self):
        self.embed_calls = []
        self.token_calls = []
        self.fail = False

    def embed(self, text):
        self.embed_calls.append(text)
        if self.fail:
            raise RuntimeError(f"inference exploded on {text}")
        vec = [0.0] * DIM
        for word in text.lower().split():
            if any(ch.isdigit() for ch in word):
                continue
            vec[int(hashlib.md5(word.encode()).hexdigest(), 16) % DIM] += 1.0
        norm = math.sqrt(sum(x * x for x in vec)) or 1.0
        return array("f", [x / norm for x in vec])

    def token_count(self, text):
        self.token_calls.append(text)
        return len(text.split())


@pytest.fixture
def fake_embedder(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(query_pipeline, "embed", fake.embed)
    monkeypatch.setattr(query_pipeline, "token_count", fake.token_count)
    monkeypatch.setattr(query_pipeline, "MODEL_VERSION", "fake@1")
    return fake
