"""PRD-025 STORY-011: `GET /audit/discovery` (F8, Sections 6.8 and 10, D11).

Scoped exactly as `GET /audit`; `user_id`, `method` and `since` are ANDed with
the scoping; the reply is `{total, entries}`, newest first, and `total` counts
every matching row. Requesting `temp_db` makes these `db` tests.
"""

import os

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import itertools
from typing import get_args

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.db import database
from app.db.database import insert_mcp_discovery, insert_user
from app.db.models import McpDiscoveryRow, User
from app.main import app
from app.routers import admin
from app.routers import mcp as mcp_router
from app.services import authz, mcp_config, mcp_gateway, mcp_upstream
from app.services.identity import Identity, hash_token
from app.services.mcp_config import McpAuth, McpConfig, McpServer, Skill

client = TestClient(app)

_ADMIN_HEADERS = {"Authorization": f"Bearer {settings.ADMIN_TOKEN}"}

# Section 10's entry, key for key; `write_id` stays off the wire.
_FIELDS = {
    "id",
    "timestamp",
    "user_id",
    "role",
    "method",
    "skills",
    "servers",
    "tool_count",
    "withheld_count",
    "catalogue_digest",
    "prompt_name",
    "mcp_config_digest",
}

_EARLY = "2026-12-01T10:00:00Z"
_LATE = "2026-12-20T10:00:00Z"


def _fail_if_called(*args, **kwargs):
    raise AssertionError("repository function should not have been called")


def _seed(user_id="ana", method="tools/list", timestamp=_LATE, **overrides) -> int:
    fields = dict(
        timestamp=timestamp,
        user_id=user_id,
        role="user",
        method=method,
        skills="audit,open-pull-request",
        servers="stub",
        tool_count=3,
        withheld_count=1,
        catalogue_digest="c" * 64,
        prompt_name=None,
        mcp_config_digest="d" * 64,
        write_id=f"w{next(_write_ids)}",
    )
    fields.update(overrides)
    return insert_mcp_discovery(McpDiscoveryRow(**fields))


_write_ids = itertools.count()


def _user(user_id: str, role: str) -> dict:
    """Insert a user with token `<user_id>-token`; return its auth header."""
    token = f"{user_id}-token"
    insert_user(User(user_id=user_id, role=role, token_hash=hash_token(token)))
    return {"Authorization": f"Bearer {token}"}


def _get(headers=_ADMIN_HEADERS, **params):
    return client.get("/audit/discovery", params=params, headers=headers)


def _body(response) -> dict:
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"total", "entries"}
    return body


def _ids(response) -> list:
    return [e["id"] for e in _body(response)["entries"]]


# --- AC 1: the shape, newest first ---------------------------------------------


@pytest.mark.parametrize("who", ["auditor", "admin-token"])
def test_read_all_sees_every_user_newest_first(temp_db, who):
    ids = [_seed("a", timestamp=_EARLY), _seed("b"), _seed("a", "prompts/get")]
    headers = _ADMIN_HEADERS if who == "admin-token" else _user("reviewer", "auditor")

    body = _body(_get(headers))

    assert body["total"] == 3
    assert [e["id"] for e in body["entries"]] == ids[::-1]
    assert all(set(e) == _FIELDS for e in body["entries"])
    assert body["entries"][-1] == {
        "id": ids[0],
        "timestamp": _EARLY,
        "user_id": "a",
        "role": "user",
        "method": "tools/list",
        "skills": "audit,open-pull-request",
        "servers": "stub",
        "tool_count": 3,
        "withheld_count": 1,
        "catalogue_digest": "c" * 64,
        "prompt_name": None,
        "mcp_config_digest": "d" * 64,
    }


def test_an_empty_table_is_total_zero(temp_db):
    assert _body(_get()) == {"total": 0, "entries": []}


