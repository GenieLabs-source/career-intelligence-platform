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
    # Section names are kept - see the "every section survives" tests below.
    # What must never ship is a figure the comp made up.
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


def test_a_measure_that_has_not_been_taken_says_so():
    """ATS has a real feed but only after a run, so it must not imply a score
    before one exists."""
    assert ">Not run<" in SOURCE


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


# -- The four panels added from the comp, and the crash found doing it --------


def test_the_ats_match_bar_exists_and_stays_hidden_until_scored():
    """An empty bar next to "Not run" would read as a zero score."""
    assert 'id="s-ats-bar-wrap" hidden' in SOURCE
    assert "atsWrap.hidden = score === null" in SOURCE


def test_the_evidence_breakdown_uses_real_proof_types():
    """The comp invents its categories; ours are the types the data can hold."""
    assert 'id="evidence-types"' in SOURCE
    for proof_type in ("project", "case_study", "publication",
                       "award", "certification"):
        assert f"'{proof_type}'" in SOURCE, proof_type
    # ...and not the comp's invented ones.
    assert "Presentations" not in SHIPPED
    assert "Reports" not in SHIPPED


def test_achievement_verification_waits_for_a_real_run():
    assert 'id="verification-panel"' in SOURCE
    assert "Run AI Finalize" in SOURCE
    # It must be labelled as a model assessment, not external verification.
    assert "AI assessment of your stored evidence" in SOURCE


def test_a_bullet_suggestion_only_attaches_to_the_role_it_came_from():
    """Guessing which job a suggestion belongs to would misattribute advice."""
    assert "function suggestionsForWork" in SOURCE
    assert "haystack.indexOf(original) !== -1" in SOURCE
    assert "original.length > 12" in SOURCE


def test_compact_result_text_is_defined():
    """It was called twice and never defined.

    AI Finalize threw "compactResultText is not defined" as soon as the model
    returned a structured missing-keyword rather than a plain string, and the
    catch wrote the error into the dialog it had just closed - so the run looked
    like it had simply produced nothing.
    """
    assert "function compactResultText(" in SOURCE
    # Both call sites must still resolve to it.
    assert "compactResultText(row" in SOURCE
    assert "compactResultText(item)" in SOURCE


def test_a_claim_status_reads_either_field_the_endpoint_uses():
    """Reading only `status` made one panel say UNVERIFIED while another said
    Supported for the same claim."""
    assert "item.verdict || item.status" in SOURCE


# -- Panels follow the data ---------------------------------------------------


def test_a_panel_with_no_data_keeps_its_place_and_says_why():
    """Every section from the comp is kept so the shape of the page is settled
    and the data can be sourced later. A panel with nothing behind it states
    that plainly - it never shows a number nobody measured."""
    for panel, honest in (
        ("signal-panel", "not measured yet"),
        ("trajectory-panel", "Growth over time needs more than one"),
        ("benchmark-panel", "not available yet"),
    ):  # noqa: E501 - each keeps the comp's own position
        assert f'id="{panel}"' in SOURCE, panel
        assert honest in SOURCE, panel
    # The old benchmark button had a handler that could never succeed.
    assert "btn-benchmark" not in SOURCE


def test_the_summary_gap_no_longer_reports_a_platform_limitation():
    """It was pushed unconditionally and headed every profile's Critical Gaps,
    describing something the reader cannot act on. The rest are actionable."""
    assert "Professional summary not displayed" not in SHIPPED
    for actionable in ("No mapped skills", "Work experience missing"):
        assert actionable in SOURCE, actionable


def test_source_backed_share_is_rendered_from_measured_provenance():
    assert 'id="s-provenance"' in SOURCE
    assert "source_provenance" in SOURCE
    assert "claims_supported" in SOURCE


def test_an_unmeasured_profile_shows_no_trust_figure():
    """No resume ingested means no measurement; zero percent would be a lie."""
    assert 'id="s-provenance-row" hidden' in SOURCE
    assert "row.hidden = true" in SOURCE


# -- Defects visible on the deployed page -------------------------------------


