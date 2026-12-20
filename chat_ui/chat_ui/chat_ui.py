import sys
from contextlib import asynccontextmanager
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import reflex as rx

from app.config import settings
from app.db import journal_drainer
from app.db.database import init_db
from app.main import app as fastapi_app
from app.services import (
    action_config,
    authz,
    mcp_config,
    pattern_config,
    pii_policy,
    pii_redactor,
    pipeline_executor,
    provider_registry,
)
from app.services.upstream import chain_config

from chat_ui import theme
from chat_ui.components.actions import actions
from chat_ui.components.admin_shell import (
    ROUTE_ACTIONS,
    ROUTE_PROVIDERS,
    ROUTE_REGISTER,
    ROUTE_SKILLS,
    ROUTE_STORAGE,
    ROUTE_SUMMARY,
    ROUTE_USAGE,
    VIEW_ACTIONS,
    VIEW_PROVIDERS,
    VIEW_REGISTER,
    VIEW_SKILLS,
    VIEW_STORAGE,
    VIEW_SUMMARY,
    VIEW_USAGE,
    admin_page,
)
from chat_ui.components.providers import providers
from chat_ui.components.register import register
from chat_ui.components.skills import skills
from chat_ui.components.reports import reports_detail_page, reports_feed_page
from chat_ui.components.shell import header, login_gate, shell_body
from chat_ui.components.storage import storage
from chat_ui.components.summary import summary
from chat_ui.components.usage import usage
from chat_ui import reports_copy
from chat_ui.reports_state import ROUTE_REPORTS, ReportsState
from chat_ui.state import ChatState

# Reflex's api_transformer mounts fastapi_app as a Starlette sub-app under a
# new outer Starlette app whose own lifespan runs instead of fastapi_app's —
# app.main's `lifespan` (and its init_db() call) never fires when mounted this
# way, so we call it eagerly here. CREATE TABLE IF NOT EXISTS makes this safe
# to call on every reload.
init_db()

# PRD-024 F2, D10: same bypass as above (app.main's lifespan never runs here), so the
# model check runs at import, like an unreachable database does: a missing or corrupt
# model stops the process. Off imports nothing.
if settings.DUPLICATE_SEMANTIC_MODE != "off":
    from app.services import embedder

    embedder.warm_up(settings.DUPLICATE_SEMANTIC_MODEL_DIR)


def index() -> rx.Component:
    """The chat surface: masthead, then the rail beside the transcript, then the
    composer — or the session gate, for a visitor who has not signed in.

    **The `rx.cond` on `user_id` is the gate and does not move.** The rail lives
    inside the authenticated arm only, so an unauthenticated visitor renders
    exactly what they rendered before this story: no rail, and no session read.

    The row itself is `shell_body()` (STORY-019), which owns the rail's column,
    the transcript's, and the collapse between them. What used to be this
    function's `rx.cond(has_messages, message_list(), empty_state())` — and its
    `chat_input()` — moved inside `transcript_column()` unchanged: the composer
    types into the transcript, so it belongs to the transcript's column, and
    that is a layout decision rather than a page one. `transcript_column()`
    records what was measured on screen before it moved.

    `rx.el.style(theme.GLOBAL_CSS)` stays here and is emitted once. A second
    copy on the page is the mistake `components/session_rail.py` and PRD-006's
    admin components both record; `shell.py` deliberately adds no CSS at all.
    """
    return rx.fragment(
        rx.el.style(theme.GLOBAL_CSS),
        rx.cond(
            ChatState.user_id != "",
            rx.vstack(
                header(),
                shell_body(),
                height="100vh",
                width="100%",
                spacing="0",
                background_color=theme.PAPER,
            ),
            login_gate(),
        ),
    )


