"""Professional Profile carries the supplied design, without its demo figures.

The comp's own comment reads "Data below is DEMO data; the CTO binds the real
Career DNA graph". Every number in it is invented - Sarah Mitchell, 88% Growth
Health, a 3,421 open-role count, 92% skill scores, "Priority 91" development
areas, an 89% system reliability score.

The brief was: align to the design, and where the information does not exist
keep the section without data. So these tests pin both halves - every section
of the comp is present in the comp's order, and none of its fabricated figures
shipped with it.
"""

from __future__ import annotations

import pathlib
import re

import pytest


ROOT = pathlib.Path(__file__).resolve().parents[1]
PAGE = ROOT / "ui" / "product" / "profile.html"
SOURCE = PAGE.read_text(encoding="utf-8")


def _without_comments(text: str) -> str:
    stripped = re.sub(r"<!--.*?-->", "", text, flags=re.DOTALL)
    return "\n".join(
        line for line in stripped.split("\n") if not line.strip().startswith("//")
    )


SHIPPED = _without_comments(SOURCE)

# The career map positions its nodes with percentages ("x2=\"80%\"",
# "left:20%"). Those are geometry, not scores, and must not be mistaken for
# one when checking that no figure from the comp shipped.
WITHOUT_GEOMETRY = re.sub(
    r"<svg class=\"links\">.*?</svg>", "", SHIPPED, flags=re.DOTALL
)
WITHOUT_GEOMETRY = re.sub(r'style="[^"]*"', "", WITHOUT_GEOMETRY)


# -- Every section of the comp, in the comp's order ---------------------------


COMP_SECTIONS = [
    "Professional Profile",
    "Why You Stand Out",
    "Executive Intelligence Summary",
    "Career Narrative",
    "Career History Timeline",
    "How Recruiters See You",
    "Skills Intelligence",
    "Advanced Development Areas",
    "Career Evidence Vault",
    "Career Map",
    "Work Style &amp; Personality Intelligence",
    "Future Career Intelligence",
]


@pytest.mark.parametrize("section", COMP_SECTIONS)
def test_the_comp_section_is_present(section):
    assert section in SOURCE, section


def test_the_sections_appear_in_the_comps_order():
    positions = [SHIPPED.index(section) for section in COMP_SECTIONS]
    assert positions == sorted(positions), "sections are out of the comp's order"


@pytest.mark.parametrize("kept", [
    "Education &amp; Certifications",
    "Connected Platforms",
])
def test_real_sections_the_comp_lacks_are_not_dropped(kept):
    """The comp has neither, but both render records this account really holds.
    Deleting data to match a mockup would be a regression, not an alignment."""
    assert kept in SOURCE, kept


@pytest.mark.parametrize("block", [
    "Hire Confidence", "Growth Timeline", "Market Position",
    "Best matching roles", "Top reasons to contact", "Potential concerns",
    "Target career path", "Goals &amp; constraints", "Consistency signals",
])
def test_the_comps_sub_blocks_are_present(block):
    assert block in SOURCE, block


# -- The comp's building blocks and its type scale ----------------------------


@pytest.mark.parametrize("selector", [
    ".ph", ".hero", ".idcard", ".photo", ".facts", ".metrics", ".forecast",
    ".fbadge", ".stand", ".exec", ".cols3", ".timeline", ".recruit", ".skill",
    ".dev", ".mapwrap", ".node", ".ws", ".rel", ".quote", ".future",
])
def test_the_design_building_blocks_are_styled(selector):
    style = SOURCE[SOURCE.index("<style>"):SOURCE.index("</style>")]
    assert re.search(re.escape(selector) + r"[\s,{.:]", style), selector


