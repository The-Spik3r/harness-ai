"""STORY-015 (PRD-024) -- the semantic duplicate documentation is checked against the code.

The seven settings must be real `Settings` fields, each with an `.env.example`
assignment and exactly one `docs/configuration.md` row whose default is the
field's own. Substance, not sentences: a required substring, never a paragraph
(the rule of `tests/test_mcp_docs.py`).
"""

import re
from pathlib import Path

import pytest

from app.config import Settings

ROOT = Path(__file__).resolve().parent.parent
FEATURES = ROOT / "docs" / "features.md"
ROADMAP = ROOT / "docs" / "roadmap.md"
CONFIGURATION = ROOT / "docs" / "configuration.md"
TESTING = ROOT / "docs" / "testing.md"
README = ROOT / "README.md"
ENV_EXAMPLE = ROOT / ".env.example"

_SEMANTIC_SETTINGS = (
    "DUPLICATE_SEMANTIC_MODE",
    "DUPLICATE_SEMANTIC_PROFILES",
    "DUPLICATE_SEMANTIC_THRESHOLD",
    "DUPLICATE_SEMANTIC_THRESHOLD_CODE",
    "DUPLICATE_SEMANTIC_MAX_CANDIDATES",
    "DUPLICATE_SEMANTIC_MIN_WORDS",
    "DUPLICATE_SEMANTIC_MODEL_DIR",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize("name", _SEMANTIC_SETTINGS)
def test_semantic_setting_is_documented_with_the_code_default(name):
    """A real field, an `.env.example` assignment (THRESHOLD_CODE may be commented, PRD-024 D6) and one configuration row with the code's default."""
    assert name in Settings.model_fields, f"{name} is documented but is not a setting"
    assert re.search(rf"(?m)^#? ?{name}=", _read(ENV_EXAMPLE)), f".env.example has no {name}= line"
    rows = [ln for ln in _read(CONFIGURATION).splitlines() if ln.startswith(f"| `{name}` |")]
    assert len(rows) == 1, f"docs/configuration.md needs exactly one row for {name}"
    documented = [c.strip() for c in rows[0].split("|")][3]
    default = Settings.model_fields[name].default
    if default in ("", None):
        assert documented.startswith("—"), f"{name}: the documented default {documented!r} is not empty"
    else:
        assert documented == f"`{default}`", f"{name}: documented {documented!r}, code {default!r}"


def test_the_threshold_code_line_stays_commented():
    """An empty assignment does not parse as a float, so the unset form is the commented one."""
    assert not re.search(r"(?m)^DUPLICATE_SEMANTIC_THRESHOLD_CODE=", _read(ENV_EXAMPLE))


def test_no_doc_still_calls_prd_024_a_draft():
    """The roadmap and README no longer describe PRD-024 as planned or draft (STORY-015)."""
    for path in (ROADMAP, README):
        for line in _read(path).splitlines():
            if "PRD-024" in line:
                assert "draft" not in line.lower(), f"{path.name}: {line[:80]!r}"
    assert "- [x] **Semantic duplicate detection**" in _read(ROADMAP)


def test_features_and_testing_name_the_shipped_figures_and_the_eval():
    """The shipped threshold, the `/v1` code and the opt-in marker are named where operators look."""
    features = _read(FEATURES)
    assert "0.98" in features
    assert "semantic_duplicate_request" in features
    assert "semantic_eval" in _read(TESTING)