# The console's views. `admin_page()` (STORY-009) supplies the frame around
# each: the token gate, or the masthead over `content`. The register fills that
# `content` slot with the audit table; the summary fills it with the tally sheet
# (STORY-015); since PRD-013 STORY-016 the usage view fills it with today's
# usage table. Those are what the view switch in the masthead moves between.
#
# Neither function re-emits `rx.el.style(theme.GLOBAL_CSS)` the way `index()`
# does: `admin_page()` already carries it, and a second copy on the page is what
# its docstring tells these functions not to add.
def admin_register_page() -> rx.Component:
    return admin_page(register(), VIEW_REGISTER)


def admin_summary_page() -> rx.Component:
    return admin_page(summary(), VIEW_SUMMARY)


# PRD-013 STORY-016: the third view, today's usage against each budget.
def admin_usage_page() -> rx.Component:
    return admin_page(usage(), VIEW_USAGE)


# PRD-016 STORY-019: the fourth view, what the action policy decided.
def admin_actions_page() -> rx.Component:
    return admin_page(actions(), VIEW_ACTIONS)


# PRD-018 STORY-012: the fifth view, the storage breaker, the journal and the counters.
def admin_storage_page() -> rx.Component:
    return admin_page(storage(), VIEW_STORAGE)


# PRD-022 STORY-016: the sixth view, the provider breakers and fallback counters.
def admin_providers_page() -> rx.Component:
    return admin_page(providers(), VIEW_PROVIDERS)


# PRD-023 STORY-018: the seventh view, the configured skills. Registered below
# only with MCP_ENABLED.
def admin_skills_page() -> rx.Component:
    return admin_page(skills(), VIEW_SKILLS)


# Radix resolves its own colour tokens from the theme's appearance, and this
# line used to read `appearance="light"`. The reason it did is worth keeping,
# because it is the same reason it now reads "inherit": on a machine set to dark
# mode, every Radix control (both inputs, the model selector) painted dark-mode
# gray-12 — near white — on top of a light design, leaving typed text invisible.
# The fault was never that Radix followed the OS; it was that the design had one
# palette and Radix had two, so *any* disagreement produced that result.
#
# The dark-ground work gives the design its second palette, so the disagreement
# is gone and
# the pin is what would reintroduce it — inverted. Pinned to "light", a reader on
# the dark ground would get light-mode Radix controls on a slate page: the same
# invisible-text failure, from the same mismatch, in the other direction.
#
# "inherit" ties Radix's appearance to the colour mode that `theme.GLOBAL_CSS`'s
# `html.dark` block is already keyed to, so the Radix controls and the design's
# own tokens resolve from one source and cannot disagree again.
app = rx.App(
    api_transformer=fastapi_app,
    stylesheets=[theme.FONTS_HREF],
    style={"background_color": theme.PAPER, "font_family": theme.FONT_BODY},
    theme=rx.theme(
        appearance="inherit",
        has_background=False,
        accent_color="gray",
        gray_color="slate",
        radius="small",
        scaling="100%",
    ),
)
app.add_page(index)

