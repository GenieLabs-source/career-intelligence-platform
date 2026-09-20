"""Work-history facts must mean the same thing on every candidate page."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
INDEX = (ROOT / "ui" / "index.html").read_text(encoding="utf-8")


def test_dashboard_uses_shared_position_grouping_and_span():
    assert "api.careerPositions(profile || {})" in INDEX
    assert "window.StarityAPI.careerSpanYears(roles)" in INDEX
    assert "_deriveExperienceFromRoleDates(_profilePositions(_careerDNAProfile))" in INDEX


def test_dashboard_counts_positions_in_the_dna_panel_and_insights():
    assert "`${positions.length} roles | ${skills.length} skills" in INDEX

    insights = INDEX[INDEX.index("function _renderInsightsProfile(profile)"):]
    insights = insights[:insights.index("function _renderInsightsProfileError")]
    assert "const roles = _profilePositions(profile);" in insights
    assert "${roles.length} roles" in insights
    assert "const roles = _profileRoles(profile);" not in insights


def test_current_role_never_falls_back_to_a_project_row():
    current = INDEX[INDEX.index("function _currentProfileRole(profile)"):]
    current = current[:current.index("function _parseRoleEvidenceDate")]
    assert "const positions = _profilePositions(profile);" in current
    assert "positions.find(role => role?.is_current === true)" in current
    assert "_profileRoles(profile)" not in current
