"""Career Analytics carries the supplied design, without its demo figures.

The design was supplied as a static comp whose own comment reads "DEMO data;
CTO binds the real Career DNA graph via career_dna_service". Every number in it
is invented - Sarah Mitchell, 88% Growth Health, 92% GTM Strategy, 94% culture
compatibility, a 5-50 optimal team size, an 84% -> 91% impact upgrade.

The brief was: use the exact design, and where a section has no data keep the
section and leave it empty. So these tests pin both halves - every section of
the comp is present in the comp's order, and none of its fabricated figures
shipped with it.
"""

from __future__ import annotations

import pathlib
import re

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = ROOT / "ui" / "product" / "analytics.html"
SOURCE = PAGE.read_text(encoding="utf-8")


def _without_comments(text: str) -> str:
    """What actually reaches the user.

    A comment may name the comp's invented values in order to explain why they
    were left out; that must not read as shipping them.
    """
    stripped = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    return "\n".join(
        line for line in stripped.split("\n") if not line.strip().startswith("//")
    )


SHIPPED = _without_comments(SOURCE)


# -- Every section of the comp, in the comp's order ---------------------------


SECTIONS = [
    "Career Intelligence Report",
    "Growth Health",
    "Market Value",
    "Journey Intelligence",
    "Behavioral Intelligence",
    "Communication",
    "Leadership",
    "Business Intelligence",
    "Critical gap analysis",
    "Gap Analysis &amp; Growth Vectors",
    "Culture Mapping",
    "Team Fit Analysis",
    "Primary Strategic Path",
    "Alternative Trajectories",
    "Market Intelligence",
    "Impact Validation",
    "AI Strategist Intelligence Executive Summary",
    "Final Recommendation",
    "Full Report PDF",
]


@pytest.mark.parametrize("section", SECTIONS)
def test_the_section_is_present(section):
    assert section in SOURCE, section


# "Leadership" appears twice on purpose - as a header gauge and as the row-one
# card - so it cannot anchor an ordering check.
ORDERED = [section for section in SECTIONS if section != "Leadership"]


def test_the_sections_appear_in_the_comps_order():
    render = SHIPPED[
        SHIPPED.index("var html = ''"):SHIPPED.index("mainEl.innerHTML = html;")
    ]
    positions = [render.index(section) for section in ORDERED]
    assert positions == sorted(positions), "sections are out of the comp's order"


@pytest.mark.parametrize("column", [
    "Role Designation", "Market Demand", "Avg. Compensation", "Competition Level",
])
def test_the_market_table_uses_the_comps_columns(column):
    assert column in SOURCE, column


# -- The comp's building blocks and its type scale ----------------------------


@pytest.mark.parametrize("selector", [
    ".hd", ".scorebox", ".conf", ".ring", ".split", ".li",
    ".path", ".alt", ".impact", ".exec", ".btnpdf", ".g2", ".g3",
])
def test_the_design_building_blocks_are_styled(selector):
    style = SOURCE[SOURCE.index("<style>"):SOURCE.index("</style>")]
    assert re.search(re.escape(selector) + r"[\s,{.:]", style), selector


@pytest.mark.parametrize(("rule", "size"), [
    (".hd h1", "23px"),
    (".hd p", "13px"),
    (".h2", "15px"),
    (".lbl", "10px"),
    (".tiny", "11px"),
    (".scorebox .row", "12px"),
    (".li", "12.5px"),
    (".path .role", "13px"),
    (".path .meta", "11.5px"),
    (".alt b", "13px"),
    ("table", "13px"),
    ("th", "10px"),
    (".exec h3", "15px"),
    (".exec .sub", "11px"),
    (".exec .p", "12.5px"),
    (".exec .fin .rec", "13px"),
    (".btnpdf", "12.5px"),
    (".impact .big .v", "34px"),
])
def test_the_type_scale_matches_the_comp(rule, size):
    """Font sizes are part of the approved design, not an implementation detail."""
    style = SOURCE[SOURCE.index("<style>"):SOURCE.index("</style>")]
    match = re.search(re.escape(rule) + r"\{[^}]*\}", style)
    assert match, rule
    assert f"font-size:{size}" in match.group(0), f"{rule} should be {size}"