# The console, registered as Reflex pages and nothing else — no route reaches the
# FastAPI app, so `POST /query`, `GET /audit`, `GET /stats` and `GET /health` keep
# their exact contracts and `tests/test_route_reservations.py` holds unmodified.
#
# One level down from `/audit` and `/stats`, which are taken three times over: by
# `app/routers/admin.py`, by that reserved-route test, and by the Caddyfile's
# `@backend_routes` matcher. `/admin/*` is deliberately absent from that matcher
# and falls through to the static `file_server` like every other Reflex page, so
# no Caddyfile change is needed (PRD-006 Section 6, routing constraint).
#
# The routes themselves are imported from `admin_shell`, never retyped: the same
# constants drive the masthead's view switch, so a moved page cannot leave
# the switch pointing at a path nothing is registered at.
#
# `context={"sitemap": None}` opts each page out of `SitemapPlugin` (rxconfig.py),
# which would otherwise write every admin route into the `public/sitemap.xml`
# that Caddy serves publicly. The gate is what protects the data; not advertising
# the console's paths is the posture PRD-006 Section 9 asks for on top of it.
app.add_page(
    admin_register_page,
    route=ROUTE_REGISTER,
    context={"sitemap": None},
)
app.add_page(
    admin_summary_page,
    route=ROUTE_SUMMARY,
    context={"sitemap": None},
)
app.add_page(
    admin_usage_page,
    route=ROUTE_USAGE,
    context={"sitemap": None},
)
app.add_page(
    admin_actions_page,
    route=ROUTE_ACTIONS,
    context={"sitemap": None},
)
# PRD-018 STORY-012: a Reflex page like the others, so it falls through the
# Caddyfile's static matcher (`GET /storage/status` is the backend route).
app.add_page(
    admin_storage_page,
    route=ROUTE_STORAGE,
    context={"sitemap": None},
)
# PRD-022 STORY-016: a Reflex page like the others, so it falls through the
# Caddyfile's static matcher (`GET /providers/status` is the backend route).
app.add_page(
    admin_providers_page,
    route=ROUTE_PROVIDERS,
    context={"sitemap": None},
)
# PRD-023 STORY-018 (D20): with MCP off the page does not exist and the console
# has the six views it had. Pages register at import, so this reads the setting
# once, like the gateway's own mount.
if settings.MCP_ENABLED:
    app.add_page(
        admin_skills_page,
        route=ROUTE_SKILLS,
        context={"sitemap": None},
    )
# /admin is a landing route, not a third view: it renders the same shell (so an
# unauthenticated visitor gets the gate rather than a blank frame while the
# redirect is in flight) and redirects to the register on load. replace=True keeps
# it out of history, so Back does not bounce straight into the redirect again.
# Reflex has no route alias, and registering the register at two paths would leave
# the masthead's aria-current right on one path and quietly wrong on the other.
app.add_page(
    admin_register_page,
    route="/admin",
    on_load=rx.redirect(ROUTE_REGISTER, replace=True),
    context={"sitemap": None},
)

# The Reports section: public and read-only, so no gate and no token. Like the
# console it is Reflex pages only -- nothing is added to the FastAPI app, and
# `/reports*` is absent from the Caddyfile's @backend_routes matcher, so it falls
# through to the static file server with every other page. The feed is one page
# at two routes (the whole feed and one PRD's); `?status=` and `?q=` are query
# parameters on either, not routes of their own.
app.add_page(
    reports_feed_page,
    route=ROUTE_REPORTS,
    title=reports_copy.PAGE_TITLE,
    on_load=ReportsState.load_feed,
)
app.add_page(
    reports_feed_page,
    route=f"{ROUTE_REPORTS}/[prd_id]",
    title=reports_copy.PAGE_TITLE,
    on_load=ReportsState.load_feed,
)
app.add_page(
    reports_detail_page,
    route=f"{ROUTE_REPORTS}/[prd_id]/[story_id]",
    title=reports_copy.PAGE_TITLE,
    on_load=ReportsState.load_detail,
)