def test_a_bullet_does_not_repeat_the_heading_it_sits_under():
    """Achievements rendered as "... by roughly 30% . Metric: 30.0 percent .
    Context: Senior QA Engineer at Infotech Solutions Pvt. Ltd." The context is
    the role heading the bullet is already printed beneath."""
    assert "'Context: '" not in SOURCE
    assert "item.context" not in SHIPPED


def test_a_metric_already_stated_in_words_is_not_repeated():
    """The guard compared "30.0 percent" against a sentence saying "30%"."""
    assert "function metricStatedIn(" in SOURCE
    assert "' percent'" in SOURCE or "'percent'" in SOURCE
    assert "parseFloat" in SOURCE


def test_a_role_without_responsibilities_uses_the_full_width():
    """Role nodes carry no responsibilities array, so the two-column grid left
    every role with a blank left half and its bullets shoved right."""
    assert "onecol" in SOURCE
    assert ".onecol{display:grid;grid-template-columns:1fr" in SOURCE
    assert "bothColumns ? 'cols' : 'onecol'" in SOURCE


def test_work_experience_contains_positions_and_projects_get_their_own_section():
    """A graph row is not necessarily a job.

    Resume ingestion preserves projects and engagements as Role nodes, so
    mapping every row into Work Experience duplicated employers and counted
    project names as positions. The shared grouping keeps every row visible
    while separating what the candidate held from what they delivered.
    """
    assert "window.StarityAPI.careerPositions(gp || roles)" in SOURCE
    assert "buildWorkData(timeline, careerHistory, achievements)" in SOURCE
    assert "projectItems: workData.projectItems" in SOURCE
    assert "sectionHeader('Projects & Engagements', 'Add Project')" in SOURCE
    assert "renderResumeItem(work, 'Work Experience')" in SOURCE
    assert "renderResumeItem(project, 'Projects & Engagements')" in SOURCE


def test_resume_header_and_role_metric_use_positions_not_raw_graph_rows():
    assert "var graphCurrentRole = positionRows.find" in SOURCE
    assert "}) || positionRows[0];" in SOURCE
    assert "String(model.workItems.length)" in SOURCE
    assert "}) || roles[0];" not in SOURCE


def test_the_impact_highlight_is_not_a_bullet_already_shown():
    assert "shown.indexOf(item) === -1" in SOURCE


def test_a_degree_enum_is_not_printed_in_lower_case():
    """Degree nodes persist only degree_type, so the page rendered
    "bachelor in Computer Science"."""
    assert "function titleCaseDegree(" in SOURCE
    assert "titleCaseDegree(" in SOURCE.replace("function titleCaseDegree(", "", 1)


# -- Every comp section is present, with real data or an honest empty state ---


@pytest.mark.parametrize("section", [
    "Professional Summary",
    "Core Competencies",
    "Experience Evidence",
    "Latest Evidence &amp; Verification",
    "AI Signal Extraction",
    "Missing from Resume",
    "Career Trajectory",
    "Peer Benchmarking",
    "Work Experience",
    "Education & Certifications",
])
def test_the_comp_sections_all_survive(section):
    assert section in SOURCE, section


def test_the_professional_summary_is_the_resumes_own_text():
    """The contract already carries a "summary" category, so this paragraph was
    extracted all along and merely had nowhere to appear."""
    assert "'summary'" in SOURCE
    assert "summaryEvidence" in SOURCE
    assert "summary: summaryText" in SOURCE


def test_the_summary_is_not_also_listed_as_a_leftover_detail():
    assert "!== 'summary'" in SOURCE


def test_the_version_indicator_uses_a_real_upload_count():
    """The comp's "Version 2.4" has no source. The number of resumes committed
    does, and the server now reports it."""
    assert "resume_version" in SOURCE
    assert "'Version ' + model.resumeVersion" in SOURCE
    assert "function relativeTime(" in SOURCE


def test_missing_keywords_come_from_a_real_run():
    assert "function renderMissingKeywords(" in SOURCE
    assert "missing_keywords" in SOURCE


