"""The Resume Optimizer carries the new design without the mockup's demo data.

The design was supplied as a static comp whose own comment reads "DEMO data;
CTO binds Career DNA ... via career_dna_service". Its figures are invented -
Sarah Mitchell, a 91% Trust Score, a 94% ATS Match, Top 14% market rank,
Strategic Thinking 92%. Shipping those would undo the work of making these tabs
show real records.

So the structure is the comp's and every value is the server's. These tests pin
both halves: the design's building blocks are present, and none of the comp's
fabricated content came with them.
"""

from __future__ import annotations

import pathlib
import re

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = ROOT / "ui" / "product" / "resume.html"
SOURCE = PAGE.read_text(encoding="utf-8")


def _without_comments(text: str) -> str:
    """What actually reaches the user: no HTML or line comments.

    A comment may name the mockup's invented values in order to explain why they
    were left out, and that must not read as shipping them.
    """
    stripped = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    return "\n".join(
        line for line in stripped.split("\n") if not line.strip().startswith("//")
    )


SHIPPED = _without_comments(SOURCE)


# -- The design ---------------------------------------------------------------


@pytest.mark.parametrize("selector", [
    ".wrap",        # two column workspace + insight rail
    ".rs",          # the right hand rail
    ".hub",         # Analytics Hub
    ".repo",        # Work Repository grid
    ".tip",         # dark source note
    ".evid",        # Experience Evidence panel
    ".impact",      # Business Impact Highlight
    ".cols",        # responsibilities / achievements columns
    ".chips",       # Core Competencies
])
def test_the_design_building_blocks_are_styled(selector):
    style = SOURCE[SOURCE.index("<style>"):SOURCE.index("</style>")]
    assert re.search(re.escape(selector) + r"[\s,{.:]", style), selector


def test_the_toolbar_uses_the_designs_labels():
    assert "&#x2913; PDF<" in SOURCE
    assert "&#x2726; AI Finalize<" in SOURCE
    # Shortened labels still need an unambiguous accessible name.
    assert 'aria-label="Print or save as PDF"' in SOURCE
    assert 'aria-label="AI Finalize"' in SOURCE


def test_work_experience_uses_the_two_column_layout():
    assert '<div class="k">Key Responsibilities</div>' in SOURCE
    assert '<div class="k">Core Achievements</div>' in SOURCE


def test_the_impact_highlight_comes_from_a_measured_achievement():
    """The comp hardcodes one. Ours only appears when a real metric exists."""
    assert "Business Impact Highlight" in SOURCE
    assert "work.achievements.find" in SOURCE
    assert "/\\d/.test" in SOURCE, "the highlight must require a number"


# -- None of the comp's demo data ---------------------------------------------


@pytest.mark.parametrize("invented", [
    "Sarah Mitchell",
    "CloudEdge Technologies",
    "GrowthStack",
    "Trust Score",
    "AI Signal Extraction",
    "Strategic Thinking",
    "Top 14%",
    "Version 2.4",
    "Last saved 2m ago",
    "Enterprise Sales Enablement",
])
def test_no_mockup_demo_content_shipped(invented):
    assert invented not in SHIPPED, invented


@pytest.mark.parametrize("fabricated_metric", ["91%", "94%", "92%", "88%", "87</", "142<"])
def test_no_hardcoded_scores_shipped(fabricated_metric):
    """Every number on this page must come from the profile, not the comp."""
    assert fabricated_metric not in SHIPPED, fabricated_metric


def test_the_panels_without_a_data_source_stay_honest():
    """ATS and peer benchmarking have no server feed; they must say so."""
    assert ">Not run<" in SOURCE
    assert "Disabled until a verified, current market-data source is connected." in SOURCE


def test_every_sidebar_number_is_bound_to_an_element_the_script_fills():
    for element in ("s-completeness", "s-skills", "s-pct", "s-ats",
                    "r-roles", "r-skills", "r-achievements",
                    "r-education", "r-proof", "r-files"):
        assert f'id="{element}"' in SOURCE, element
        assert f"getElementById('{element}')" in SOURCE or f'"{element}"' in SOURCE


# -- Conventions this repo has already paid for -------------------------------


def test_the_page_source_is_pure_ascii():
    assert all(ord(character) < 128 for character in SOURCE), "non-ASCII in source"


def test_typographic_separators_survive_as_escapes():
    """ASCII source, real glyphs in the DOM."""
    assert "\\u2014" in SOURCE or "\\u2013" in SOURCE
    assert "\\u00b7" in SOURCE


def test_the_page_still_routes_every_call_through_the_shared_client():
    assert "fetch(" not in SOURCE
    assert "await window.StarityAPI.session()" in SOURCE
