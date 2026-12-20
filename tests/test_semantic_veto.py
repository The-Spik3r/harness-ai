"""PRD-024 STORY-006: semantic_duplicates, the pure eligibility / veto / best-match core.

No database, no embedder: vectors are built by hand so cosine similarities are
exact (`_with_cos`)."""

import hashlib
import inspect
import json
import math
import subprocess
import sys
import time
from pathlib import Path

import pytest

import app.services.semantic_duplicates as sd
from app.db.models import Candidate
from app.services.semantic_duplicates import (
    SEMANTIC_REASONS,
    SemanticMatch,
    SemanticMiss,
    best_match,
    decode_embedding,
    distinguishing_tokens,
    eligibility,
    encode_embedding,
    veto_fingerprint,
)

TS = "2026-12-19T10:00:00Z"
ANCHOR = "why is load_users() slow in 3 cases"


_REPO_ROOT = Path(__file__).resolve().parents[1]


def _unit(*components, dim=384):
    vec = list(components) + [0.0] * (dim - len(components))
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec]


def _with_cos(c, dim=384):
    """A unit vector whose cosine with `_unit(1.0)` is exactly c."""
    return _unit(c, math.sqrt(1 - c * c), dim=dim)


def _cand(audit_id, vec, text=ANCHOR, ts=TS):
    return Candidate(audit_id, ts, encode_embedding(vec), veto_fingerprint(text))


# --- distinguishing tokens (AC1) ---------------------------------------------

_DIFFERING = [
    ("fix load_users()", "fix load_user()"),
    ("fix `alpha` now", "fix `beta` now"),
    ("see utils.helpers", "see utils.other"),
    ("call std::map", "call std::set"),
    ("open src/a.py", "open src/b.py"),
    ("retry 3 times", "retry 4 times"),
    ("costs 3.5 units", "costs 3.6 units"),
    ("report for Q3", "report for Q4"),
    ("ticket #123", "ticket #124"),
    ('rename to "alpha"', 'rename to "beta"'),
    ("rename to 'alpha'", "rename to 'beta'"),
    ("read https://a.com/x", "read https://a.com/y"),
    ("mail a@b.com", "mail c@d.com"),
    ("enable the cache", "do not enable the cache"),
    ("install it", "un-install it"),
    ("enable it", "never enable it"),
    ("run it", "run it without flags"),
]

_EQUAL = [
    ("Fix Load_Users() Now", "fix load_users() now"),
    ("fix load_users()!", "fix load_users()"),
    ("please kindly fix load_users() thanks", "fix load_users()"),
    ("retry 3 times quickly", "quickly retry 3 times"),
    ("pay 1,000", "pay 1000"),
    ('say "Hello  World"', "say 'hello world'"),
    ("Fooo_Bar", "fooo_bar"),
    ("a b", "b, a."),
]


@pytest.mark.parametrize("a,b", _DIFFERING)
def test_distinguishing_tokens_differ_per_class(a, b):
    assert distinguishing_tokens(a) != distinguishing_tokens(b)
    assert veto_fingerprint(a) != veto_fingerprint(b)


@pytest.mark.parametrize("a,b", _EQUAL)
def test_distinguishing_tokens_equal_under_noise(a, b):
    assert distinguishing_tokens(a) == distinguishing_tokens(b)
    assert veto_fingerprint(a) == veto_fingerprint(b)


def test_distinguishing_tokens_classes_and_normalisation():
    tokens = distinguishing_tokens("Q3 v2 #12 1,000 3.5 `x y`")
    assert tokens == {"num:3", "num:2", "num:12", "num:1000", "num:3.5", "id:x y"}


def test_distinguishing_tokens_contractions_are_not_quotes():
    assert distinguishing_tokens("it's fine, don't worry") == {"neg:don't"}
    assert distinguishing_tokens("it’s fine, don’t worry") == {"neg:don't"}


def test_distinguishing_tokens_sentence_final_period_is_not_an_identifier():
    assert distinguishing_tokens("this is the end.") == frozenset()
    assert distinguishing_tokens("understand until later") == frozenset()