def test_the_panels_sit_where_the_comp_puts_them():
    """The comp is specific about placement: achievement verification belongs
    in the left evidence column, the signal stack in the right one with the
    career trajectory bar inside it, and peer benchmarking is a sidebar card -
    not a strip under the evidence panel."""
    split = SOURCE[SOURCE.index('id="evidence-split"'):]
    split = split[:split.index("sync-note")]
    assert "Latest Evidence &amp; Verification" in split
    assert 'id="verification-panel"' in split
    assert "AI Signal Extraction" in split
    assert 'id="signal-panel"' in split
    assert 'id="missing-panel"' in split
    # The trajectory is the comp's dark .improve bar, inside the right column.
    assert 'class="improve" id="trajectory-panel"' in split
    # ...and benchmarking is not in the evidence panel at all.
    assert "benchmark-panel" not in split

    sidebar = SOURCE[SOURCE.index('class="rs"'):]
    sidebar = sidebar[:sidebar.index("optimize-dialog")]
    order = [
        sidebar.index("Analytics Hub"),
        sidebar.index("Critical Gaps"),
        sidebar.index("Peer Benchmarking"),
        sidebar.index("Work Repository"),
    ]
    assert order == sorted(order), "sidebar cards are out of the comp's order"


# -- The wait ------------------------------------------------------------------


def test_the_loader_moves():
    """A static sentence reads as a hung page. The profile round-trip takes
    seconds, so the difference between "working" and "stuck" is motion."""
    assert 'id="resume-loading"><span class="spinner"' in SOURCE
    assert ".spinner{" in SOURCE
    assert "@keyframes spin{" in SOURCE
    # ...and it is static markup, so it is on screen before the page's own
    # logic runs rather than being written by it.
    body_start = SOURCE.index("<body>")
    body = SOURCE[body_start:SOURCE.index("window.StarityAPI.withLoading(")]
    assert 'id="resume-loading"' in body
    # The shared cover goes up ahead of all of it, on the first line after
    # <body>, so the layout is never painted mid-fill. This static loader is
    # what sits behind that cover, inside the paper it belongs to.
    assert body.index("window.StarityAPI.showLoading(") < body.index(
        'id="resume-loading"'
    )


def test_motion_respects_the_reduced_motion_preference():
    assert "prefers-reduced-motion" in SOURCE


def test_the_two_profile_requests_do_not_wait_on_each_other():
    """Neither depends on the other; they were serial only because they were
    written as consecutive awaits, doubling the wait for no reason."""
    assert "await Promise.all" in SOURCE
    core = SOURCE[SOURCE.index("async function loadCoreData"):]
    core = core[:core.index("if (localDemo)")]
    assert "Promise.all" in core
    assert "'/brain/profile/'" in core
    assert "'/career-dna/profile/'" in core


# -- The uploaded document, not a reconstruction --------------------------------
#
# The page rebuilt a resume out of the graph and called it the person's resume.
# That text can only contain what extraction captured, so a role whose employer
# was dropped and an achievement that failed provenance simply were not in it -
# and the optimizer then graded a document its author never wrote. The upload is
# kept on file, so the page serves the file.


def test_the_uploaded_resume_can_be_opened():
    assert 'id="btn-view-original"' in SOURCE
    assert 'id="original-dialog"' in SOURCE
    assert 'aria-label="View the resume you uploaded"' in SOURCE


def test_the_page_reads_the_stored_resume():
    assert "'/career-dna/resume/' + encodeURIComponent(pid)" in SOURCE


def test_the_optimizer_grades_the_document_that_was_uploaded():
    """Prefer the upload; the reconstruction stays only as the fallback."""
    body = SOURCE[SOURCE.index("function resumeText()"):]
    body = body[: body.index("\n  }\n")]
    assert "state.uploadedResume" in body
    assert body.index("uploadedResume") < body.index("state.model")


def test_optimizer_fallback_preserves_projects_outside_work_experience():
    body = SOURCE[SOURCE.index("function resumeText()") :]
    body = body[: body.index("function compactResultText")]

    assert "appendWorkSection('WORK EXPERIENCE', model.workItems);" in body
    assert (
        "appendWorkSection('PROJECTS & ENGAGEMENTS', model.projectItems);"
        in body
    )


def test_the_button_hides_when_there_is_no_upload():
    """An empty dialog is worse than no button."""
    body = SOURCE[SOURCE.index("function renderUploadedResume()"):]
    assert "button.hidden = !text;" in body[:900]


