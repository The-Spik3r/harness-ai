"""PRD-025 STORY-012 (F8, 9.1, OD6): the stream state on GET /audit.

The four row fields, the `?stream_state=` filter and the `stream_owner` key,
which only a caller with `audit:read:all` receives.
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.db.database import insert_user
from app.db.models import User
from app.main import app
from app.services.audit_logger import log_query
from app.services.identity import hash_token

client = TestClient(app)

_ADMIN = {"Authorization": f"Bearer {settings.ADMIN_TOKEN}"}
_ANA = {"Authorization": "Bearer ana-token"}
_FIELDS = ("stream_state", "released_at", "reasoning_hash", "reasoning_chars")
_RELEASED = "2026-07-01T10:00:00Z"
_REASONING_HASH = "a" * 64


def _seed(user_id: str, prompt: str, stream_state=None, **extra) -> int:
    return log_query(
        user_id=user_id,
        prompt=prompt,
        streamed_realtime=stream_state is not None,
        reasoning_shown=False,
        stream_state=stream_state,
        released_at=_RELEASED if stream_state is not None else None,
        success=stream_state in (None, "closed"),
        **extra,
    ).audit_id


def _seed_states(user_id: str = "ana") -> dict:
    """One row per state plus a NULL row, keyed by state."""
    return {
        state: _seed(user_id, f"{user_id} {state}", state, request_id=f"req-{state}")
        for state in ("open", "closed", "incomplete", None)
    }


def _add_ana() -> None:
    insert_user(User(user_id="ana", role="user", token_hash=hash_token("ana-token")))


def test_entries_carry_the_four_stream_fields_and_null_without_them(temp_db):
    stated = _seed(
        "u", "stated", "closed",
        reasoning_hash=_REASONING_HASH, reasoning_chars=42,
    )
    plain = _seed("u", "plain")

    body = client.get("/audit", headers=_ADMIN).json()

    by_id = {q["audit_id"]: q for q in body["queries"]}
    assert tuple(by_id[stated][f] for f in _FIELDS) == (
        "closed", _RELEASED, _REASONING_HASH, 42,
    )
    for field in _FIELDS:
        assert field in by_id[plain] and by_id[plain][field] is None, field


@pytest.mark.parametrize("state", ["open", "closed", "incomplete"])
def test_stream_state_filter_is_exact_and_total_agrees(temp_db, state):
    ids = _seed_states()

    body = client.get(f"/audit?stream_state={state}", headers=_ADMIN).json()

    assert [q["audit_id"] for q in body["queries"]] == [ids[state]]
    assert body["total"] == 1
    assert client.get("/audit", headers=_ADMIN).json()["total"] == 4

    both = client.get(
        f"/audit?stream_state={state}&request_id=req-{state}", headers=_ADMIN
    ).json()
    other = client.get(
        f"/audit?stream_state={state}&request_id=req-None", headers=_ADMIN
    ).json()
    assert both == body
    assert other == {"total": 0, "queries": []}


def test_stream_state_filter_stays_inside_the_own_scope(temp_db):
    _add_ana()
    _seed("bob", "bob open", "open")
    _seed("ana", "ana closed", "closed")

    body = client.get("/audit?stream_state=open", headers=_ANA)

    assert body.status_code == 200
    assert body.json() == {"total": 0, "queries": []}


@pytest.mark.parametrize("value", ["", "OPEN", "done"])
def test_any_other_stream_state_is_422(temp_db, value):
    response = client.get("/audit", headers=_ADMIN, params={"stream_state": value})

    assert response.status_code == 422


def test_stream_owner_present_with_read_all_and_absent_with_read_own(temp_db):
    _add_ana()
    owned = _seed("ana", "owned", "open", stream_owner="host:1:abc")
    unowned = _seed("ana", "unowned")

    as_admin = client.get("/audit", headers=_ADMIN).json()["queries"]
    as_ana = client.get("/audit", headers=_ANA).json()["queries"]

    assert {q["audit_id"]: q["stream_owner"] for q in as_admin} == {
        owned: "host:1:abc",
        unowned: None,
    }
    assert sorted(q["audit_id"] for q in as_ana) == sorted([owned, unowned])
    for entry in as_ana:
        assert "stream_owner" not in entry
        # Only that key: the rest of the entry is what read:all receives.
        assert set(entry) == set(as_admin[0]) - {"stream_owner"}


def test_openapi_states_stream_owner_is_read_all_only():
    schema = app.openapi()["components"]["schemas"]["AuditQueryEntry"]

    assert "audit:read:all" in schema["properties"]["stream_owner"]["description"]
    assert "stream_owner" not in schema.get("required", [])
    # The wrap serializer must not erase the schema.
    for field in (*_FIELDS, "audit_id", "prompt_hash"):
        assert field in schema["properties"], field
