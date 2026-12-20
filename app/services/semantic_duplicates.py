"""Semantic duplicate decision core (PRD-024 Sections 6.4, 6.5, 6.7; F3, F4; D7, D8).

Pure: no settings, I/O or clock; callers pass every value in. Standard library
only, so it imports with the feature off and never pulls numpy or onnxruntime.
It holds four things: the lexical veto (`distinguishing_tokens`,
`veto_fingerprint`), the embedding codec shared by writer and reader
(`encode_embedding`, `decode_embedding`), the eligibility gate (`eligibility`)
and the best-match decision (`best_match`).

The veto is a precision tool (D7): two prompts that embed close but differ in
an identifier, a number, a quoted string, a URL or a negation are not
duplicates. Proper names are NOT extracted: that is a known gap (OD4), measured
by the STORY-012 corpus.

The token grammar is a stored format: `veto_fingerprint` is written to
`dedup_embeddings.veto_hash`. A grammar change orphans stored hashes, which is
harmless: rows live 24 h and an orphan only fails to match (a miss, never a
false hold).
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from array import array
from dataclasses import dataclass
from typing import Final, FrozenSet, Iterable, Optional, Sequence

from app.db.models import Candidate

# PRD-024 D8: the model window. Longer anchors are skipped, never truncated.
MAX_WORDPIECES: Final = 256

# PRD-024 Section 6.5: the closed set of reasons this module emits. STORY-008
# adds `blocked`, `shadow` and `error` itself; they are not decided here.
SEMANTIC_REASONS: Final = (
    "vetoed",
    "below",
    "no_candidates",
    "skipped_short",
    "skipped_long",
    "skipped_profile",
)

_BACKTICK_RE = re.compile(r"`([^`]+)`")
_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_DOUBLE_QUOTE_RE = re.compile(r"[\"“]([^\"“”]+)[\"”]")
# A single quote opens a quote only outside a word, so `don't` and `it's` are
# not quotes.
_SINGLE_QUOTE_RE = re.compile(r"(?<![\w])'([^']+)'(?![\w])")
_THOUSANDS_RE = re.compile(r"(?<=\d),(?=\d{3}\b)")
_NUM_RE = re.compile(r"(?<![\d.])\d+(?:\.\d+)?")
_INNER_CAPITAL_RE = re.compile(r"[a-z][A-Z]")
_DOTTED_RE = re.compile(r"[^\W\d]\.\w|\w\.[^\W\d]")
_NEG_PREFIX_RE = re.compile(r"^(?:un|non)-\w+$", re.IGNORECASE)
_TRAILING_URL_PUNCT = ".,;:!?)\"'"
_EDGE_LEFT = "([{\"'"
_EDGE_RIGHT_ALWAYS = ".,;:!?\"'"

# Precision over recall: a short, closed presence set.
_NEGATIONS: Final = frozenset(
    {
        "not", "no", "never", "none", "cannot", "without", "stop", "disable",
        "remove", "delete", "avoid",
        "don't", "doesn't", "isn't", "won't", "can't", "shouldn't", "aren't",
        "wasn't",
    }
)


def _sha256_json(value) -> str:
    # Same framing as duplicate_checker._sha256_json (PRD-017); not imported
    # because that module reaches the database.
    framed = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(framed.encode("utf-8")).hexdigest()


def _clean_word(word: str) -> str:
    """Strip sentence punctuation around a word, keeping a call's `()` suffix."""
    word = word.rstrip(_EDGE_RIGHT_ALWAYS).lstrip(_EDGE_LEFT)
    while word and word[-1] in ")]}" and not word.endswith("()"):
        word = word[:-1].rstrip(_EDGE_RIGHT_ALWAYS)
    return word


def _is_identifier(word: str) -> bool:
    return (
        "_" in word
        or "::" in word
        or word.endswith("()")
        or ("/" in word and any(ch.isalpha() for ch in word))
        or _DOTTED_RE.search(word) is not None
        or _INNER_CAPITAL_RE.search(word) is not None
    )


def distinguishing_tokens(text: str) -> FrozenSet[str]:
    """The set of tokens that make two similar prompts different (F3, D7).

    Classes are namespaced so they cannot collide: `id:` (backtick spans and
    identifier-shaped words), `num:`, `q:` (quoted strings), `url:` (URLs and
    e-mails) and `neg:` (negations). Everything is casefolded, so casing,
    punctuation, filler words and word order do not change the set. The one
    case-sensitive step is detection: an inner capital (`fooBar`) is what marks
    a camelCase word as an identifier, so `foobar` is not one.
    """
    rest = text.replace("’", "'")
    tokens: set = set()

    def take(pattern, prefix, normalise):
        nonlocal rest
        for match in pattern.finditer(rest):
            value = normalise(match.group(1 if pattern.groups else 0))
            if value:
                tokens.add(prefix + value)
        rest = pattern.sub(" ", rest)

    def collapse(value: str) -> str:
        return " ".join(value.casefold().split())

    take(_BACKTICK_RE, "id:", collapse)
    take(_URL_RE, "url:", lambda v: v.rstrip(_TRAILING_URL_PUNCT).casefold())
    take(_EMAIL_RE, "url:", lambda v: v.rstrip(_TRAILING_URL_PUNCT).casefold())
    take(_DOUBLE_QUOTE_RE, "q:", collapse)
    take(_SINGLE_QUOTE_RE, "q:", collapse)

    for number in _NUM_RE.findall(_THOUSANDS_RE.sub("", rest)):
        tokens.add("num:" + number)

    for raw in rest.split():
        word = _clean_word(raw)
        if not word:
            continue
        if _is_identifier(word):
            tokens.add("id:" + word.casefold())
        folded = word.casefold()
        if folded in _NEGATIONS or _NEG_PREFIX_RE.match(word):
            tokens.add("neg:" + folded)
    return frozenset(tokens)


