"""The pinned PostgreSQL is one image everywhere, and the two compose files agree on it.

The suite, CI and the shipped stacks must run the same server: a test that passes on one
major version proves nothing about another. Static, so it runs under `-m "not db"`.
"""

import re
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[1]
_IMAGE = "postgres:17.11@sha256:ff87138949ad9a46f32ff23bd6852b52ce024a13dffe9b4087be98292cdd3b4f"
_COMPOSE = ("docker-compose.yml", "docker-compose.lb.yml")


def _load(name: str) -> dict:
    return yaml.safe_load((_ROOT / name).read_text(encoding="utf-8"))


def test_compose_and_ci_run_the_pinned_image():
    for name in _COMPOSE:
        assert _load(name)["services"]["postgres"]["image"] == _IMAGE, name
    assert _load(".github/workflows/ci.yml")["jobs"]["test"]["services"]["postgres"]["image"] == _IMAGE


def test_every_recipe_names_the_same_digest():
    """The `docker run` lines people copy: the suite's, the docs' and the scripts'."""
    named = 0
    for path in [
        _ROOT / "README.md",
        *(_ROOT / "docs").glob("*.md"),
        *(_ROOT / "scripts").glob("*.py"),
        _ROOT / "tests" / "conftest.py",
        _ROOT / ".agents" / "scripts" / "wt_up.py",
    ]:
        for digest in re.findall(r"""postgres:17\.11@sha256:["\s]*([0-9a-f]+)""", path.read_text(encoding="utf-8")):
            named += 1
            assert _IMAGE.endswith(digest) and len(digest) == 64, path
    assert named >= 4


def test_both_stacks_ship_the_same_database_service():
    single, balanced = (_load(name)["services"]["postgres"] for name in _COMPOSE)
    assert single == balanced


def test_the_shipped_database_is_private_durable_and_waited_for():
    for name in _COMPOSE:
        compose = _load(name)
        database = compose["services"]["postgres"]
        assert "ports" not in database, "reachable from this project's network only"
        assert database["volumes"] == ["harness-postgres:/var/lib/postgresql/data"]
        assert "harness-postgres" in compose["volumes"]
        # Never a default password: compose refuses to start without one.
        assert any(entry.startswith("POSTGRES_PASSWORD=${POSTGRES_PASSWORD:?") for entry in database["environment"])
        assert "command" not in database, "no durability setting is relaxed"
        for service in compose["services"].values():
            if "env_file" in service:
                assert service["depends_on"] == {"postgres": {"condition": "service_healthy"}}