@pytest.mark.parametrize(("rule", "size"), [
    (".ph h1", "24px"),
    (".ph p", "13.5px"),
    (".h2", "15px"),
    (".tiny", "11px"),
    (".idtop h2", "19px"),
    (".idtop .role", "13.5px"),
    (".facts", "12px"),
    (".sec-h", "11px"),
    (".timeline .role", "13.5px"),
    (".timeline .co", "12.5px"),
    (".timeline .lpa", "12.5px"),
    (".recruit .rn", "13px"),
    (".li", "12.5px"),
    (".kv", "12.5px"),
    (".quote", "12.5px"),
    (".chip", "11px"),
])
def test_the_type_scale_matches_the_comp(rule, size):
    """Font sizes are part of the approved design, not an implementation detail."""
    style = SOURCE[SOURCE.index("<style>"):SOURCE.index("</style>")]
    match = re.search(re.escape(rule) + r"\{[^}]*\}", style)
    assert match, rule
    assert f"font-size:{size}" in match.group(0), f"{rule} should be {size}"


# -- None of the comp's demo data ---------------------------------------------


@pytest.mark.parametrize("invented", [
    "Sarah Mitchell",
    "CloudEdge Technologies",
    "GrowthStack",
    "Scaletronix",
    "3,421",
    "Top 15%",
    "Priority 91",
    "Premium-Focused Storytelling",
    "Collaborative Leader",
    "Fractional VP Marketing",
    "Enterprise Sales Enablement",
    "System reliability score",
])
def test_no_mockup_demo_content_shipped(invented):
    assert invented not in SHIPPED, invented


@pytest.mark.parametrize("figure", [
    "88%", "84%", "81%", "42%", "93%", "76%", "87%", "92%", "90%", "94%",
    "89%", "91%", "78%", "85%", "80%", "45%", "40%", "38%",
])
def test_no_hardcoded_score_shipped(figure):
    """Every number on this page must come from the server, not the comp."""
    assert figure not in WITHOUT_GEOMETRY, figure


# -- Order, not just presence -------------------------------------------------
#
# A media query adds no specificity. An equally specific rule declared after one
# therefore wins at every width, and the phone rule silently does nothing. The
# browser test that measures the result is opt-in behind RUN_BROWSER_TESTS=1,
# so this guard runs always.


def test_the_phone_grid_rules_come_after_the_bases_they_override():
    """The Executive Intelligence Summary stayed four tiles across on a phone.

    Its phone rules sat above the base rules they were meant to override, so
    "Not scored" was laid out in a 44px box and ran out over the tile borders.
    Nothing in either rule was wrong on its own - only the order was.
    roadmap.html carries the same warning about pricing.html's sidebar.
    """
    style = SOURCE[SOURCE.index("<style>"):SOURCE.index("</style>")]
    phone = style.index("@media(max-width:620px)")

    for selector in (".exec{display:grid", ".cols3{display:grid", ".stand{display:grid"):
        assert selector in style, selector
        assert style.index(selector) < phone, (
            f"{selector} is declared after the phone block, which cancels the "
            "phone rule for it"
        )

    phone_block = style[phone:style.index("}", style.index(".stand{grid-template", phone))]
    for override in (".exec{grid-template", ".cols3{grid-template", ".stand{grid-template"):
        assert override in phone_block, f"no phone rule for {override}"


def test_a_gated_section_is_never_hidden_for_being_empty():
    """The Career Map was hidden whenever no skills came back.

    The server empties what the plan has not paid for, so "no skills" IS the
    unsubscribed state - which made this the one gated section that showed a
    free user no lock and no price. It may only be hidden once entitlements say
    the map is unlocked and there is still nothing behind it.
    """
    body = SOURCE[SOURCE.index("// \u2500\u2500 Hide empty Career Map"):]
    hide = body[:body.index("// \u2500\u2500 Search \u2500\u2500")]

    assert "features.career_map !== true" in hide, (
        "the hide does not consult entitlements"
    )
    assert hide.index("features.career_map !== true") < hide.index("display = 'none'")


