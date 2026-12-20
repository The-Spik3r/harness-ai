"""PRD-024 STORY-012 (F6, D7, D8, OD4, OD8): the real-model precision gate for the semantic tier.

Opt-in (`-m semantic_eval` or `--run-semantic-eval`, see `tests/conftest.py`): it needs the
fetched ONNX model, takes a minute, and prints a report. The default suite and CI never run it.

    pytest tests/test_semantic_eval.py -m semantic_eval -s

Each corpus pair is replayed through the pipeline's own decision functions, not a copy of them:
`_decide` mirrors `query_pipeline._semantic_step` minus the database. `a` is the stored anchor,
`b` the new request. It calls `semantic_duplicates.eligibility` (with the embedder's wordpiece
count), `embedder.embed`, `Candidate` + `encode_embedding` + `veto_fingerprint`, and
`best_match` with the threshold from `settings.semantic_threshold(profile)`. A pair is held
exactly when `best_match` returns a `SemanticMatch`. Scope isolation (user, context, window) is
STORY-011's; the `scope` class here is task scope (summarise versus list).

Gates: no `answer` pair of a hard-negative class is held (precision 1.00 over that subset);
overall precision `TP / (TP + FP)` is at least 0.99 (PRD section 11); at least 90 % of the hard
negatives are eligible, so the gate cannot pass because they were skipped; and at least one
`hold` pair is held, so it is not green merely because nothing is ever held. Recall is printed,
never gated (a miss is a model call, not a wrong answer).
"""

from pathlib import Path

import pytest
import yaml

from app.config import settings
from app.db.models import Candidate
from app.services import embedder
from app.services.semantic_duplicates import (
    SemanticMatch,
    SemanticMiss,
    best_match,
    eligibility,
    encode_embedding,
    veto_fingerprint,
)
from tests._semantic_model import model_dir

pytestmark = pytest.mark.semantic_eval

_CORPUS = Path(__file__).resolve().parent / "fixtures" / "semantic_duplicates_corpus.yaml"
_TS = "2026-12-19 12:00:00"
#: PRD-024 D7 / STORY-001: the value once recommended for `code`, the profile where a near-miss on
#: an identifier is the dangerous case. Since STORY-012 raised the base to 0.98 `code` inherits it
#: (the override stays unset by default); this figure is only printed for comparison.
_CODE_RECOMMENDED = 0.97
_SWEEP = [round(0.90 + 0.01 * i, 2) for i in range(10)]
_MIN_OVERALL_PRECISION = 0.99
_MIN_ELIGIBLE_SHARE = 0.90


@pytest.fixture(scope="module")
def evaluation():
    directory = model_dir()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "DUPLICATE_SEMANTIC_MODE", "enforce")
        mp.setattr(settings, "DUPLICATE_SEMANTIC_PROFILES", "chat,code")
        mp.setattr(settings, "DUPLICATE_SEMANTIC_MODEL_DIR", str(directory))
        mp.setattr(settings, "DUPLICATE_SEMANTIC_THRESHOLD_CODE", None)  # gate `code` as shipped: it inherits
        embedder.reset_for_tests()
        embedder.warm_up(str(directory))
        try:
            yield _Evaluation(yaml.safe_load(_CORPUS.read_text(encoding="utf-8")))
        finally:
            embedder.reset_for_tests()


class _Evaluation:
    def __init__(self, pairs):
        self.pairs = pairs
        self._vectors = {}

    def _vec(self, text):
        if text not in self._vectors:
            self._vectors[text] = embedder.embed(text)
        return self._vectors[text]

    def _eligible(self, profile, text):
        return eligibility(
            settings.DUPLICATE_SEMANTIC_MODE,
            profile,
            settings.semantic_profiles,
            text,
            settings.DUPLICATE_SEMANTIC_MIN_WORDS,
            embedder.token_count(text),
        )

    def decide(self, pair, threshold=None):
        """(outcome, similarity): outcome is held, vetoed, below or one of the skipped_* reasons."""
        profile = pair["profile"]
        for side in ("a", "b"):  # an ineligible anchor is never stored, so nothing can be held
            reason = self._eligible(profile, pair[side])
            if reason is not None:
                return reason, None
        candidate = Candidate(1, _TS, encode_embedding(self._vec(pair["a"])), veto_fingerprint(pair["a"]))
        limit = settings.semantic_threshold(profile) if threshold is None else threshold
        result = best_match(self._vec(pair["b"]), [candidate], limit, pair["b"])
        if isinstance(result, SemanticMatch):
            return "held", result.similarity
        assert isinstance(result, SemanticMiss)
        return result.reason, result.similarity

    def raw_similarity(self, pair):
        """Cosine of the two vectors, whatever the veto and the threshold decided."""
        return sum(x * y for x, y in zip(self._vec(pair["a"]), self._vec(pair["b"])))

    def results(self, threshold=None, profile=None):
        out = []
        for pair in self.pairs:
            if profile is not None and pair["profile"] != profile:
                continue
            outcome, similarity = self.decide(pair, threshold)
            out.append((pair, outcome, similarity))
        return out