def veto_fingerprint(text: str) -> str:
    """SHA-256 of the sorted token set as compact JSON (stored as `veto_hash`)."""
    return _sha256_json(sorted(distinguishing_tokens(text)))


def encode_embedding(vec: Sequence[float]) -> bytes:
    """Float32 little-endian bytes of a vector (the BLOB format, Section 6.3).

    Does not normalise: the embedder L2-normalises at write time (F2).
    """
    packed = array("f", vec)
    if sys.byteorder == "big":
        packed.byteswap()
    return packed.tobytes()


def decode_embedding(blob: bytes) -> Sequence[float]:
    """Inverse of `encode_embedding`; the dimension is whatever the blob holds."""
    if len(blob) % 4 != 0:
        raise ValueError(f"embedding blob length {len(blob)} is not a multiple of 4")
    packed = array("f")
    packed.frombytes(blob)
    if sys.byteorder == "big":
        packed.byteswap()
    return packed


@dataclass(frozen=True)
class SemanticMatch:
    """The best surviving candidate at or above the threshold (F4)."""

    audit_id: int
    timestamp: str
    similarity: float


@dataclass(frozen=True)
class SemanticMiss:
    """Why no semantic duplicate was found. `reason` is one of SEMANTIC_REASONS.

    `audit_id` and `similarity` carry the nearest candidate when there was one
    (`vetoed`, `below`) and are None for `no_candidates` and the `skipped_*`
    words.
    """

    reason: str
    audit_id: Optional[int] = None
    similarity: Optional[float] = None

    def __post_init__(self):
        if self.reason not in SEMANTIC_REASONS:
            raise ValueError(
                f"semantic miss reason {self.reason!r} is not one of "
                f"{', '.join(SEMANTIC_REASONS)}"
            )


def eligibility(
    mode: str,
    profile: str,
    profiles,
    anchor_text: str,
    min_words: int,
    token_count: int,
) -> Optional[str]:
    """None when the anchor may be embedded, else the `skipped_*` reason (D8).

    Order: profile, short, long. Words are `len(anchor_text.split())`;
    `token_count` is the embedder's wordpiece count, passed in. The pipeline
    never calls this with mode off (D10); if it does it behaves like any other
    mode, so callers must gate on mode first.
    """
    if profile not in profiles:
        return "skipped_profile"
    if len(anchor_text.split()) < min_words:
        return "skipped_short"
    if token_count > MAX_WORDPIECES:
        return "skipped_long"
    return None


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def best_match(
    vec: Sequence[float],
    candidates: Iterable[Candidate],
    threshold: float,
    anchor_text: str,
):
    """Decide the semantic outcome for one anchor (F4).

    `vec` and every stored vector are L2-normalised, so cosine is the dot
    product. A candidate whose blob does not decode, or whose dimension differs
    from `vec`, is skipped (a corrupt or foreign row cannot match; raising
    would hold the user for one bad row), so "no candidates" means no usable
    ones. Survivors share the anchor's veto hash; the best survivor (ties: the
    earliest timestamp, then the lowest audit_id) is a match when its unrounded
    similarity reaches `threshold`. Otherwise the miss is `vetoed` when the best
    vetoed candidate reached the threshold, else `below`. Reported similarity is
    rounded to 4 places; the threshold test is not.
    """
    anchor_hash = veto_fingerprint(anchor_text)
    survivors = []
    vetoed = []
    for cand in candidates:
        try:
            stored = decode_embedding(cand.embedding)
        except ValueError:
            continue
        if len(stored) != len(vec):
            continue
        entry = (-_dot(vec, stored), cand.timestamp, cand.audit_id)
        (survivors if cand.veto_hash == anchor_hash else vetoed).append(entry)

    if not survivors and not vetoed:
        return SemanticMiss("no_candidates")

    best_survivor = min(survivors) if survivors else None
    best_vetoed = min(vetoed) if vetoed else None

    if best_survivor is not None and -best_survivor[0] >= threshold:
        neg_sim, timestamp, audit_id = best_survivor
        return SemanticMatch(audit_id, timestamp, round(-neg_sim, 4))
    if best_vetoed is not None and -best_vetoed[0] >= threshold:
        return SemanticMiss("vetoed", best_vetoed[2], round(-best_vetoed[0], 4))
    nearest = best_survivor if best_survivor is not None else best_vetoed
    return SemanticMiss("below", nearest[2], round(-nearest[0], 4))