def test_distinguishing_tokens_empty_text():
    assert distinguishing_tokens("") == frozenset()
    assert veto_fingerprint("") == veto_fingerprint("   ")


def test_veto_fingerprint_shape_and_pinned_literal():
    digest = veto_fingerprint(ANCHOR)
    assert len(digest) == 64 and set(digest) <= set("0123456789abcdef")
    # The stored format: SHA-256 of the sorted token list as compact JSON.
    framed = '["id:load_users()","num:3"]'
    assert json.dumps(sorted(distinguishing_tokens(ANCHOR)), separators=(",", ":")) == framed
    assert digest == hashlib.sha256(framed.encode("utf-8")).hexdigest()
    assert digest == "44188bf960cd4c17b000bd8a2535ad35ed4256210f5325f3fedeee349d8a1894"


# --- codec -------------------------------------------------------------------


def test_codec_round_trip_and_layout():
    assert encode_embedding([1.0]) == b"\x00\x00\x80?"
    for dim in (3, 384):
        vec = _unit(*range(1, dim + 1), dim=dim)
        back = decode_embedding(encode_embedding(vec))
        assert len(back) == dim
        assert all(abs(x - y) < 1e-6 for x, y in zip(vec, back))


def test_decode_embedding_rejects_a_ragged_blob():
    with pytest.raises(ValueError, match="not a multiple of 4"):
        decode_embedding(b"\x00\x00\x00")


# --- best_match (AC2, AC3) ---------------------------------------------------

_Q = _unit(1.0)


def test_best_match_returns_the_match_above_threshold():
    result = best_match(_Q, [_cand(7, _with_cos(0.97))], 0.95, ANCHOR)
    assert result == SemanticMatch(7, TS, 0.97)


def test_best_match_threshold_is_inclusive_and_unrounded():
    # Stored vectors are float32, so use an exactly representable similarity.
    assert isinstance(best_match(_Q, [_cand(1, _unit(1.0))], 1.0, ANCHOR), SemanticMatch)
    # 0.94996 rounds to 0.95 for the report, but the comparison is unrounded.
    miss = best_match(_Q, [_cand(1, _with_cos(0.94996))], 0.95, ANCHOR)
    assert miss == SemanticMiss("below", 1, 0.95)


def test_best_match_tie_goes_to_the_earliest_then_lowest_id():
    v = _with_cos(0.99)
    cands = [
        _cand(5, v, ts="2026-12-19T09:00:02Z"),
        _cand(9, v, ts="2026-12-19T09:00:01Z"),
        _cand(3, v, ts="2026-12-19T09:00:01Z"),
    ]
    assert best_match(_Q, cands, 0.95, ANCHOR).audit_id == 3


def test_best_match_higher_similarity_beats_earlier():
    cands = [
        _cand(1, _with_cos(0.96), ts="2026-12-19T08:00:00Z"),
        _cand(2, _with_cos(0.99), ts="2026-12-19T09:00:00Z"),
    ]
    assert best_match(_Q, cands, 0.95, ANCHOR).audit_id == 2


def test_best_match_veto_drops_the_best_and_the_next_survivor_wins():
    cands = [
        _cand(1, _with_cos(0.999), text="why is load_users() slow in 4 cases"),
        _cand(2, _with_cos(0.97)),
    ]
    assert best_match(_Q, cands, 0.95, ANCHOR) == SemanticMatch(2, TS, 0.97)


def test_best_match_vetoed_miss_carries_the_vetoed_candidate():
    other = "why is load_users() slow in 4 cases"
    miss = best_match(_Q, [_cand(4, _with_cos(0.99), text=other)], 0.95, ANCHOR)
    assert miss == SemanticMiss("vetoed", 4, 0.99)


def test_best_match_vetoed_below_threshold_is_below():
    other = "why is load_users() slow in 4 cases"
    miss = best_match(_Q, [_cand(4, _with_cos(0.5), text=other)], 0.95, ANCHOR)
    assert miss == SemanticMiss("below", 4, 0.5)


