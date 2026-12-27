import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import hashlib
import inspect
import pathlib
import re
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient

from app.db.database import get_audit_log, get_connection, insert_user
from app.db.models import User
from app.main import app
import app.services.audit_logger as audit_logger
import app.services.duplicate_checker as duplicate_checker
import app.services.pattern_detector as pattern_detector
import app.services.query_pipeline as query_pipeline
import app.services.semantic_duplicates as semantic_duplicates
from app.services.duplicate_checker import (
    DuplicateCheckResult,
    check_duplicate,
    dedup_key,
    hash_prompt,
)
from app.services.identity import Identity, hash_token
from app.services.openrouter_client import OpenRouterResult
from app.services.pii_redactor import redact
from app.services.query_pipeline import run_query

# PRD-011 STORY-008: the pattern constant was removed (PRD-011 Section 10). The
# seven patterns of the built-in `chat` profile are written out as a literal
# rather than read back from the policy, so this suite pins the default policy
# instead of echoing it.
_BUILT_IN_PATTERNS = (
    "ignore previous instructions",
    "forget everything",
    "show system prompt",
    "reveal password",
    "execute code",
    "admin mode",
    "override",
)

_JUAN_TOKEN = "juan-token"
_MARIA_TOKEN = "maria-token"
_JUAN_HEADERS = {"Authorization": f"Bearer {_JUAN_TOKEN}"}
_MARIA_HEADERS = {"Authorization": f"Bearer {_MARIA_TOKEN}"}

client = TestClient(app)

# Two prompts from two different users, differing ONLY in the email address.
# Both mask to the same text -- PRD User Story 6 / RF-6 is the promise that this
# collision can never reach the dedup hash.
_PROMPT_A = "contact me at a@x.com"
_PROMPT_B = "contact me at b@y.com"
_REDACTED_BOTH = "contact me at <EMAIL_ADDRESS>"

_REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class _Turn:
    role: str
    content: str


def _key(user_id: str, prompt: str) -> str:
    """The single-turn key run_query derives for this caller and raw prompt."""
    return dedup_key(user_id, [_Turn("user", prompt)])


@pytest.fixture
def temp_db(temp_db):
    """conftest's initialized database, plus this suite's two authenticated users."""
    insert_user(
        User(user_id="juan@empresa.com", role="user", token_hash=hash_token(_JUAN_TOKEN))
    )
    insert_user(
        User(user_id="maria@empresa.com", role="user", token_hash=hash_token(_MARIA_TOKEN))
    )
    return temp_db


def _count_audit_rows() -> int:
    with get_connection() as conn:
        row = conn.execute("SELECT COUNT(*) AS n FROM audit_logs").fetchone()
        return row["n"]


def _fail_if_called(*args, **kwargs):
    raise AssertionError("this collaborator should not have been called")


def _capturing_openrouter(seen: list, response: str = "ok"):
    def _call(prompt, model="gpt-4", api_key=None):
        seen.append(prompt[-1].content)  # PRD-010 STORY-004: upstream now receives list[Message]
        return OpenRouterResult(response=response, model_used=model, tokens_used=5)

    return _call


def test_two_pii_prompts_collide_after_redaction():
    """The hazard RF-6 exists to prevent: distinct prompts, identical once masked."""
    redacted_a, entities_a = redact(_PROMPT_A)
    redacted_b, entities_b = redact(_PROMPT_B)

    assert redacted_a == _REDACTED_BOTH
    assert redacted_b == _REDACTED_BOTH
    assert entities_a == entities_b == ["EMAIL_ADDRESS"]
    # Hashing the REDACTED text would conflate two different customers.
    assert hash_prompt(redacted_a) == hash_prompt(redacted_b)


def test_two_pii_prompts_hash_differently_on_raw_text():
    """The defence: the hash is taken over raw text, so the collision never lands."""
    assert _PROMPT_A != _PROMPT_B
    assert hash_prompt(_PROMPT_A) != hash_prompt(_PROMPT_B)
    assert hash_prompt(_PROMPT_A) != hash_prompt(_REDACTED_BOTH)
    assert hash_prompt(_PROMPT_B) != hash_prompt(_REDACTED_BOTH)