def test_the_stored_resume_is_rendered_as_text_not_markup():
    """It is an uploaded file: it must never reach the page as HTML."""
    body = SOURCE[SOURCE.index("function renderUploadedResume()"):]
    assert "textContent = text" in body[:900]
    assert "innerHTML" not in body[:900]


# -- Reporting the record, not a placeholder -----------------------------------


def test_an_entry_with_no_employer_does_not_invent_one():
    """A resume that lists projects or clients names no employer at all.

    The row printed the literal word "Company" in that slot, which asserted an
    employer the document never gave - so a project read as a job at a firm
    called Company.
    """
    assert "work.company || 'Company'" not in SOURCE
    assert "if (work.company) {" in SOURCE


def test_a_locked_section_is_not_reported_as_an_empty_one():
    """"Career DNA returned no skills for this profile" about a profile holding
    thirty-three of them is a lock being reported as an absence."""
    assert "withheld_features" in SOURCE
    assert "Skills are not on your plan" in SOURCE
    assert "Career Evidence Vault is not on your plan" in SOURCE


def test_provenance_is_stated_once_and_not_on_every_row():
    """It said the same thing under every entry on the page."""
    assert SOURCE.count("Source: ") == 1


# -- Panels that had nothing behind them ---------------------------------------


def test_the_dead_panels_are_filled_from_the_stored_record():
    """AI Signal Extraction, Career Trajectory and Peer Benchmarking had no
    code that ever wrote them, and the ATS estimate appeared only after someone
    ran a job comparison. All four can be read off what is already stored."""
    assert "renderRecordSignals" in SOURCE
    assert "/brain/profile-intelligence/" in SOURCE
    for panel in ("signal-panel", "trajectory-panel", "benchmark-panel", "s-ats"):
        assert panel in SOURCE, panel


def test_a_job_comparison_still_wins_where_it_ran():
    """The stored-record estimate fills the gap; it does not overwrite a real
    ATS score once AI Finalize has produced one."""
    body = SOURCE[SOURCE.index("if (intel.ats_readiness)"):]
    assert "ats.textContent === 'Not run'" in body[:400]


def test_the_page_waits_for_the_ingest_rather_than_the_request():
    """The upload returns as soon as the file is stored, so the page follows
    the job instead of holding a connection open through the whole ingest."""
    assert "waitForResumeIngest" in SOURCE
    # The wait itself is the shared loop, bound to this upload's reservation.
    assert "window.StarityAPI.awaitResumeIngest(pid, {" in SOURCE
    assert "pollPath: accepted && accepted.poll," in SOURCE
    # Bounded: a job that never settles has to end as something actionable.
    # The bound is the shared loop's, fifteen minutes - an ingest can run
    # longer than the five this page used to allow before telling people to
    # reload while it was still finishing.
    client = (ROOT / "ui" / "starity-api.js").read_text(encoding="utf-8")
    loop = client[client.index("async function awaitResumeIngest("):]
    assert ": 900000;" in loop
    assert "still being read" in loop
    assert "Date.now() + 300000" not in SOURCE


# -- A withheld section names its price -----------------------------------------


def test_a_withheld_section_carries_the_upgrade_pill():
    """The page explains a withheld section in its own words and used to stop
    there. The profile's locked cards say which plan unlocks them and link to
    it; the same pill, built by the shared StarityAPI.planLockPill, now stands
    beside each explanation here. The plan is resolved before the first render
    so the pill is there when the section is."""
    assert 'href="/starity-plan-gate.css"' in SOURCE
    load = SOURCE[SOURCE.index("async function loadCoreData()"):]
    load = load[:load.index("renderResume();")]
    assert "state.planStatus = await window.StarityAPI.planStatus(pid);" in load
    assert SOURCE.count("lockPillHTML('skills_intelligence')") == 1
    assert SOURCE.count("lockPillHTML('evidence_vault')") == 1
    assert "window.StarityAPI.planLockPill(feature, state.planStatus)" in SOURCE
    # The pill is appended raw next to escaped text: it must only ever be the
    # element the shared API built, never page-assembled markup.
    assert "(gap.lock || '')" in SOURCE
