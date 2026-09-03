from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PRODUCT = ROOT / "ui" / "product"


def _page(name: str) -> str:
    return (PRODUCT / name).read_text(encoding="utf-8")


def test_signup_explains_one_google_flow_for_new_and_returning_users():
    source = _page("signup.html")

    assert "Sign in or create your account" in source
    assert "same Google button whether you are new or returning" in source
    assert "No separate password is needed" in source
    assert "Returning users continue to their saved profile" in source
    assert source.count('class="step-label done">Your account</span>') == 2


def test_profile_consumers_use_session_scoped_identity_and_shared_api_client():
    for name in ("profile.html", "analytics.html", "resume.html"):
        source = _page(name)

        assert "await window.StarityAPI.session()" in source
        assert "window.StarityAPI.personId()" in source
        assert "window.location.replace(window.StarityAPI.signInURL())" in source
        assert "cachedPersonId !== pid" in source
        assert "await window.StarityAPI.brain(" in source
        assert "await window.StarityAPI.careerDna(" in source
        assert "if (!response.ok)" in source
        assert "window.StarityAPI.clearIdentity();" in source
        assert "fetch(" not in source


def test_analytics_write_uses_csrf_aware_shared_api_client():
    source = _page("analytics.html")
    request = source[
        source.index("var intel = null;"):
        source.index("var archetype = null;")
    ]

    assert "window.StarityAPI.brain(" in request
    assert "method: 'POST'" in request
    assert "responseJson(r, 'Career intelligence request')" in request


def test_roadmap_actions_fail_closed_and_preview_is_owner_scoped():
    source = _page("roadmap.html")

    assert "window.location.replace(window.StarityAPI.signInURL())" in source
    assert "window.StarityAPI.brain(path" in source
    assert "if (!response.ok)" in source
    assert "fetch(" not in source
    assert 'jpost("/brain/followup/preview/"' in source
    assert 'jpost(null,' not in source
    assert '"/brain/followup/run"' not in source
    assert "Could not update that action" in source
    assert "Could not complete the plan" in source
    assert "Could not archive the plan" in source
    assert "Could not save follow-up preferences" in source
    assert "window.StarityAPI.clearIdentity();" in source
    assert "starity_plan_request:" in source
    assert "request_id: planGenerationRequestId" in source
    assert "sessionStorage.removeItem(planRequestKey)" in source


def test_settings_uses_session_owner_and_checks_destructive_response():
    source = _page("settings.html")

    assert "const uid = () => _personId;" in source
    assert "await window.StarityAPI.session()" in source
    assert "window.location.replace(window.StarityAPI.signInURL())" in source
    assert "await window.StarityAPI.brain(path" in source
    assert 'method: "DELETE"' in source
    assert "if (!response.ok)" in source
    assert 'id="devSection" hidden' in source
    assert 'id="localAuthSection" hidden' in source
    assert '$("#localAuthSection").hidden = false;' in source
    assert "demo-junior-1" not in source
    assert "localStorage.clear" not in source
    assert "fetch(" not in source

    deletion = source[source.index('$("#confirmDelete").onclick'):]
    assert deletion.index("await brainDelete(") < deletion.index(
        "window.StarityAPI.clearIdentity();"
    )
    assert "window.StarityAPI.clearSession();" in deletion
    assert "Deletion failed. Please try again." in deletion


def test_settings_mobile_rule_overrides_desktop_rail():
    source = _page("settings.html")

    desktop_rail = source.index(".rail{background:")
    mobile_rule = source.index("@media(max-width:820px)")
    assert desktop_rail < mobile_rule
    assert ".rail{display:none}" in source[mobile_rule:]