def test_the_timeline_groups_projects_under_their_position():
    """Three entries at one consultancy over the same years are one position,
    not three jobs. The comment above the renderer said so before the code
    did; this pins that the renderer goes through the grouping."""
    body = SOURCE[SOURCE.index("// \u2500\u2500 Career Timeline \u2500\u2500"):]
    body = body[:body.index("// \u2500\u2500 Education")]

    assert "timeline.positions.map(" in body, "one timeline row per position"
    assert "timeline.standalone" in body, "a project with no position is still listed"
    assert "roles.map(" not in body, "a row per graph entry is the bug"
    # The Roles tile counts the same positions the timeline shows.
    assert "document.getElementById('m-roles').textContent = positions.length" in SOURCE


# -- Empty rather than invented ------------------------------------------------


def test_the_executive_tiles_hold_their_place_without_a_score():
    """The comp's four tiles - Hire Confidence, Growth Timeline, Market
    Position, Leadership - have no source on this page."""
    for element in ("x-confidence", "x-timeline", "x-position", "x-leadership"):
        assert f'id="{element}"' in SOURCE, element
    assert SHIPPED.count("Not scored") >= 4


def test_a_development_area_shows_only_what_was_measured():
    """Current proficiency is real; a target and an effort estimate are not."""
    assert 'id="dev-areas"' in SOURCE
    assert "not set" in SOURCE
    assert "not planned" in SOURCE


def test_recruiter_view_is_empty_rather_than_generated():
    for element in ("recruit-roles", "recruit-reasons", "recruit-concerns"):
        assert f'id="{element}"' in SOURCE, element
    assert "Not generated yet." in SOURCE


def test_the_target_path_is_written_here_rather_than_deferred():
    """It used to point at another page and show nothing on this one.

    Every section carries a value now, so a block that pointed elsewhere was a
    block that never filled.
    """
    assert 'id="future-path"' in SOURCE
    assert "produced by Career Analytics" not in SOURCE
    assert "fillList('future-path', intel.target_path" in SOURCE


def test_goals_and_constraints_render_only_the_rows_on_file():
    assert "futureRows" in SOURCE
    assert "if (futureRows.length)" in SOURCE


# -- Conventions this repo has already paid for -------------------------------


def test_the_page_still_routes_every_call_through_the_shared_client():
    assert "fetch(" not in SOURCE
    assert "window.StarityAPI.session()" in SOURCE


def test_the_search_box_is_still_a_real_input():
    assert 'id="profile-search"' in SOURCE
    assert 'type="search"' in SOURCE


# -- The post-checkout banner --------------------------------------------------


def test_the_banner_reads_the_real_window_location():
    """This script once declared "var location" for the candidate's city,
    which hoisted and shadowed window.location across the whole function:
    bare location.search resolved to String.prototype.search - a function,
    not the query string - and the banner silently never appeared. The
    declaration is gone; the explicit form stays so it cannot come back."""
    assert "var location = " not in SOURCE, "the shadowing declaration"
    banner = SOURCE[SOURCE.index("function showUpgradeBanner"):]
    banner = banner[:banner.index("// Calculate experience from actual role dates")]
    assert "new URLSearchParams(window.location.search)" in banner
    assert "window.history.replaceState" in banner
    # No bare `location.` may survive in the code - a comment may name it in
    # order to explain why it is avoided.
    code = "\n".join(
        line for line in banner.split("\n") if not line.strip().startswith("//")
    ).replace("window.location.", "")
    assert re.search(r"(?<![.\w])location\.", code) is None


def test_the_banner_is_not_treated_as_a_searchable_section():
    """Every .main child is filtered on load with an empty query, which sets
    hidden = false. Left in that list the banner showed to everyone, empty."""
    assert "node.id !== 'upgrade-banner'" in SOURCE


# -- The comp's band, without the comp's figures -------------------------------
#
# The brief: follow the comp, drop no data, invent none. Those pull against each
# other in exactly two places - the metric band and the forecast panel - because
# the comp fills both with percentiles and indices that need a population to sit
# in. A growth percentile over one account is not a measurement. So the comp's
# labels stay, empty, and the counts they displaced move rather than go.