def _scores(results):
    tp = sum(1 for p, o, _ in results if o == "held" and p["label"] == "hold")
    fp = sum(1 for p, o, _ in results if o == "held" and p["label"] == "answer")
    holds = sum(1 for p, _, _ in results if p["label"] == "hold")
    precision = tp / (tp + fp) if tp + fp else float("nan")
    recall = tp / holds if holds else float("nan")
    return tp, fp, holds, precision, recall


def _differs(pair):
    """True when the veto separates the pair: the two token sets (so fingerprints) differ."""
    return veto_fingerprint(pair["a"]) != veto_fingerprint(pair["b"])


def _report(ev, results):
    print("\n=== PRD-024 STORY-012 semantic_eval report ===")
    print(
        f"corpus {len(ev.pairs)} pairs; thresholds chat={settings.semantic_threshold('chat')} "
        f"code={settings.semantic_threshold('code')} (inherited, as shipped); model {embedder.MODEL_VERSION}"
    )
    # `veto` counts pairs whose token sets differ, whatever the threshold did: `best_match` only
    # says `vetoed` when the vetoed candidate also reached the threshold, so its reason alone
    # would hide the pairs the veto would have caught at a lower one.
    print(f"{'class':<12}{'pairs':>6}{'held':>6}{'veto':>6}{'no-veto':>8}{'skip':>6}")
    for cls in sorted({p["class"] for p in ev.pairs}):
        rows = [(p, o) for p, o, _ in results if p["class"] == cls]
        held = sum(1 for _, o in rows if o == "held")
        skipped = sum(1 for _, o in rows if o.startswith("skipped"))
        vetoed = sum(1 for p, o in rows if not o.startswith("skipped") and _differs(p))
        print(f"{cls:<12}{len(rows):>6}{held:>6}{vetoed:>6}{len(rows) - skipped - vetoed:>8}{skipped:>6}")
    for profile in ("chat", "code"):
        tp, fp, holds, precision, recall = _scores([r for r in results if r[0]["profile"] == profile])
        print(f"profile {profile}: TP={tp} FP={fp} holds={holds} precision={precision:.4f} recall={recall:.4f}")
    tp, fp, holds, precision, recall = _scores(results)
    print(f"overall: TP={tp} FP={fp} holds={holds} precision={precision:.4f} recall={recall:.4f}")

    answers = [(ev.raw_similarity(p), p, o) for p, o, _ in results if p["label"] == "answer" and not o.startswith("skipped")]
    print("\nhard negatives by raw cosine, top 10 (veto = the token sets differ, so a hold is impossible):")
    for sim, pair, outcome in sorted(answers, key=lambda r: -r[0])[:10]:
        print(f"  {sim:.4f} {'veto' if _differs(pair) else 'NO-VETO':<8} {pair['profile']:<5} {pair['class']:<11} {pair['note'][:70]}")
    print("hard negatives that survive the veto (only the threshold keeps them apart), top 12 by cosine:")
    for sim, pair, outcome in sorted([r for r in answers if not _differs(r[1])], key=lambda r: -r[0])[:12]:
        print(f"  {sim:.4f} {outcome:<5} {pair['profile']:<5} {pair['class']:<11} {pair['note'][:70]}")

    print("\nthreshold sweep (same threshold for both profiles; `best_match` itself decides):")
    print(f"{'thr':>5}{'TP':>5}{'FP':>5}{'prec':>8}{'recall':>8}  FP chat/code")
    for t in _SWEEP:
        sweep = ev.results(threshold=t)
        stp, sfp, _, sprec, srec = _scores(sweep)
        fp_chat = _scores([r for r in sweep if r[0]["profile"] == "chat"])[1]
        fp_code = _scores([r for r in sweep if r[0]["profile"] == "code"])[1]
        print(f"{t:>5.2f}{stp:>5}{sfp:>5}{sprec:>8.4f}{srec:>8.4f}  {fp_chat}/{fp_code}")
    for label, value in (("the shipped base", settings.DUPLICATE_SEMANTIC_THRESHOLD), ("the old recommendation", _CODE_RECOMMENDED)):
        code = _scores(ev.results(threshold=value, profile="code"))
        print(f"code at {label} {value}: TP={code[0]} FP={code[1]} recall={code[4]:.4f}")


def test_precision_gate_on_the_full_corpus(evaluation):
    results = evaluation.results()
    _report(evaluation, results)

    hard = [(p, o, s) for p, o, s in results if p["class"] != "paraphrase"]
    offenders = [(p, o, s) for p, o, s in hard if o == "held"]
    detail = "\n".join(
        f"  {p['class']} {p['profile']} sim={s} raw={evaluation.raw_similarity(p):.4f} {p['note']}\n    a={p['a'][:80]!r}\n    b={p['b'][:80]!r}"
        for p, _, s in offenders
    )
    assert not offenders, f"{len(offenders)} hard negatives were held (veto missed them, threshold reached):\n{detail}"

    tp, fp, holds, precision, _ = _scores(results)
    assert tp > 0, "no hold pair was held: the gate would be green because nothing is ever held"
    assert precision >= _MIN_OVERALL_PRECISION, f"overall precision {precision:.4f} < {_MIN_OVERALL_PRECISION}"

    eligible = [1 for _, o, _ in hard if not o.startswith("skipped")]
    share = len(eligible) / len(hard)
    assert share >= _MIN_ELIGIBLE_SHARE, f"only {share:.2%} of the hard negatives are eligible; the rest passed by being skipped"
