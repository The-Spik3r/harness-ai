"""Pinned identity of the semantic-duplicate embedding model (PRD-024 F2, D10).

Stdlib only, on purpose. `scripts/fetch_semantic_model.py` loads this file by path
(no `app` package, no settings, no secrets) and the Dockerfile copies it ahead of
`COPY . .`, so the 90 MB download is not repeated on every code edit. The embedder
imports the same constants, so the fetch script and the loader can never disagree
about which bytes are the model.

Values are SPIKE.md section 2 (pinned to a full Hugging Face commit SHA, never
`main`). A model bump changes `MODEL_SHA256`, which changes `MODEL_VERSION`, which
orphans every stored embedding (a miss, never a false hold) and forces the boot
self-test bounds in `embedder.py` to be re-measured.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Final

MODEL_REVISION: Final = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
_BASE: Final = "https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2/resolve/" + MODEL_REVISION

MODEL_FILE: Final = "model.onnx"
MODEL_URL: Final = _BASE + "/onnx/model.onnx"
MODEL_SHA256: Final = "6fd5d72fe4589f189f8ebc006442dbb529bb7ce38f8082112682524616046452"

TOKENIZER_FILE: Final = "tokenizer.json"
TOKENIZER_URL: Final = _BASE + "/tokenizer.json"
# Pinned separately: a tokenizer change with the same model would silently change
# every vector, and the version string below does not cover it.
TOKENIZER_SHA256: Final = "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037"

MODEL_VERSION: Final = "minilm-l6-v2@" + MODEL_SHA256[:12]
EMBEDDING_DIM: Final = 384
DEFAULT_MODEL_DIR: Final = "models/minilm-l6-v2"

# (file name, url, sha256), in download order.
FILES: Final = (
    (MODEL_FILE, MODEL_URL, MODEL_SHA256),
    (TOKENIZER_FILE, TOKENIZER_URL, TOKENIZER_SHA256),
)

_REPO_ROOT: Final = Path(__file__).resolve().parents[2]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def resolve_model_dir(value: str) -> Path:
    """A relative `DUPLICATE_SEMANTIC_MODEL_DIR` resolves against the repo root.

    The chat UI runs with cwd `chat_ui/`, so a cwd-relative default would look in
    the wrong place there.
    """
    path = Path(value)
    return path if path.is_absolute() else _REPO_ROOT / path