def test_total_counts_all_matches_beyond_limit(temp_db):
    ids = [_seed() for _ in range(101)]

    default = _body(_get())
    two = _body(_get(limit=2))

    assert (default["total"], len(default["entries"])) == (101, 100)
    assert (two["total"], [e["id"] for e in two["entries"]]) == (101, ids[:-3:-1])
    assert len(_body(_get(limit=500))["entries"]) == 101


@pytest.mark.parametrize("limit", [0, 501])
def test_limit_out_of_bounds_is_422(temp_db, limit):
    assert _get(limit=limit).status_code == 422


# --- AC 2: scoping -------------------------------------------------------------


@pytest.mark.parametrize("limit", [None, 1])
@pytest.mark.parametrize("since", [None, "2026-12-10"])
@pytest.mark.parametrize("method", [None, "tools/list", "prompts/get"])
@pytest.mark.parametrize("asked", [None, "ana", "bob"])
def test_read_own_never_sees_another_users_row_or_count(temp_db, asked, method, since, limit):
    seeded = {}
    for user_id in ("ana", "bob"):
        for stored_method in ("tools/list", "prompts/get"):
            for timestamp in (_EARLY, _LATE):
                row_id = _seed(user_id, stored_method, timestamp)
                seeded[row_id] = (user_id, stored_method, timestamp)
    headers = _user("ana", "user")
    params = {
        key: value
        for key, value in dict(user_id=asked, method=method, since=since, limit=limit).items()
        if value is not None
    }

    body = _body(_get(headers, **params))

    expected = sorted(
        (
            row_id
            for row_id, (user_id, stored_method, timestamp) in seeded.items()
            if user_id == "ana"
            and asked in (None, "ana")
            and method in (None, stored_method)
            and (since is None or timestamp >= since)
        ),
        reverse=True,
    )
    assert [e["id"] for e in body["entries"]] == expected[:limit]
    assert body["total"] == len(expected)
    assert all(e["user_id"] == "ana" for e in body["entries"])


@pytest.mark.parametrize("params", [{}, {"user_id": "ana"}, {"since": "yesterday"}])
def test_neither_permission_is_refused_as_get_audit(temp_db, monkeypatch, params):
    monkeypatch.setattr("app.routers.admin.list_mcp_discovery", _fail_if_called)
    headers = _user("outsider", "guest")

    response = _get(headers, **params)

    assert response.status_code == 403
    assert response.json() == {"detail": "Permission denied: audit:read:own"}
    audit = client.get("/audit", headers=headers)
    assert (audit.status_code, audit.json()) == (403, response.json())


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer wrong-token"}])
def test_missing_or_wrong_token_rejected_before_db_access(temp_db, monkeypatch, headers):
    monkeypatch.setattr("app.routers.admin.list_mcp_discovery", _fail_if_called)

    assert _get(headers).status_code in (401, 403)


# --- AC 3: filters -------------------------------------------------------------


def test_filters_are_anded(temp_db):
    _seed("ana", "tools/list", _EARLY)
    wanted = _seed("ana", "tools/list", _LATE)
    _seed("ana", "prompts/get", _LATE)
    _seed("bob", "tools/list", _LATE)

    body = _body(_get(user_id="ana", method="tools/list", since="2026-12-10"))

    assert (body["total"], [e["id"] for e in body["entries"]]) == (1, [wanted])


@pytest.mark.parametrize(
    "since",
    [
        "2026-12-20",
        "2026-12-20T10:00:00Z",  # the boundary second is included
        "2026-12-20T10:00:00",  # naive means UTC
        "2026-12-20T12:00:00+02:00",  # converted to UTC
        "2026-12-20T07:00:00-03:00",
        "2026-12-20T10:00:00.999Z",  # fractions are dropped
        "0001-01-02",
    ],
)
def test_since_forms(temp_db, since):
    before = _seed(timestamp="2026-12-19T23:59:59Z")
    at = _seed(timestamp="2026-12-20T10:00:00Z")

    assert _ids(_get(since=since)) == ([at, before] if since.startswith("0001") else [at])


