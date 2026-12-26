import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app import __version__
from app.config import settings
from app.db import database, journal_drainer
from app.db.database import init_db
from app.routers import admin as admin_router
from app.routers import mcp as mcp_router
from app.routers import query as query_router
from app.routers import v1 as v1_router
from app.services import action_config, authz, mcp_config, pattern_config, pii_policy, pii_redactor, pipeline_executor, provider_registry
from app.services.upstream import chain_config


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    pii_redactor.load()
    authz.load()
    pattern_config.load()
    pii_policy.load()
    action_config.load()
    # PRD-023 STORY-007: after action_config and authz, which it cross-validates against.
    mcp_config.load()
    provider_registry.load()
    # PRD-022 STORY-009: after the registry, whose catalogue the chains resolve against.
    chain_config.load()
    # PRD-024 F2, D10: a missing or corrupt model stops the boot like a malformed config
    # file. Off imports nothing: the embedder (and onnxruntime) are never loaded. Before
    # the bootstrap guard and the journal, so a refused boot leaks neither.
    if settings.DUPLICATE_SEMANTIC_MODE != "off":
        from app.services import embedder

        embedder.warm_up(settings.DUPLICATE_SEMANTIC_MODEL_DIR)
    authz.check_bootstrap()
    # PRD-018 D11/D17: the journal opens only after init_db() succeeded and every
    # fail-fast check passed, so a refused startup leaks no journal or thread.
    journal_drainer.start(
        settings.AUDIT_BUFFER_DIR, settings.AUDIT_BUFFER_MAX_BYTES, settings.PIPELINE_MAX_WORKERS
    )
    yield
    # The executor first (it waits for in-flight calls, which may still journal
    # their rows), then the journal.
    pipeline_executor.shutdown()
    journal_drainer.stop()


app = FastAPI(title="Harness IA", version=__version__, lifespan=lifespan)

app.include_router(query_router.router)
app.include_router(admin_router.router)

# PRD-015 Section 9.3: off means the routes are not mounted and /v1/* is 404.
# Read once, at import, like every other route decision here. Off also leaves
# out the /v1-scoped error handlers, so the app is exactly as before PRD-015.
if settings.V1_ENABLED:
    app.include_router(v1_router.router)
    v1_router.install_error_handlers(app)

# PRD-023 F1, D20: off means /mcp is not mounted and is 404, with nothing under
# /.well-known either. Read once, at import, like every other route decision.
if settings.MCP_ENABLED:
    app.include_router(mcp_router.router)


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.get("/ready")
def ready() -> JSONResponse:
    # PRD-019 F1/F2: the load balancer's gate. The drain file is read per call
    # (D4), first, so a drained instance answers without touching the breaker or
    # the database. check_ready() never moves PRD-018's breaker (D5); /health stays
    # the liveness probe and ignores the drain flag (D3). No endpoint or error text
    # in any body (Section 10).
    headers = {"Cache-Control": "no-store"}
    if os.path.exists(settings.DRAIN_FILE):
        return JSONResponse(
            status_code=503, content={"status": "not_ready", "reason": "draining"}, headers=headers
        )
    check = database.check_ready()
    if check.reason is None:
        return JSONResponse(
            status_code=200, content={"status": "ready", "breaker": "closed"}, headers=headers
        )
    content = {"status": "not_ready", "reason": check.reason}
    if check.reason == "breaker_open":
        content["breaker"] = check.breaker
        headers["Retry-After"] = str(check.retry_after_seconds)
    return JSONResponse(status_code=503, content=content, headers=headers)
