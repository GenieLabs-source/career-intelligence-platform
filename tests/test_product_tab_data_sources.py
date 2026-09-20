"""The three Professional Profile tabs must render server data, not placeholders.

Covers profile.html, resume.html and analytics.html — the tabs reachable from
the Professional Profile top bar. Each assertion here replaced a hardcoded or
inert element that shipped to production: a "Coming soon" alert, a decorative
avatar, a search box that filtered nothing, and a literal "India" sent to the
salary model regardless of where the account said it works.
"""

from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import unquote, urlparse

import pytest


ROOT = Path(__file__).resolve().parents[1]
UI_DIR = ROOT / "ui"
PRODUCT = UI_DIR / "product"
APP_ORIGIN = "https://app.starity.test"
PERSON_ID = "tab-data-person"
TABS = ("profile.html", "resume.html", "analytics.html")


def _page(name: str) -> str:
    return (PRODUCT / name).read_text(encoding="utf-8")


def _require_browser_tests():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run product browser tests")
    return pytest.importorskip("playwright.sync_api")


# ── Source-level guards ─────────────────────────────────────────────────────


def test_profile_tabs_have_no_placeholder_actions():
    for name in TABS:
        source = _page(name)
        assert "Coming soon" not in source, name
        assert "alert('Coming soon!')" not in source, name


def test_profile_sidebar_links_to_the_pages_the_other_tabs_link_to():
    source = _page("profile.html")

    assert 'href="roadmap.html"' in source
    assert 'href="settings.html"' in source
    # Edit Profile used to be this link; it is a dialog on the page now, so
    # the coach is reached from the sidebar like every other page.
    assert 'href="coach.html"' in source


def test_every_tab_search_box_is_a_real_input():
    for name, field_id in (
        ("profile.html", "profile-search"),
        ("resume.html", "resume-search"),
        ("analytics.html", "analytics-search"),
    ):
        source = _page(name)
        marker = f'id="{field_id}"'
        assert marker in source, name
        tag = source[source.rindex("<", 0, source.index(marker)):]
        tag = tag[: tag.index(">") + 1]
        assert tag.startswith("<input "), name
        assert 'type="search"' in tag, name


def test_analytics_never_hardcodes_a_market_location():
    source = _page("analytics.html")

    assert "'India'" not in source
    assert '"India"' not in source
    # The location it does send comes from the account's recorded constraints.
    assert "constraintLocations" in source
    assert "if (location) intelRequest.location = location;" in source


def test_profile_does_not_reuse_career_stage_as_the_sector():
    source = _page("profile.html")

    sector_line = next(
        line for line in source.splitlines() if "getElementById('p-sector')" in line
    )
    assert "career_stage" not in sector_line


# ── Rendered behaviour ──────────────────────────────────────────────────────


def _session_payload() -> dict[str, object]:
    return {
        "authenticated": True,
        "person_id": PERSON_ID,
        "user": {
            "person_id": PERSON_ID,
            "name": "Asha Verma",
            "email": "asha@example.test",
            "picture": "",
        },
        "csrf_token": "tab-csrf-" + ("t" * 32),
    }


def _graph_profile() -> dict[str, object]:
    return {
        "person_id": PERSON_ID,
        "career_stage": "Growth Phase",
        "completeness_pct": 42,
        "roles": [
            {
                "title": "Platform Engineer",
                "employer": "Northstar",
                "is_current": True,
                "start_date": "2019",
            }
        ],
        "skills": [{"name": "Distributed Systems", "confidence": 0.8}],
        "achievements": [],
        "goals": [{"next_move": "Scale"}],
        "motivators": [{"primary_drivers": ["Stability"]}],
        "constraints": [
            {"locations": ["Ahmedabad", "Bengaluru", "Bhubaneswar"]}
        ],
        "work_style": [],
        "education": [],
        "certifications": [],
    }


def _install_routes(page, intelligence_bodies: list[dict]) -> None:
    def route_app(route):
        request = route.request
        path = unquote(urlparse(request.url).path)

        if path == "/api/brain/auth/me":
            route.fulfill(json=_session_payload())
            return
        if path == "/api/brain/auth/config":
            route.fulfill(
                json={
                    "google_enabled": True,
                    "google_client_id": "browser.apps.googleusercontent.com",
                    "auth_required": True,
                    "demo_login_enabled": False,
                    "csrf_token": "login-csrf-" + ("l" * 32),
                }
            )
            return
        if path == f"/api/brain/brain/profile/{PERSON_ID}":
            route.fulfill(json={"person_id": PERSON_ID, "profile": None})
            return
        if path == "/api/brain/candidate/career-intelligence":
            intelligence_bodies.append(json.loads(request.post_data or "{}"))
            route.fulfill(
                json={
                    "career_map": None,
                    "alternate_paths": None,
                    "salary_intelligence": None,
                }
            )
            return
        if path == f"/api/brain/candidate/archetype/{PERSON_ID}":
            route.fulfill(json={"archetype": "Builder", "description": "Ships"})
            return
        if path == f"/api/career-dna/career-dna/profile/{PERSON_ID}":
            route.fulfill(json=_graph_profile())
            return
        if path.startswith("/api/"):
            route.fulfill(json={})
            return

        target = UI_DIR / path.lstrip("/")
        if target.is_file():
            route.fulfill(
                body=target.read_bytes(),
                content_type=mimetypes.guess_type(target.name)[0]
                or "application/octet-stream",
            )
            return
        route.fulfill(status=404, body="not found", content_type="text/plain")

    page.route("https://**/*", lambda route: route.abort())
    page.route(f"{APP_ORIGIN}/**", route_app)