def test_best_match_below_carries_the_best_survivor():
    cands = [_cand(1, _with_cos(0.6)), _cand(2, _with_cos(0.8))]
    assert best_match(_Q, cands, 0.95, ANCHOR) == SemanticMiss("below", 2, 0.8)


def test_best_match_no_candidates():
    assert best_match(_Q, [], 0.95, ANCHOR) == SemanticMiss("no_candidates")


def test_best_match_skips_wrong_dimension_and_corrupt_blobs():
    bad_dim = _cand(1, _unit(1.0, dim=3))
    corrupt = Candidate(2, TS, b"\x00\x01\x02", veto_fingerprint(ANCHOR))
    assert best_match(_Q, [bad_dim, corrupt], 0.95, ANCHOR) == SemanticMiss("no_candidates")
    good = _cand(3, _with_cos(0.98))
    assert best_match(_Q, [bad_dim, corrupt, good], 0.95, ANCHOR).audit_id == 3


def test_best_match_rounds_to_four_places():
    result = best_match(_Q, [_cand(1, _with_cos(0.9712345))], 0.95, ANCHOR)
    assert result.similarity == 0.9712


def test_semantic_miss_rejects_an_unknown_reason():
    with pytest.raises(ValueError, match="vetoed"):
        SemanticMiss("bogus")


def test_semantic_reasons_are_the_prd_words():
    assert SEMANTIC_REASONS == (
        "vetoed", "below", "no_candidates",
        "skipped_short", "skipped_long", "skipped_profile",
    )


def test_results_are_frozen():
    with pytest.raises(Exception):
        SemanticMatch(1, TS, 0.9).audit_id = 2
    with pytest.raises(Exception):
        SemanticMiss("below").reason = "vetoed"


def test_best_match_200x384_is_fast():
    # A regression bound, not a benchmark.
    cands = [_cand(i, _with_cos(0.5 + i / 1000)) for i in range(200)]
    start = time.perf_counter()
    best_match(_Q, cands, 0.95, ANCHOR)
    assert time.perf_counter() - start < 0.5


# --- eligibility (AC4) -------------------------------------------------------

_PROFILES = frozenset({"chat"})


def _elig(mode="shadow", profile="chat", text="one two three four", min_words=4, tokens=10):
    return eligibility(mode, profile, _PROFILES, text, min_words, tokens)


def test_eligibility_eligible_returns_none():
    assert _elig() is None


def test_eligibility_order_is_profile_then_short_then_long():
    assert _elig(profile="other", text="a", tokens=999) == "skipped_profile"
    assert _elig(text="a", tokens=999) == "skipped_short"
    assert _elig(tokens=999) == "skipped_long"


def test_eligibility_word_and_token_boundaries():
    assert _elig(text="a b c", min_words=3) is None
    assert _elig(text="a b", min_words=3) == "skipped_short"
    assert _elig(tokens=256) is None
    assert _elig(tokens=257) == "skipped_long"
    assert _elig(text="a  b\tc\nd", min_words=4) is None


def test_eligibility_off_is_not_special():
    assert _elig(mode="off") == _elig(mode="shadow")
    assert _elig(mode="off", tokens=999) == _elig(mode="shadow", tokens=999)


# --- purity ------------------------------------------------------------------


def test_semantic_duplicates_is_pure():
    source = inspect.getsource(sd)
    lowered = source.lower()
    for banned in (
        "import numpy", "import onnxruntime", "import tokenizers", "import sqlite",
        "libsql", "import logging", "import requests", "import time",
        "import datetime", "import os", "app.config", "app.db.database",
        "pii", "redact", "presidio",
    ):
        assert banned not in lowered, banned
    assert "numpy" not in vars(sd)
    # Importing the module must not load the inference runtime. Checked in a
    # fresh interpreter (PRD-024 STORY-007 fix): in the suite, the real-model
    # embedder tests may already have loaded onnxruntime into this process.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, app.services.semantic_duplicates; "
            "print(sorted(m for m in ('onnxruntime', 'tokenizers', 'numpy') if m in sys.modules))",
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == "[]", probe.stdout