# Same api_transformer lifespan bypass as init_db() above: app.main's lifespan —
# and so STORY-002's pii_redactor.load() — never fires under Reflex. Registered as
# a lifespan task (not called at import) so `reflex export --frontend-only` in the
# Dockerfile's builder stage still never touches the spaCy model. load() is
# zero-arg, sync and PII_REDACTION_ENABLED-aware, so Reflex runs it as-is.
app.register_lifespan_task(pii_redactor.load)
# Same bypass, same reason (STORY-007): without this, the chat UI would
# enforce the built-in role matrix while the API enforces RBAC_ROLES_FILE's
# override -- two different permission matrices for the same deployment.
app.register_lifespan_task(authz.load)
# Same bypass (PRD-011 STORY-007): without this the chat UI would inspect
# prompts with the built-in pattern policy while the API enforces
# PATTERNS_FILE -- and a malformed file would stop uvicorn but not the
# deployment that actually serves traffic. Kept beside authz.load: both are
# pure configuration loads, and the next one (PRD-015) belongs here too.
app.register_lifespan_task(pattern_config.load)
# Same bypass (PRD-012 STORY-007): without this the chat UI would resolve PII
# policy from import-time settings and never log a pattern profile's fallback
# to `chat`. After pattern_config.load because it reads the loaded pattern
# profiles; Reflex runs tasks in registration order.
app.register_lifespan_task(pii_policy.load)
# Same bypass (PRD-016 STORY-006): without this the chat UI would hold the
# built-in action policy while the API holds ACTION_POLICY_FILE's -- and a
# broken file would stop uvicorn but not the deployment serving traffic.
# After authz.load (PRD-016 Section 6.11); placed after pii_policy.load so
# pattern_config and pii_policy keep their adjacency to authz.load.
app.register_lifespan_task(action_config.load)
# Same bypass (PRD-023 STORY-007): without this the chat UI process would hold
# no MCP config while the API holds MCP_CONFIG_FILE's, and a broken file would
# stop uvicorn but not the deployment serving traffic. After action_config.load
# because it cross-validates against the loaded action policy; Reflex runs
# tasks in registration order.
app.register_lifespan_task(mcp_config.load)
# Same bypass (PRD-020 STORY-003): without this the chat UI would serve the
# legacy registry while the API serves PROVIDERS_FILE's, and a broken file
# would stop uvicorn but not the deployment serving traffic. After
# action_config.load because the key_env warning reads the loaded action
# policy's secrets.env globs; Reflex runs tasks in registration order.
app.register_lifespan_task(provider_registry.load)
# Same bypass (PRD-022 STORY-009): without this the chat UI would serve single-candidate
# chains while the API serves PROVIDER_CHAINS_FILE's, and a broken file would stop uvicorn
# but not the deployment serving traffic. After provider_registry.load because chains
# resolve against its catalogue; Reflex runs tasks in registration order.
app.register_lifespan_task(chain_config.load)
# Same bypass again (STORY-016): app.main's fail-fast bootstrap guard would
# otherwise never run for this ingress, so RBAC_ENABLED=true with zero
# seeded users would boot the chat UI straight into a silent 401 wall
# instead of refusing to start.
app.register_lifespan_task(authz.check_bootstrap)


# Same bypass again (PRD-018 STORY-009): app.main's lifespan opens the audit
# journal and starts the drainer, and this ingress never runs it. init_db()
# already ran at import (D17), so storage is up before this task. Registered
# BEFORE _pipeline_executor_lifespan on purpose: Reflex's AsyncExitStack tears
# tasks down in reverse order, so the executor (which waits for in-flight
# calls that may still journal) shuts down first and the journal closes second.
# journal_drainer is reference counted, so a mounted app.main lifespan that
# also ran would share this journal instead of raising.
@asynccontextmanager
async def _audit_journal_lifespan():
    journal_drainer.start(
        settings.AUDIT_BUFFER_DIR, settings.AUDIT_BUFFER_MAX_BYTES, settings.PIPELINE_MAX_WORKERS
    )
    yield
    journal_drainer.stop()


app.register_lifespan_task(_audit_journal_lifespan)

# Same bypass again (STORY-006): app.main's lifespan shuts the pipeline
# executor down on exit, and this ingress never runs app.main's lifespan. A
# bare generator function is rejected by register_lifespan_task
# (InvalidLifespanTaskTypeError); wrapped in @asynccontextmanager it is
# entered once at Reflex startup and its teardown runs at Reflex shutdown --
# the same "yield, then clean up" shape app/main.py's own lifespan uses.
@asynccontextmanager
async def _pipeline_executor_lifespan():
    yield
    pipeline_executor.shutdown()


app.register_lifespan_task(_pipeline_executor_lifespan)