def test_the_body_keeps_the_comps_base_size():
    style = SOURCE[SOURCE.index("<style>"):SOURCE.index("</style>")]
    body = re.search(r"body\{[^}]*\}", style).group(0)
    assert "font-size:14px" in body
    assert "line-height:1.5" in body


def test_role_summary_uses_positions_instead_of_every_graph_row():
    """Projects are graph Role nodes too, but they are not positions held."""
    assert "window.StarityAPI.careerPositions(gp || roles)" in SOURCE
    assert "var currentPosition = positions.find" in SOURCE
    assert "var roleCount = positions.length || careerHistory.length" in SOURCE
    assert "count(roleCount, 'role', 'roles')" in SOURCE
    assert "count(roles.length || careerHistory.length" not in SOURCE


def test_user_confirmed_identity_title_precedes_resume_position_fallback():
    title_block = SOURCE[SOURCE.index("var currentPosition = positions.find") :]
    title_block = title_block[: title_block.index("var targetTitle")]

    assert "var currentTitle = identity.current_title || dna.title || '';" in title_block
    assert "if (!currentTitle && currentPosition)" in title_block


def test_experience_uses_the_shared_non_overlapping_position_span():
    assert "window.StarityAPI.careerSpanYears(timeline.positions)" in SOURCE
    old_earliest_start_approximation = "new Date() - earliest"
    assert old_earliest_start_approximation not in SOURCE


# -- None of the comp's demo data ---------------------------------------------


@pytest.mark.parametrize("invented", [
    "Sarah Mitchell",
    "Growth Builder",
    "CloudEdge",
    "GrowthStack",
    "Fractional VP Marketing",
    "Series B",
    "Pattern Analysis v4.2",
    "Optimal team size",
    "Enterprise Sales Enablement",
    "Investor Communication",
    "Evidence-Verified",
])
def test_no_mockup_demo_content_shipped(invented):
    assert invented not in SHIPPED, invented


@pytest.mark.parametrize("figure", [
    "88%", "84%", "81%", "91%", "92%", "90%", "94%", "52%", "45%", "40%",
    "38%", "76%", "85%", "72%", "5-50", "35L", "50L", "55L", "80L",
])
def test_no_hardcoded_score_shipped(figure):
    """Every number on this page must come from the server, not the comp."""
    assert figure not in SHIPPED, figure


# -- Empty rather than invented ------------------------------------------------


@pytest.mark.parametrize("unscored", [
    "Executive and storytelling signals are not measured yet",
    "Ownership focus is not scored yet",
    "Pipeline ownership, revenue attribution and sales-enablement signals",
    "Company-stage compatibility is not scored yet",
    "Team-leader and individual-contributor fit are not scored yet",
    "Evidence-verified confidence needs a scored profile",
])
def test_a_section_with_no_feed_says_so(unscored):
    assert unscored in SOURCE, unscored


def test_the_header_gauges_hold_their_place_without_a_score():
    """The comp's three gauges have no source. They keep their rows and read
    "Not scored" rather than rendering a filled bar."""
    assert "Not scored" in SOURCE
    assert "'Growth Health', 'Market Value', 'Leadership'" in SOURCE


def test_the_archetype_confidence_is_absent_rather_than_defaulted():
    assert "archetypeConfidence" in SOURCE
    assert "if (archetypeConfidence)" in SOURCE


# -- Conventions this repo has already paid for -------------------------------


def test_the_page_source_is_pure_ascii():
    assert all(ord(character) < 128 for character in SOURCE), "non-ASCII in source"


def test_the_page_still_routes_every_call_through_the_shared_client():
    assert "fetch(" not in SOURCE
    assert "window.StarityAPI.session()" in SOURCE


def test_counts_are_pluralised():
    """"1 roles" reads as a bug on a report a candidate is meant to trust."""
    assert "function count(" in SOURCE
    assert "n === 1 ? one : many" in SOURCE


def test_the_pdf_button_prints_rather_than_claiming_a_server_report():
    assert 'id="btn-report-pdf"' in SOURCE
    assert "window.print()" in SOURCE