def test_since_one_second_later_excludes_the_row(temp_db):
    _seed(timestamp="2026-12-20T10:00:00Z")

    assert _body(_get(since="2026-12-20T10:00:01Z")) == {"total": 0, "entries": []}


@pytest.mark.parametrize(
    "since", ["yesterday", "", "2026-13-01", "0001-01-01T00:00:00+01:00"]
)
def test_malformed_since_is_422_naming_it_without_echo(temp_db, monkeypatch, since):
    monkeypatch.setattr("app.routers.admin.list_mcp_discovery", _fail_if_called)

    response = _get(since=since)

    assert response.status_code == 422
    assert response.json() == {"detail": "since must be an ISO-8601 date or timestamp"}


@pytest.mark.parametrize(
    "params", [{"method": "prompts/list"}, {"method": ""}, {"user_id": ""}]
)
def test_unknown_method_or_empty_user_id_is_422(temp_db, params):
    assert _get(**params).status_code == 422


def test_method_filter_pins_the_two_recorded_methods():
    assert get_args(admin.DiscoveryMethodFilter) == ("tools/list", "prompts/get")


def test_unexpected_stored_values_still_list(temp_db):
    with database.get_connection() as conn:
        conn.execute(
            "INSERT INTO mcp_discovery (timestamp, user_id, method, skills, mcp_config_digest) "
            "VALUES (%s, %s, %s, %s, %s)",
            (_LATE, "ana", "resources/list", '{"not": [json', "d"),
        )

    (entry,) = _body(_get())["entries"]

    assert (entry["method"], entry["skills"]) == ("resources/list", '{"not": [json')
    assert [entry[k] for k in ("role", "servers", "tool_count", "catalogue_digest")] == [
        None, None, None, None,
    ]


# --- End to end: a real `tools/list` is listed -----------------------------------


def test_a_tools_list_on_mcp_appears_in_the_discovery_list(temp_db, monkeypatch, mcp_stub):
    identities = {
        "dev": Identity(user_id="u-dev", role="dev"),
        "rev": Identity(user_id="u-rev", role="auditor"),
    }
    monkeypatch.setattr(settings, "RBAC_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_ALLOWED_ORIGINS", "")
    monkeypatch.setattr(settings, "MCP_AUDIT_DISCOVERY", True)
    monkeypatch.setattr(
        authz, "ROLE_PERMISSIONS",
        {"dev": {"skill:audit", "mcp:connect"}, "auditor": {"audit:read:all"}},
    )
    server = McpServer("stub", mcp_stub.url, True, McpAuth(type="none"), 30, 1_048_576)
    skills = (Skill("audit", "1.0.0", "d", "i", ("stub__query",), ()),)
    monkeypatch.setattr(mcp_config, "_config", McpConfig(servers={"stub": server}, skills=skills))
    monkeypatch.setattr(mcp_upstream, "_state", None)
    monkeypatch.setattr("app.middleware.auth.resolve", identities.get)
    mcp_upstream.invalidate_tools_cache()
    mcp_gateway._unlisted_logged.clear()
    # `app.main` mounts /mcp only when MCP_ENABLED was set at import.
    both = FastAPI()
    both.include_router(mcp_router.router)
    both.include_router(admin.router)

    with TestClient(both) as test_client:
        try:
            listed = test_client.post(
                "/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                headers={"Authorization": "Bearer dev"},
            )
            body = _body(
                test_client.get("/audit/discovery", headers={"Authorization": "Bearer rev"})
            )
        finally:
            test_client.portal.call(mcp_upstream.aclose_all)
            mcp_upstream.invalidate_tools_cache()
            mcp_gateway._unlisted_logged.clear()

    assert "result" in listed.json()
    assert body["total"] == 1
    (entry,) = body["entries"]
    assert (entry["user_id"], entry["method"], entry["skills"]) == ("u-dev", "tools/list", "audit")
    assert (entry["tool_count"], entry["mcp_config_digest"]) == (
        len(listed.json()["result"]["tools"]),
        mcp_config.mcp_config_digest(),
    )