def _new_page(browser):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.add_init_script(
        """
        window.google = {accounts:{id:{
          initialize() {},
          renderButton() {},
          disableAutoSelect() {}
        }}};
        """
    )
    return page


def test_analytics_asks_the_market_about_the_recorded_locations():
    sync_api = _require_browser_tests()
    intelligence_bodies: list[dict] = []

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        _install_routes(page, intelligence_bodies)

        page.goto(
            f"{APP_ORIGIN}/product/analytics.html",
            wait_until="domcontentloaded",
        )
        page.get_by_role(
            "heading", name="Career Intelligence Report", exact=True
        ).wait_for()

        assert page_errors == []
        assert intelligence_bodies, "analytics must request career intelligence"
        assert intelligence_bodies[0]["location"] == (
            "Ahmedabad, Bengaluru, Bhubaneswar"
        )
        assert intelligence_bodies[0]["current_role"] == "Platform Engineer"

        browser.close()


def test_analytics_omits_location_when_the_account_recorded_none():
    sync_api = _require_browser_tests()
    intelligence_bodies: list[dict] = []

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        _install_routes(page, intelligence_bodies)
        page.route(
            f"{APP_ORIGIN}/api/career-dna/career-dna/profile/{PERSON_ID}",
            lambda route: route.fulfill(
                json={**_graph_profile(), "constraints": []}
            ),
        )

        page.goto(
            f"{APP_ORIGIN}/product/analytics.html",
            wait_until="domcontentloaded",
        )
        page.get_by_role(
            "heading", name="Career Intelligence Report", exact=True
        ).wait_for()

        assert intelligence_bodies
        assert "location" not in intelligence_bodies[0]

        browser.close()


def test_profile_header_renders_the_signed_in_account():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        _install_routes(page, [])

        page.goto(
            f"{APP_ORIGIN}/product/profile.html",
            wait_until="domcontentloaded",
        )
        page.wait_for_function(
            "document.querySelector('#p-name')?.textContent === 'Asha Verma'"
        )

        assert page_errors == []
        assert page.locator("#top-avatar").inner_text() == "AV"
        # Career stage belongs in the Career DNA Summary, not the Sector fact.
        assert page.locator("#p-sector").inner_text() == "—"
        assert page.locator("#f-stage").inner_text() == "Growth Phase"
        # An unknown CTC leaves no empty pill behind.
        assert page.locator("#p-ctc-tag").is_hidden()

        browser.close()


def test_profile_search_filters_the_rendered_cards():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        _install_routes(page, [])

        page.goto(
            f"{APP_ORIGIN}/product/profile.html",
            wait_until="domcontentloaded",
        )
        page.wait_for_function(
            "document.querySelector('#p-name')?.textContent === 'Asha Verma'"
        )

        timeline = page.locator("#timeline-card")
        assert timeline.is_visible()

        page.fill("#profile-search", "Distributed Systems")
        page.wait_for_function(
            "document.getElementById('timeline-card').hidden === true"
        )
        assert page.locator("#profile-search-empty").is_hidden()

        page.fill("#profile-search", "no-such-section-anywhere")
        page.wait_for_function(
            "document.getElementById('profile-search-empty').hidden === false"
        )

        page.fill("#profile-search", "")
        page.wait_for_function(
            "document.getElementById('timeline-card').hidden === false"
        )

        browser.close()


def test_analytics_search_filters_the_report_cards():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        _install_routes(page, [])

        page.goto(
            f"{APP_ORIGIN}/product/analytics.html",
            wait_until="domcontentloaded",
        )
        page.get_by_role(
            "heading", name="Career Intelligence Report", exact=True
        ).wait_for()

        page.fill("#analytics-search", "no-such-section-anywhere")
        page.wait_for_function(
            "document.getElementById('analytics-search-empty').hidden === false"
        )
        assert page.locator("#analytics-main .card:not([hidden])").count() == 0

        # The approved design names this section "Behavioral Intelligence";
        # "Skills Intelligence" was the heading it replaced.
        page.fill("#analytics-search", "Behavioral Intelligence")
        page.wait_for_function(
            "document.getElementById('analytics-search-empty').hidden === true"
        )
        assert page.locator("#analytics-main .card:not([hidden])").count() >= 1

        browser.close()