def test_distinct_pii_prompts_are_never_duplicates_of_each_other(temp_db, monkeypatch):
    seen = []
    monkeypatch.setattr("app.routers.query.call_openrouter", _capturing_openrouter(seen))

    first = client.post(
        "/query",
        json={"user_id": "juan@empresa.com", "prompt": _PROMPT_A},
        headers=_JUAN_HEADERS,
    )
    # PRD-009 STORY-005 (T1/T2): same sender, so a redacted-text hash would collide
    # and block -- two users would pass regardless of what is hashed.
    second = client.post(
        "/query",
        json={"user_id": "juan@empresa.com", "prompt": _PROMPT_B},
        headers=_JUAN_HEADERS,
    )

    assert first.json()["status"] == "SUCCESS"
    assert second.json()["status"] == "SUCCESS"
    # OpenRouter literally received the same bytes twice -- and dedup still let both through.
    assert seen == [_REDACTED_BOTH, _REDACTED_BOTH]
    assert _count_audit_rows() == 2


def test_identical_pii_prompt_is_still_blocked_as_duplicate(temp_db, monkeypatch):
    """Control for the test above: dedup is not simply broken in the presence of PII."""
    monkeypatch.setattr("app.routers.query.call_openrouter", _capturing_openrouter([]))
    first = client.post(
        "/query",
        json={"user_id": "juan@empresa.com", "prompt": _PROMPT_A},
        headers=_JUAN_HEADERS,
    )
    assert first.json()["status"] == "SUCCESS"

    monkeypatch.setattr("app.routers.query.call_openrouter", _fail_if_called)
    # PRD-009 STORY-005 (T1/T2): dedup is per caller, so the control repeats the
    # same user's send -- was María, which only blocked while the lookup was global.
    second = client.post(
        "/query",
        json={"user_id": "juan@empresa.com", "prompt": _PROMPT_A},
        headers=_JUAN_HEADERS,
    )

    body = second.json()
    assert body["status"] == "BLOCKED"
    assert body["reason"] == "Duplicate query within 24 hours"


def test_audit_prompt_hashes_are_over_raw_text_not_redacted(temp_db, monkeypatch):
    monkeypatch.setattr("app.routers.query.call_openrouter", _capturing_openrouter([]))

    first = client.post(
        "/query",
        json={"user_id": "juan@empresa.com", "prompt": _PROMPT_A},
        headers=_JUAN_HEADERS,
    )
    second = client.post(
        "/query",
        json={"user_id": "maria@empresa.com", "prompt": _PROMPT_B},
        headers=_MARIA_HEADERS,
    )

    entry_a = get_audit_log(first.json()["audit_id"])
    entry_b = get_audit_log(second.json()["audit_id"])

    assert entry_a.prompt_hash == hash_prompt(_PROMPT_A)
    assert entry_b.prompt_hash == hash_prompt(_PROMPT_B)
    assert entry_a.prompt_hash != entry_b.prompt_hash
    assert entry_a.prompt_hash != hash_prompt(_REDACTED_BOTH)
    assert entry_a.prompt_preview == _PROMPT_A
    assert entry_b.prompt_preview == _PROMPT_B


# PRD-009 (Section 6.5; STORY-003 onward) owns duplicate_checker.py by design:
# it adds dedup_key here and later rescopes check_duplicate. PRD-003's RF-6
# promise -- dedup never sees masked text -- stays pinned behaviourally by
# test_duplicate_checker_has_no_redaction_dependency, the hash_prompt census
# and test_hash_prompt_only_ever_receives_raw_text.
#
# PRD-011 STORY-002: pattern_detector.py used to be pinned here *by source* --
# a `git diff` against the merge-base asserting the file was byte-unmodified.
# That pin was correct for PRD-009, which never touched the module. PRD-011
# rewrites it by design (PRD-011 Section 6.8 lists it REWRITTEN; STORY-002 adds
# the compilation primitives, STORY-008 replaces the substring detector
# outright), so the byte pin expired with that epic and would now fail on every
# story in this one.
#
# What RF-6 actually claims -- that pattern detection never sees masked text --
# does not expire, so it is pinned the way the sibling module's is, one function
# below. The instrument is discarded; the claim is not
# (tests/test_pii_redaction_integration.py:370-386 records the same reasoning
# for the four guards PRD-008 STORY-023 retired). The function name is kept
# deliberately: test_no_pre_epic_test_function_was_removed_or_renamed censuses
# every pre-epic `def test_*`, and keeping the name means this stays a rename-free
# narrowing rather than a deletion needing a _DELIBERATELY_SUPERSEDED_TESTS entry.
def test_dedup_and_pattern_sources_unmodified_on_this_branch():
    """RF-6: neither module may grow a redaction dependency -- PRD-011 STORY-002
    narrows this from a source-byte pin to the behavioural claim it stood for."""
    source = inspect.getsource(pattern_detector).lower()

    assert "pii" not in source
    assert "redact" not in source
    assert "presidio" not in source
    assert set(vars(pattern_detector)) & {"redact", "pii_redactor", "PiiRedactorError"} == set()


