"""PRD-025 STORY-010: discovery rows for `tools/list` and `prompts/get` (Section 6.8, D11).

A successful listing or prompt read with `MCP_AUDIT_DISCOVERY` on commits one
`mcp_discovery` row before the reply leaves, and refuses the request when it
cannot. The app is the MCP router alone over the STORY-009 stub server.
"""

import asyncio
import hashlib
import logging
import os
import threading

os.environ.setdefault("OPENROUTER_API_KEY", "test-key")
os.environ.setdefault("ADMIN_TOKEN", "test-token")

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import settings
from app.db import audit_journal, database
from app.db.errors import StorageError
from app.db.models import McpDiscoveryRow
from app.routers import mcp as mcp_router
from app.services import authz, mcp_config, mcp_gateway, mcp_upstream
from app.services.identity import Identity
from app.services.mcp_config import McpAuth, McpConfig, McpServer, Skill
from app.services.mcp_upstream import UpstreamTool
from tests.db_catalog import indexes, table_info, table_names
from tests.db_faults import CONNECTION_LOST, Fault

_COLUMNS = [
    "id", "timestamp", "user_id", "role", "method", "skills", "servers", "tool_count",
    "withheld_count", "catalogue_digest", "prompt_name", "mcp_config_digest", "write_id",
]
_SECRET_INSTRUCTIONS = "SENTINEL-instructions"
_SECRET_DESCRIPTION = "SENTINEL-skill-description"
_SECRET_ARGUMENT = "SENTINEL-argument"
_SKILLS = (
    Skill(
        "open-pull-request", "1.0.0", _SECRET_DESCRIPTION, _SECRET_INSTRUCTIONS,
        ("stub__query", "stub__push_files", "stub__poisoned", "stub__nope"), (),
    ),
    Skill("audit", "2.0.0", _SECRET_DESCRIPTION, _SECRET_INSTRUCTIONS, ("stub__query",), ()),
    Skill("other", "1.0.0", "d", "i", ("stub__slow",), ()),
)
_DEV = Identity(user_id="u-dev", role="dev")


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, mcp_stub):
    monkeypatch.setattr(settings, "RBAC_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_ALLOWED_ORIGINS", "")
    monkeypatch.setattr(settings, "MCP_AUDIT_DISCOVERY", True)
    monkeypatch.setattr(
        authz, "ROLE_PERMISSIONS",
        {"dev": {"skill:open-pull-request", "skill:audit", "mcp:connect"}},
    )
    server = McpServer("stub", mcp_stub.url, True, McpAuth(type="none"), 30, 1_048_576)
    monkeypatch.setattr(mcp_config, "_config", McpConfig(servers={"stub": server}, skills=_SKILLS))
    monkeypatch.setattr(mcp_upstream, "_state", None)
    mcp_upstream.invalidate_tools_cache()
    mcp_gateway._unlisted_logged.clear()
    monkeypatch.setattr("app.middleware.auth.resolve", {"dev": _DEV}.get)
    yield
    mcp_upstream.invalidate_tools_cache()
    mcp_gateway._unlisted_logged.clear()


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(mcp_router.router)
    with TestClient(app) as test_client:
        try:
            yield test_client
        finally:
            test_client.portal.call(mcp_upstream.aclose_all)


def _post(client, method, params=None, notification=False):
    body = {"jsonrpc": "2.0", "method": method}
    if not notification:
        body["id"] = 1
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers={"Authorization": "Bearer dev"})


def _get_prompt(client):
    return _post(
        client, "prompts/get",
        {"name": "skill-audit", "arguments": {"x": _SECRET_ARGUMENT}},
    )


def _rows():
    with database.get_connection() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM mcp_discovery ORDER BY id")]


def _row(write_id="w1"):
    return McpDiscoveryRow(
        timestamp="2026-12-27T00:00:00Z", user_id="u", role="dev", method="tools/list",
        skills=None, servers=None, tool_count=0, withheld_count=0, catalogue_digest=None,
        prompt_name=None, mcp_config_digest="d", write_id=write_id,
    )


def _schema():
    with database.get_connection() as conn:
        return (
            [r["name"] for r in table_info(conn, "mcp_discovery")],
            {name: (r["unique"], r["columns"]) for name, r in indexes(conn, "mcp_discovery").items()},
        )


# --- AC1: the table ---------------------------------------------------------------


