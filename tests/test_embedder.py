"""PRD-024 STORY-007: the in-process embedder. Real-model tests use `tests/_semantic_model.model_dir()`
(skip locally when the model is not fetched, fail in CI). The rest use tmp dirs and fakes."""

import shutil
import threading

import pytest

from app.services import embedder, semantic_model
from app.services.semantic_duplicates import MAX_WORDPIECES, encode_embedding
from tests._semantic_model import model_dir


@pytest.fixture(autouse=True)
def _reset():
    embedder.reset_for_tests()
    yield
    embedder.reset_for_tests()


@pytest.fixture
def real(monkeypatch):
    directory = model_dir()
    embedder.warm_up(str(directory))
    return directory


def _dot(a, b):
    return sum(x * y for x, y in zip(a, b))


# ---- real model ----

def test_embed_is_unit_384_and_encodes_to_1536_bytes(real):
    vec = embedder.embed("How do I reset my password?")
    assert len(vec) == semantic_model.EMBEDDING_DIM == 384
    assert _dot(vec, vec) == pytest.approx(1.0, abs=1e-4)
    assert len(encode_embedding(vec)) == 1536
    assert embedder.embed("How do I reset my password?") == vec
    assert embedder.MODEL_VERSION == "minilm-l6-v2@6fd5d72fe458"


def test_paraphrase_scores_above_unrelated(real):
    a = embedder.embed("How do I reset my password?")
    near = embedder.embed("What is the way to reset my password?")
    far = embedder.embed("what is the capital of Peru")
    assert _dot(a, near) > 0.85 > 0.35 > _dot(a, far)


def test_token_count_includes_special_tokens_and_is_untruncated(real):
    assert embedder.token_count("hello") == 3  # [CLS] hello [SEP]
    assert embedder.token_count("word " * 300) == 302  # not capped at the tokenizer's shipped 128


def test_truncation_keeps_final_sep(real):
    from tokenizers import Tokenizer

    text = "word " * 300
    reference = Tokenizer.from_file(str(real / semantic_model.TOKENIZER_FILE))
    reference.enable_truncation(max_length=MAX_WORDPIECES)
    reference.no_padding()
    loaded = embedder._get()
    ids = loaded.tokenizer.encode(text).ids
    assert len(ids) > MAX_WORDPIECES
    assert ids[: MAX_WORDPIECES - 1] + ids[-1:] == reference.encode(text).ids
    assert len(embedder.embed(text)) == 384


def test_tokenizer_is_configured_once_with_truncation_and_padding_off(real):
    tok = embedder._get().tokenizer
    assert tok.truncation is None and tok.padding is None


def test_concurrent_embeds_equal_serial(real):
    texts = [f"question number {i} about configuring the server" for i in range(32)]
    serial = [embedder.embed(t) for t in texts]
    out = [None] * len(texts)

    def work(i):
        out[i] = embedder.embed(texts[i])

    threads = [threading.Thread(target=work, args=(i,)) for i in range(len(texts))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    for a, b in zip(serial, out):
        assert _dot(a, b) == pytest.approx(1.0, abs=1e-4)


def test_session_runs_one_thread_cpu_only(real, monkeypatch):
    import onnxruntime as ort

    seen = {}
    real_session = ort.InferenceSession

    def spy(path, sess_options=None, providers=None, **kw):
        seen["intra"] = sess_options.intra_op_num_threads
        seen["inter"] = sess_options.inter_op_num_threads
        seen["providers"] = providers
        return real_session(path, sess_options=sess_options, providers=providers, **kw)

    monkeypatch.setattr(ort, "InferenceSession", spy)
    embedder.reset_for_tests()
    embedder.warm_up(str(real))
    assert seen == {"intra": 1, "inter": 1, "providers": ["CPUExecutionProvider"]}


# ---- boot failures (tmp dirs, no real inference needed except the self-test case) ----

def _assert_names(exc, directory, check):
    message = str(exc.value)
    assert "DUPLICATE_SEMANTIC_MODEL_DIR=" in message
    assert str(directory) in message
    assert check in message
    assert "scripts/fetch_semantic_model.py" in message


def test_missing_file_names_setting_path_and_check(tmp_path):
    with pytest.raises(embedder.SemanticModelError) as exc:
        embedder.warm_up(str(tmp_path))
    _assert_names(exc, tmp_path, "missing file")


@pytest.mark.parametrize("victim", [semantic_model.MODEL_FILE, semantic_model.TOKENIZER_FILE])
def test_hash_mismatch_on_either_file(real, tmp_path, victim):
    embedder.reset_for_tests()
    for name in (semantic_model.MODEL_FILE, semantic_model.TOKENIZER_FILE):
        if name == victim:
            (tmp_path / name).write_bytes(b"tampered")
        else:
            shutil.copy(real / name, tmp_path / name)
    with pytest.raises(embedder.SemanticModelError) as exc:
        embedder.warm_up(str(tmp_path))
    _assert_names(exc, tmp_path, "hash mismatch")
    assert victim in str(exc.value)


def test_self_test_failure_names_the_check_and_is_not_cached(real, monkeypatch):
    embedder.reset_for_tests()
    monkeypatch.setattr(embedder, "PARAPHRASE_MIN", 1.01)
    with pytest.raises(embedder.SemanticModelError) as exc:
        embedder.warm_up(str(real))
    _assert_names(exc, real, "self-test")
    assert embedder._loaded is None

    monkeypatch.setattr(embedder, "PARAPHRASE_MIN", 0.85)
    embedder.warm_up(str(real))  # a failure does not poison the next warm_up
    assert embedder._loaded is not None


def test_unrelated_bound_is_enforced(real, monkeypatch):
    embedder.reset_for_tests()
    monkeypatch.setattr(embedder, "UNRELATED_MAX", -0.99)
    with pytest.raises(embedder.SemanticModelError, match="self-test"):
        embedder.warm_up(str(real))


def test_library_failure_is_a_load_failed_error_without_leaking_detail(real, tmp_path, monkeypatch):
    embedder.reset_for_tests()
    monkeypatch.setattr(semantic_model, "MODEL_SHA256", semantic_model.sha256_file(real / "tokenizer.json"))
    shutil.copy(real / semantic_model.TOKENIZER_FILE, tmp_path / semantic_model.MODEL_FILE)  # not an ONNX file
    shutil.copy(real / semantic_model.TOKENIZER_FILE, tmp_path / semantic_model.TOKENIZER_FILE)
    with pytest.raises(embedder.SemanticModelError) as exc:
        embedder.warm_up(str(tmp_path))
    _assert_names(exc, tmp_path, "load failed")
    assert exc.value.__cause__ is not None


def test_relative_dir_resolves_against_the_repo_root(real, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    embedder.warm_up(semantic_model.DEFAULT_MODEL_DIR)
    assert embedder._loaded is not None


def test_zero_norm_raises_value_error(real, monkeypatch):
    class _Zeros:
        def run(self, *_a, **_k):
            import numpy as np

            return [np.zeros((1, 3, 384), dtype="float32")]

    monkeypatch.setattr(embedder._get(), "session", _Zeros())
    with pytest.raises(ValueError):
        embedder.embed("anything")