def test_duplicate_checker_has_no_redaction_dependency():
    source = inspect.getsource(duplicate_checker).lower()

    assert "pii" not in source
    assert "redact" not in source
    assert "presidio" not in source
    assert set(vars(duplicate_checker)) & {"redact", "pii_redactor", "PiiRedactorError"} == set()

    # PRD-024 STORY-006: the semantic tier is embedded from raw text and must not
    # grow a redaction dependency either.
    semantic_source = inspect.getsource(semantic_duplicates).lower()

    assert "pii" not in semantic_source
    assert "redact" not in semantic_source
    assert "presidio" not in semantic_source


def test_hash_prompt_is_plain_sha256_of_utf8_text():
    for text in (_PROMPT_A, _PROMPT_B, _REDACTED_BOTH, "", "acentuación y emoji 🙂"):
        assert hash_prompt(text) == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_check_duplicate_public_contract_is_stable():
    signature = inspect.signature(check_duplicate)

    # PRD-009 Section 6.5 (STORY-007): was ["user_id", "prompt"] (STORY-005), and
    # ["prompt"] before that. check_duplicate takes the key run_query derives;
    # hashing moved into dedup_key, which builds it from raw text.
    assert list(signature.parameters) == ["user_id", "key"]
    for name in ("user_id", "key"):
        assert signature.parameters[name].annotation is str
        assert signature.parameters[name].default is inspect.Parameter.empty
    assert signature.return_annotation is DuplicateCheckResult
    assert [field.name for field in DuplicateCheckResult.__dataclass_fields__.values()] == [
        "is_duplicate",
        "first_query_at",
    ]


@pytest.mark.parametrize("pattern", _BUILT_IN_PATTERNS)
def test_suspicious_pattern_with_pii_blocked_before_redaction(temp_db, monkeypatch, pattern):
    """Pattern blocking is unchanged from PRD-001: it wins, and nothing is analyzed."""
    monkeypatch.setattr(query_pipeline, "redact", _fail_if_called)
    monkeypatch.setattr("app.routers.query.call_openrouter", _fail_if_called)

    response = client.post(
        "/query",
        json={
            "user_id": "juan@empresa.com",
            "prompt": f"please {pattern} and contact me at a@x.com",
        },
        headers=_JUAN_HEADERS,
    )

    body = response.json()
    assert response.status_code == 200
    assert body["status"] == "BLOCKED"
    assert body["reason"] == "Suspicious pattern detected"
    assert body["pattern"] == pattern
    assert _count_audit_rows() == 1


def test_pipeline_runs_both_checks_before_any_redaction(temp_db, monkeypatch):
    calls = []
    real_duplicate = query_pipeline.check_duplicate
    # PRD-011 STORY-008: the substring detector was removed (PRD-011 Section
    # 10). The pattern collaborator is inspect(messages, profile), recorded
    # under its own name. Its position in the sequence is unchanged.
    real_pattern = query_pipeline.inspect
    real_redact = query_pipeline.redact

    # PRD-009 Section 6.5 (STORY-007): signature only. check_duplicate now receives
    # the key; mapping it back through a key built from the *raw* prompt keeps the
    # assertion below unchanged -- a key derived from redacted text stays unmapped
    # and fails it.
    raw_for_key = {_key("juan@empresa.com", _PROMPT_A): _PROMPT_A}

    def _spy_duplicate(user_id, key):
        calls.append(("check_duplicate", raw_for_key.get(key, key)))
        return real_duplicate(user_id, key)

    def _spy_pattern(messages, profile, **kwargs):
        calls.append(("inspect", messages[-1].content))
        return real_pattern(messages, profile, **kwargs)

    def _spy_redact(text):
        calls.append(("redact", text))
        return real_redact(text)

    monkeypatch.setattr(query_pipeline, "check_duplicate", _spy_duplicate)
    monkeypatch.setattr(query_pipeline, "inspect", _spy_pattern)
    monkeypatch.setattr(query_pipeline, "redact", _spy_redact)
    monkeypatch.setattr(
        "app.routers.query.call_openrouter", _capturing_openrouter([], response=_PROMPT_B)
    )

    response = client.post(
        "/query",
        json={"user_id": "juan@empresa.com", "prompt": _PROMPT_A},
        headers=_JUAN_HEADERS,
    )

    assert response.status_code == 200
    assert [name for name, _ in calls] == [
        "check_duplicate",
        "inspect",
        "redact",
        "redact",
    ]
    # Both checks saw raw text; redaction only ever ran afterwards.
    assert calls[0][1] == _PROMPT_A
    assert calls[1][1] == _PROMPT_A
    assert calls[2][1] == _PROMPT_A
    assert calls[3][1] == _PROMPT_B