def test_init_db_creates_mcp_discovery_on_new_and_older_database(temp_db):
    expected = {
        "mcp_discovery_pkey": (1, ["id"]),
        "idx_mcp_discovery_write_id": (1, ["write_id"]),
        "idx_mcp_discovery_user_ts": (0, ["user_id", "timestamp"]),
    }
    assert _schema() == (_COLUMNS, expected)

    with database.get_connection() as conn:
        conn.execute("DROP TABLE mcp_discovery")  # a database from before this story
        assert "mcp_discovery" not in table_names(conn)
    database.init_db()
    database.init_db()

    assert _schema() == (_COLUMNS, expected)


def test_insert_needs_a_write_id_and_a_repeat_leaves_one_row(temp_db):
    with pytest.raises(ValueError):
        database.insert_mcp_discovery(_row(write_id=None))
    first = database.insert_mcp_discovery(_row())
    assert database.insert_mcp_discovery(_row()) == first
    assert [r["id"] for r in _rows()] == [first]


def test_a_lost_commit_answer_is_replayed_to_one_row(faulty_db):
    faulty_db.add(Fault(CONNECTION_LOST, op="commit", when="after"))

    returned = database.insert_mcp_discovery(_row())

    assert [r["id"] for r in _rows()] == [returned]


def test_two_threads_with_one_write_id_leave_one_row(temp_db):
    barrier = threading.Barrier(2)
    ids, failures = [], []

    def insert():
        try:
            barrier.wait(10)
            ids.append(database.insert_mcp_discovery(_row()))
        except Exception as exc:  # surfaced by the assertion below
            failures.append(exc)

    threads = [threading.Thread(target=insert) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    assert failures == []
    assert [r["id"] for r in _rows()] == [ids[0]] and ids[0] == ids[1]


# --- AC2: one row, committed first ------------------------------------------------


def test_tools_list_row_is_committed_before_the_reply(temp_db, client, monkeypatch):
    seen = {}
    real_insert, real_result = database.insert_mcp_discovery, mcp_router._rpc_result

    def insert(row):
        try:
            asyncio.get_running_loop()
            seen["on_loop"] = True
        except RuntimeError:
            seen["on_loop"] = False
        return real_insert(row)

    def reply(request_id, result):
        seen["committed_at_reply"] = len(_rows())  # another connection: committed only
        return real_result(request_id, result)

    monkeypatch.setattr(database, "insert_mcp_discovery", insert)
    monkeypatch.setattr(mcp_router, "_rpc_result", reply)

    tools = _post(client, "tools/list").json()["result"]["tools"]

    assert seen == {"on_loop": False, "committed_at_reply": 1}
    (row,) = _rows()
    assert [t["name"] for t in tools] == ["stub__push_files", "stub__query"]
    assert (row["user_id"], row["role"], row["method"]) == ("u-dev", "dev", "tools/list")
    assert (row["skills"], row["servers"]) == ("audit,open-pull-request", "stub")
    assert (row["tool_count"], row["withheld_count"]) == (2, 1)
    assert row["catalogue_digest"] == mcp_gateway.catalogue_digest(
        mcp_gateway.description_hashes(tools)
    )
    assert row["prompt_name"] is None
    assert row["mcp_config_digest"] == mcp_config.mcp_config_digest()
    assert row["timestamp"].endswith("Z") and len(row["write_id"]) == 32


def test_prompts_get_row(temp_db, client):
    assert "result" in _get_prompt(client).json()

    (row,) = _rows()
    assert (row["method"], row["prompt_name"]) == ("prompts/get", "skill-audit")
    assert row["skills"] == "audit,open-pull-request"
    assert [row[k] for k in ("servers", "tool_count", "withheld_count", "catalogue_digest")] == [
        None, None, None, None,
    ]


def test_each_call_is_its_own_row(temp_db, client):
    _post(client, "tools/list")
    _post(client, "tools/list")
    assert len({r["write_id"] for r in _rows()}) == 2


def test_no_text_in_row_or_logs(temp_db, client, caplog, monkeypatch):
    secrets = [_SECRET_INSTRUCTIONS, _SECRET_DESCRIPTION, _SECRET_ARGUMENT]
    tool_text, schema_text = "SENTINEL-tool-description", "SENTINEL-schema-description"

    async def upstream(server_id, user_id):  # the stub's tool descriptions are empty
        schema = {"type": "object", "properties": {"x": {"description": schema_text}}}
        return (UpstreamTool("query", tool_text, schema),)

    monkeypatch.setattr(mcp_upstream, "list_tools", upstream)
    caplog.set_level(logging.DEBUG, logger="app")
    listed = _post(client, "tools/list")
    assert tool_text in listed.text and schema_text in listed.text  # the reply carries them
    _get_prompt(client)

    rows = _rows()
    assert len(rows) == 2
    recorded = str(rows) + caplog.text
    for text in [*secrets, tool_text, schema_text]:
        assert text not in recorded


def test_refused_and_unrecorded_methods_write_nothing(temp_db, client):
    for name in ("skill-nope", "skill-other"):  # unknown, not held
        reply = _post(client, "prompts/get", {"name": name}).json()
        assert reply["error"]["code"] == -32602
    _post(client, "prompts/list")
    _post(client, "initialize", {})
    _post(client, "ping")
    assert _post(client, "tools/list", notification=True).status_code == 202

    assert _rows() == []


# --- AC3: the digest --------------------------------------------------------------


def test_catalogue_digest_ignores_order_and_sees_a_changed_description():
    tools = [{"name": "g__a", "description": "one"}, {"name": "g__b", "description": "two"}]
    digest = mcp_gateway.catalogue_digest(mcp_gateway.description_hashes(tools))

    assert digest == mcp_gateway.catalogue_digest(mcp_gateway.description_hashes(tools[::-1]))
    changed = [tools[0], {"name": "g__b", "description": "two!"}]
    assert digest != mcp_gateway.catalogue_digest(mcp_gateway.description_hashes(changed))
    lines = "\n".join(
        f"{t['name']}=sha256:{hashlib.sha256(t['description'].encode()).hexdigest()}" for t in tools
    )
    assert digest == "sha256:" + hashlib.sha256(lines.encode()).hexdigest()
    assert mcp_gateway.catalogue_digest([]) == "sha256:" + hashlib.sha256(b"").hexdigest()


def test_a_tool_name_cannot_forge_two_tools():
    (first, second) = mcp_gateway.description_hashes(
        [{"name": "g__a", "description": "one"}, {"name": "g__b", "description": "two"}]
    )
    forged = [(f"{first[0]}=sha256:{first[1]}\n{second[0]}", second[1])]

    assert mcp_gateway.catalogue_digest(forged) != mcp_gateway.catalogue_digest([first, second])


# --- AC4: no row, no content ------------------------------------------------------


@pytest.fixture
def journal(tmp_path):
    opened = audit_journal.open_journal(str(tmp_path / "journal"), 1_000_000, 4)
    try:
        yield opened
    finally:
        audit_journal.close_journal()


@pytest.mark.parametrize("fault", ["storage_error", "breaker_open"])
@pytest.mark.parametrize("method", ["tools/list", "prompts/get"])
def test_unwritable_row_refuses_without_content(
    temp_db, client, journal, monkeypatch, caplog, method, fault
):
    if fault == "storage_error":
        def refuse(row):
            raise StorageError("SENTINEL-storage-message")

        monkeypatch.setattr(database, "insert_mcp_discovery", refuse)
    else:
        database._storage_breaker.force_open(60.0)

    response = _post(client, method) if method == "tools/list" else _get_prompt(client)

    assert response.status_code == 200
    assert response.json() == {
        "jsonrpc": "2.0", "id": 1,
        "error": {"code": -32603, "message": mcp_gateway.DISCOVERY_RECORD_FAILED_MESSAGE},
    }
    assert journal.pending() == []
    (warning,) = [r for r in caplog.records if "discovery not recorded" in r.getMessage()]
    assert warning.levelno == logging.WARNING and method in warning.getMessage()
    assert "SENTINEL" not in caplog.text
    database._storage_breaker = database._new_storage_breaker()
    assert _rows() == []


# --- AC5: off ---------------------------------------------------------------------


def test_off_issues_no_statement_and_same_bytes(temp_db, client, monkeypatch):
    def both():
        return [_post(client, "tools/list").content, _get_prompt(client).content]

    on = both()
    assert len(_rows()) == 2
    with database.get_connection() as conn:
        conn.execute("DELETE FROM mcp_discovery")
    monkeypatch.setattr(settings, "MCP_AUDIT_DISCOVERY", False)

    def no_database(*args, **kwargs):
        raise AssertionError("the switch is off: no unit of work")

    with monkeypatch.context() as patched:
        patched.setattr(database, "_unit_of_work", no_database)
        off = both()

    assert off == on
    assert _rows() == []
