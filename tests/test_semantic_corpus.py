"""PRD-024 STORY-012 (F6): structural checks of the evaluation corpus. No model, default suite.

The corpus is the instrument that sets the shipped threshold, so its shape is pinned: the
quotas below are the story's, and a trimmed file fails here rather than quietly weakening
`tests/test_semantic_eval.py`. Pairs are hand-written and invented; none comes from audit data.
"""

import re
from pathlib import Path

import pytest
import yaml

from app.config import Settings

_ROOT = Path(__file__).resolve().parents[1]
_CORPUS = _ROOT / "tests" / "fixtures" / "semantic_duplicates_corpus.yaml"
_PRD = _ROOT / ".agents" / "PRDs" / "PRD-024-semantic-duplicates" / "PRD.md"

_KEYS = {"a", "b", "label", "profile", "class", "note"}
_HARD_CLASSES = {"identifier", "number", "quote", "negation", "entity", "language", "scope", "long-prefix"}
_CLASS_QUOTAS = {
    "long-prefix": 40,
    "entity": 24,
    "identifier": 16,
    "language": 14,
    "negation": 12,
    "number": 14,
    "scope": 10,
    "quote": 10,
    "paraphrase": 80,
}
_PARAPHRASE_SUBTYPES = {
    "casing": ("casing",),
    "punctuation": ("punctuation",),
    "word order": ("word order", "word-order"),
    "synonym": ("synonym",),
    "filler": ("filler",),
}
_SEED_PAIRS = 60  # STORY-001 wrote these; STORY-012 appends after them
_MIN_WORDS = 4  # the DUPLICATE_SEMANTIC_MIN_WORDS default; both sides must be eligible


@pytest.fixture(scope="module")
def pairs():
    return yaml.safe_load(_CORPUS.read_text(encoding="utf-8"))


def _hard(pairs):
    return [p for p in pairs if p["class"] != "paraphrase"]


def test_schema_and_closed_vocabularies(pairs):
    for pair in pairs:
        assert set(pair) == _KEYS, pair
        assert pair["label"] in {"hold", "answer"}
        assert pair["profile"] in {"chat", "code"}
        assert pair["class"] in _HARD_CLASSES | {"paraphrase"}
        assert all(str(pair[k]).strip() for k in ("a", "b", "note"))
        assert pair["a"] != pair["b"]
        for side in ("a", "b"):
            assert len(pair[side].split()) >= _MIN_WORDS, pair[side]


def test_labels_follow_the_class(pairs):
    assert all(p["label"] == "answer" for p in _hard(pairs))
    assert all(p["label"] == "hold" for p in pairs if p["class"] == "paraphrase")


def test_size_and_hard_negative_share(pairs):
    assert len(pairs) >= 200
    assert len(_hard(pairs)) / len(pairs) >= 0.60


def test_every_class_meets_its_quota(pairs):
    counts = {}
    for p in pairs:
        counts[p["class"]] = counts.get(p["class"], 0) + 1
    assert {c for c in counts} == _HARD_CLASSES | {"paraphrase"}
    for cls, quota in _CLASS_QUOTAS.items():
        assert counts[cls] >= quota, f"{cls}: {counts[cls]} < {quota}"


def test_code_profile_share(pairs):
    code = [p for p in pairs if p["profile"] == "code"]
    assert len(code) >= 36
    assert len([p for p in code if p["class"] != "paraphrase"]) >= 24
    assert len([p for p in code if p["class"] == "paraphrase"]) >= 12


def test_paraphrase_subtypes(pairs):
    notes = [p["note"].casefold() for p in pairs if p["class"] == "paraphrase"]
    for subtype, words in _PARAPHRASE_SUBTYPES.items():
        hits = [n for n in notes if any(w in n for w in words)]
        assert len(hits) >= 12, f"{subtype}: {len(hits)} < 12"


def test_every_hard_negative_says_why(pairs):
    # The first 60 pairs are STORY-001's seed, kept unchanged with their short notes.
    for p in _hard(pairs[_SEED_PAIRS:]):
        assert len(p["note"].split()) >= 5, f"note too short: {p}"


def test_no_duplicate_pairs(pairs):
    seen = set()
    for p in pairs:
        key = (p["a"], p["b"])
        assert key not in seen, key
        seen.add(key)


_LANG_TAG = re.compile(r"^\((es|fr|de|pt)\)")


def test_language_class_covers_non_english_as_answer(pairs):
    # OD3: the English model is not meant to serve other languages, so even a same-language
    # rephrasing must be answered. All language pairs are answer already (hard negatives).
    tagged = [p for p in pairs if p["class"] == "language" and _LANG_TAG.match(p["note"])]
    assert len(tagged) >= 14
    assert len({_LANG_TAG.match(p["note"]).group(1) for p in tagged}) == 4
    rephrasings = [p for p in tagged if "a paraphrase in a language the English model is not meant to serve" in p["note"]]
    assert len(rephrasings) >= 6
    assert all(p["label"] == "answer" for p in tagged)


def test_long_prefix_pairs_share_a_long_opening(pairs):
    long_pairs = [p for p in pairs if p["class"] == "long-prefix"]
    assert {p["profile"] for p in long_pairs} == {"chat", "code"}
    for p in long_pairs:
        a, b = p["a"].split(), p["b"].split()
        assert len(a) >= 60 and len(b) >= 60, p["note"]
        shared = 0
        for x, y in zip(a, b):
            if x != y:
                break
            shared += 1
        assert shared >= 40, p["note"]
        assert len(a) <= 200 and len(b) <= 200, p["note"]


def test_the_two_veto_boundary_cases_are_present(pairs):
    pairs_by_class = [p for p in pairs if p["class"] == "identifier"]
    assert any("fooBar" in p["a"] and "foobar" in p["b"] for p in pairs_by_class)
    entities = [p for p in pairs if p["class"] == "entity"]
    assert any("Alice" in p["a"] and "Bob" in p["b"] for p in entities)
    # Other casing is equal under the veto: a casing paraphrase with a backtick identifier.
    assert any("`getUser`" in p["a"] and "`getuser`" in p["b"] for p in pairs if p["class"] == "paraphrase")


def test_prd_threshold_row_matches_the_settings_default():
    if not _PRD.is_file():
        pytest.skip("PRD file absent")
    row = next(
        (line for line in _PRD.read_text(encoding="utf-8").splitlines() if line.startswith("| `DUPLICATE_SEMANTIC_THRESHOLD`")),
        None,
    )
    assert row is not None, "PRD section 9.4 has no DUPLICATE_SEMANTIC_THRESHOLD row"
    default = Settings.model_fields["DUPLICATE_SEMANTIC_THRESHOLD"].default
    cells = [c.strip().strip("`") for c in row.strip("|").split("|")]
    assert float(cells[1]) == default, f"PRD row says {cells[1]}, Settings default is {default}"
