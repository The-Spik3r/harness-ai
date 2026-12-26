"""The application version, the OpenAPI document and the changelog agree."""

import re
from pathlib import Path

from app import __version__
from app.main import app

CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"


def test_version_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", __version__)


def test_openapi_reports_the_version():
    assert app.version == __version__


def test_changelog_top_entry_is_the_version():
    match = re.search(r"^## \[(\d+\.\d+\.\d+)\]", CHANGELOG.read_text(encoding="utf-8"), re.M)
    assert match and match.group(1) == __version__
