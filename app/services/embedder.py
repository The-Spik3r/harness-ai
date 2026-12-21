"""In-process sentence embedder for the semantic duplicate tier (PRD-024 section 4, D1, D2, D10).

`onnxruntime`, `tokenizers` and `numpy` are imported only inside `_load` and `embed`, so
importing this module costs nothing and, with `DUPLICATE_SEMANTIC_MODE=off`, nothing
imports it at all (the boot hooks and the pipeline gate on the mode first).

One lock-guarded singleton holds one `Tokenizer` and one `InferenceSession`, shared by
every worker thread (`InferenceSession.run` releases the GIL, SPIKE.md section 3). The
session runs one intra-op and one inter-op thread: the pipeline's own workers provide the
parallelism. The tokenizer is configured once at load and never mutated per call.

Text stays in this process (T7): no message, log line or exception here carries text or a
vector. `warm_up` is the boot check: both files exist, both match the pinned SHA-256, the
library loads them, and a fixed self-test pair scores inside measured bounds.
"""

from __future__ import annotations

import threading
from array import array
from pathlib import Path
from typing import Final, Optional

from app.services import semantic_model
from app.services.semantic_duplicates import MAX_WORDPIECES

MODEL_VERSION: Final = semantic_model.MODEL_VERSION

# Boot self-test (PRD-024 F2). Measured on the pinned model 2026-12-19 (see the report):
# paraphrase pair 0.9704, unrelated pair -0.0696. Bounds sit well inside both, so a wrong
# tokenizer, a corrupt-but-hash-valid load path or a pooling bug fails the boot, while
# normal float noise never does.
_SELF_TEST_PARAPHRASE: Final = (
    "How do I reset my password?",
    "What is the way to reset my password?",
)
_SELF_TEST_UNRELATED: Final = (
    "how do I bake sourdough bread",
    "what is the capital of Peru",
)
PARAPHRASE_MIN: Final = 0.85
UNRELATED_MAX: Final = 0.35


class SemanticModelError(RuntimeError):
    """The model could not be provisioned, loaded or verified.

    The message names the setting, the directory and the failed check, never text.
    """


class _Loaded:
    __slots__ = ("tokenizer", "session", "np")

    def __init__(self, tokenizer, session, np) -> None:
        self.tokenizer = tokenizer
        self.session = session
        self.np = np


_lock = threading.Lock()
_loaded: Optional[_Loaded] = None


def _fail(model_dir: Path, check: str, detail: str) -> SemanticModelError:
    return SemanticModelError(
        f"DUPLICATE_SEMANTIC_MODEL_DIR={model_dir}: {check}: {detail}; "
        "run scripts/fetch_semantic_model.py"
    )


def _load(model_dir_value: str) -> _Loaded:
    model_dir = semantic_model.resolve_model_dir(model_dir_value)
    paths = []
    for name, expected in (
        (semantic_model.MODEL_FILE, semantic_model.MODEL_SHA256),
        (semantic_model.TOKENIZER_FILE, semantic_model.TOKENIZER_SHA256),
    ):
        path = model_dir / name
        if not path.is_file():
            raise _fail(model_dir, "missing file", name)
        if semantic_model.sha256_file(path) != expected:
            raise _fail(model_dir, "hash mismatch", f"{name} does not match the pinned SHA-256")
        paths.append(path)
    try:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(str(paths[1]))
        # The sentence-transformers tokenizer.json ships its own truncation and padding;
        # both are switched off so `token_count` sees the real length and `embed` is the
        # only place that truncates.
        tokenizer.no_truncation()
        tokenizer.no_padding()
        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        session = ort.InferenceSession(
            str(paths[0]), sess_options=options, providers=["CPUExecutionProvider"]
        )
    except Exception as exc:
        raise _fail(model_dir, "load failed", type(exc).__name__) from exc
    return _Loaded(tokenizer, session, np)


def _cosine(a, b) -> float:
    return float(sum(x * y for x, y in zip(a, b)))


def _self_test(model_dir_value: str, loaded: _Loaded) -> None:
    model_dir = semantic_model.resolve_model_dir(model_dir_value)
    try:
        close = _cosine(*(_embed(t, loaded) for t in _SELF_TEST_PARAPHRASE))
        far = _cosine(*(_embed(t, loaded) for t in _SELF_TEST_UNRELATED))
    except Exception as exc:
        raise _fail(model_dir, "self-test", f"inference failed ({type(exc).__name__})") from exc
    if close < PARAPHRASE_MIN or far > UNRELATED_MAX:
        raise _fail(
            model_dir,
            "self-test",
            f"paraphrase pair scored {close:.3f} (need >= {PARAPHRASE_MIN}), "
            f"unrelated pair scored {far:.3f} (need <= {UNRELATED_MAX})",
        )


def _get() -> _Loaded:
    global _loaded
    if _loaded is not None:
        return _loaded
    from app.config import settings

    return _ensure(settings.DUPLICATE_SEMANTIC_MODEL_DIR)


def _ensure(model_dir_value: str) -> _Loaded:
    """Double-checked load. A failed load or self-test is never cached."""
    global _loaded
    if _loaded is not None:
        return _loaded
    with _lock:
        if _loaded is None:
            loaded = _load(model_dir_value)
            # Published only after the self-test: no thread embeds with an unverified model.
            _self_test(model_dir_value, loaded)
            _loaded = loaded
        return _loaded


def warm_up(model_dir: str) -> None:
    """Load, verify and self-test the model. Raises `SemanticModelError` on any failure."""
    _ensure(model_dir)


def reset_for_tests() -> None:
    global _loaded
    with _lock:
        _loaded = None


def token_count(text: str) -> int:
    """Wordpieces including `[CLS]`/`[SEP]`, untruncated (D8 skips anchors over 256)."""
    return len(_get().tokenizer.encode(text).ids)


def _embed(text: str, loaded: Optional[_Loaded] = None) -> array:
    loaded = loaded or _get()
    ids = loaded.tokenizer.encode(text).ids
    if len(ids) > MAX_WORDPIECES:
        # Keep the final [SEP]: same ids as a tokenizer truncating to the window.
        ids = ids[: MAX_WORDPIECES - 1] + ids[-1:]
    np = loaded.np
    input_ids = np.asarray([ids], dtype=np.int64)
    outputs = loaded.session.run(
        None,
        {
            "input_ids": input_ids,
            "attention_mask": np.ones_like(input_ids),
            "token_type_ids": np.zeros_like(input_ids),
        },
    )
    hidden = outputs[0][0]  # [n, 384]; the mask is all ones, so the mean is over every token
    pooled = hidden.mean(axis=0)
    norm = float(np.linalg.norm(pooled))
    if norm == 0.0:
        raise ValueError("embedding has zero norm")
    return array("f", (pooled / norm).astype("float32").tolist())


def embed(text: str) -> array:
    """Unit-length 384-float vector (`array('f')`) of the raw text; no byte format here."""
    return _embed(text)