@pytest.mark.parametrize("label", [
    "Growth Health", "Market Value", "Execution Risk", "Career Velocity",
])
def test_the_comps_metric_band_is_present(label):
    assert label in SHIPPED, label


@pytest.mark.parametrize("label", [
    "Advanced Career Forecast", "Growth Speed", "Role Fit", "Readiness",
    "Score Projection",
])
def test_the_comps_forecast_panel_is_present(label):
    assert label in SHIPPED, label


@pytest.mark.parametrize("kept", [
    "DNA Completeness", "Evidence Signals", "Career Stage", "Target Salary",
    "Next Move", "Work Setup",
])
def test_the_real_figures_the_comp_displaced_are_kept(kept):
    """Every one of these is a record this account holds. Deleting them to
    match a mockup would be a regression, not an alignment."""
    assert kept in SHIPPED, kept


def test_the_unscoreable_band_ships_no_number():
    """These need a peer cohort. Empty is honest; a figure would not be."""
    for element in (
        "m-growth-health", "m-market-value", "m-execution-risk", "m-velocity",
        "f-growth-speed", "f-role-fit", "f-readiness", "f-projection",
    ):
        assert f'id="{element}"' in SOURCE, element


def test_the_tiles_discovery_can_answer_are_read_not_estimated():
    """Timeline and leadership are answers the person gave, not scores."""
    assert "target_timeline_months" in SOURCE
    assert "leadership_appetite" in SOURCE
    # Read straight through, with no arithmetic dressed up as a measurement.
    assert "Individual contributor" in SOURCE


def test_the_written_sections_are_filled_from_the_records():
    """Executive Summary, Recruiter Pitch and Leadership Summary read '—' until
    something writes them, and what writes them may only use records already on
    the profile."""
    assert "/brain/profile-intelligence/" in SOURCE
    for element in ("x-summary", "x-pitch", "x-leadsummary"):
        assert f'id="{element}"' in SOURCE, element


def test_a_section_with_nothing_behind_it_is_left_alone():
    """Blank stays blank rather than being filled."""
    body = SOURCE[SOURCE.index("['x-summary', 'executive_summary']"):]
    assert "if (!text) return;" in body[:600]


def test_what_the_person_told_the_coach_is_never_overwritten():
    """Read from the resume fills a blank section; it does not replace an
    answer somebody actually gave."""
    body = SOURCE[SOURCE.index("function fillIfEmpty"):]
    assert "if (!unfilled) return;" in body[:900]
    # And the reader is told which one they are looking at.
    assert "Read from your resume" in SOURCE


def test_a_locked_count_is_not_reported_as_zero():
    """The server empties what the plan has not paid for and names it in
    withheld_features. Counting the emptied list showed "Skills 0" to someone
    whose resume had 44 of them, which reads as "we found nothing" rather than
    "this is locked"."""
    assert "withheld_features" in SOURCE
    body = SOURCE[SOURCE.index("var skillsLocked"):]
    # Unknown, not zero.
    assert "skillsLocked ? '\\u2014' : skills.length" in body[:400]
    assert "Upgrade to see them" in SOURCE


def test_a_total_that_excludes_locked_sections_says_so():
    """Evidence Signals and nodes-mapped sum only the categories this plan
    shows, so a smaller number must not read as lost evidence."""
    assert SOURCE.count(
        "Counts only what this plan shows. Locked sections are not included."
    ) == 2


def test_a_loading_state_always_resolves():
    """"Reading your roles..." is a loading state; left on the page after the
    request settled it reads as a page that hung."""
    body = SOURCE[SOURCE.index("['recruit-roles', 'future-path']"):]
    assert "intelUnavailable" in body[:700]
    assert "Reload to try again." in body[:700]
    assert "Not generated yet." in body[:700]