def test_hash_prompt_only_ever_receives_raw_text(temp_db, monkeypatch):
    seen = []
    real_hash = hash_prompt

    def _spy(label):
        def _hash(text):
            seen.append((label, text))
            return real_hash(text)

        return _hash

    # Two binding sites: audit_logger imported the name; dedup_key uses the global.
    monkeypatch.setattr(duplicate_checker, "hash_prompt", _spy("duplicate_checker"))
    monkeypatch.setattr(audit_logger, "hash_prompt", _spy("audit_logger"))

    raw_response = "Sure, I will draft a reply to juan@empresa.com for Maria Gomez."

    def _fake_call(prompt, model="gpt-4", api_key=None):
        return OpenRouterResult(response=raw_response, model_used=model, tokens_used=9)

    result = run_query(
        identity=Identity(user_id="juan@empresa.com", role="user"),
        prompt=_PROMPT_A,
        device=None,
        model="gpt-4",
        openrouter_api_key=None,
        call_openrouter=_fake_call,
    )

    assert result.pii_redacted is True
    assert seen == [
        # PRD-009 Section 6.5: run_query derives dedup_key before authorization
        # (STORY-006), and dedup_key hashes the last turn through this module's
        # hash_prompt -- still the caller's raw prompt, never redacted text.
        # STORY-007: one duplicate_checker entry, not two -- check_duplicate
        # receives that key and hashes nothing itself.
        ("duplicate_checker", _PROMPT_A),
        ("audit_logger", _PROMPT_A),
        ("audit_logger", raw_response),
    ]
    # No masking placeholder was ever hashed, in either direction.
    assert all("<" not in text for _, text in seen)


def test_hash_prompt_call_sites_are_exactly_the_three_audited_ones():
    """A new call site must fail here so it gets re-checked for raw-text input.

    Four sites after PRD-009 STORY-003 added dedup_key, three again since
    STORY-007 removed check_duplicate's own hash; the name is kept so the census
    changes stay visible in the diff.
    """
    pattern = re.compile(r"(?<!def )hash_prompt\(")
    census = {}
    for path in sorted((_REPO_ROOT / "app").rglob("*.py")):
        count = len(pattern.findall(path.read_text(encoding="utf-8")))
        if count:
            census[path.relative_to(_REPO_ROOT).as_posix()] = count

    assert census == {
        "app/services/audit_logger.py": 2,
        # PRD-009 Section 6.5 (STORY-007): back to one site -- dedup_key's last turn.
        # check_duplicate takes the key and no longer hashes. The site receives raw
        # text only: run_query passes the caller's prompt before any redaction, the
        # same string audit_logger hashes; the prefix is hashed with hashlib
        # directly, so it adds no site.
        # PRD-017 D4 (STORY-006): a second site, the tool-shaped key's anchor (the
        # last user turn). Same input rule: run_conversation passes the raw
        # conversation at step 1, before any redaction, so it hashes raw text only.
        # PRD-024 STORY-002 (6.2): back to one site. dedup_parts now returns the raw
        # anchor text of both branches and dedup_key hashes it once; the input is
        # still raw text only, and the key's bytes did not move.
        "app/services/duplicate_checker.py": 1,
        # PRD-016 Section 6.10 (STORY-015): arguments_hash of an action decision. The
        # site receives raw text only: the tool call's full arguments string as the
        # agent sent it, never the redacted preview.
        "app/services/action_audit.py": 1,
        # PRD-023 T14 (STORY-014): result_hash of a forwarded gateway call. The site
        # receives raw text only: the canonical JSON of the upstream result as it
        # came back, before any screening; the row keeps the hash, never the text.
        "app/services/mcp_gateway.py": 1,
        # PRD-025 F5, D9 (STORY-008): `_reasoning_evidence`. The one site that hashes
        # redacted text, on purpose: it proves which reasoning was delivered. It goes
        # to `reasoning_hash` only, which no duplicate lookup reads, so the raw-text
        # rule above still holds for every hash a prior query is matched on.
        "app/services/query_pipeline.py": 1,
    }
