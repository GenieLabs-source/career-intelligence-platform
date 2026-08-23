from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import quote, unquote, urlparse

import pytest


ROOT = Path(__file__).resolve().parents[1]
UI_DIR = ROOT / "ui"
APP_ORIGIN = "https://app.starity.test"
PERSON_ID = "browser-security-person"
HTML_PAYLOAD = (
    '<img data-xss-probe="html" src="invalid-xss-probe" '
    'onerror="window.__storedXssExecuted += 1">'
)
ATTRIBUTE_PAYLOAD = (
    '0" data-xss-probe="attribute" '
    'onmouseover="window.__storedXssExecuted += 1'
)


def _require_browser_tests():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run product browser tests")
    return pytest.importorskip("playwright.sync_api")


def _session_payload() -> dict[str, object]:
    return {
        "authenticated": True,
        "person_id": PERSON_ID,
        "user": {
            "person_id": PERSON_ID,
            "name": "Safe Person",
            "email": "safe@example.test",
            "picture": "",
        },
        "csrf_token": "browser-csrf-" + ("c" * 32),
        "expires_at": 4_102_444_800,
    }


def _brain_profile(experience: object) -> dict[str, object]:
    return {
        "person_id": PERSON_ID,
        "summary": None,
        "profile": {
            "identity": {
                "name": "Safe Person",
                "current_title": "Platform Engineer",
                "target_title": "Staff Engineer",
                "experience_years": experience,
            },
            "career_history": [],
            "skills": [],
        },
    }


def _graph_profile(completeness: object) -> dict[str, object]:
    return {
        "person_id": PERSON_ID,
        "career_stage": "Experienced professional",
        "completeness_pct": completeness,
        "roles": [
            {
                "title": "Platform Engineer",
                "employer": "Northstar",
                "is_current": True,
                "start_date": "",
            }
        ],
        "skills": [
            {
                "name": "Payload proficiency",
                "proficiency": ATTRIBUTE_PAYLOAD,
            },
            {"name": "Overflow proficiency", "proficiency": 999},
            {"name": "Negative proficiency", "proficiency": -20},
        ],
        "achievements": [],
        "goals": [],
        "motivators": [],
        "work_style": [],
        "education": [
            {
                "degree": "BSc",
                "institution": "Safety University",
                "year": HTML_PAYLOAD,
            }
        ],
        "certifications": [
            {
                "name": "Safety Certification",
                "issuer": "Safety Board",
                "year": ATTRIBUTE_PAYLOAD,
            }
        ],
        "proof_of_work": [
            {"title": "Payload stars", "stars": HTML_PAYLOAD},
            {"title": "Overflow stars", "stars": 2_000_000_000},
        ],
    }


def _career_intelligence() -> dict[str, object]:
    return {
        "career_map": {
            "trajectory": [
                {
                    "role": "Payload readiness",
                    "timeline": "Next",
                    "readiness": HTML_PAYLOAD,
                },
                {
                    "role": "Overflow readiness",
                    "timeline": "Later",
                    "readiness": 999,
                },
            ]
        },
        "alternate_paths": {
            "paths": [
                {"role": "Payload match", "match": ATTRIBUTE_PAYLOAD},
                {"role": "Overflow match", "match": 999},
            ]
        },
        "salary_intelligence": None,
    }


def _install_deployed_routes(
    page,
    *,
    brain_profile: dict[str, object] | None = None,
    graph_profile: dict[str, object] | None = None,
    profile_status: int = 200,
) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    resolved_brain = brain_profile or {
        "person_id": PERSON_ID,
        "summary": None,
        "profile": None,
    }
    resolved_graph = graph_profile or {"person_id": PERSON_ID}

    def route_app(route):
        request = route.request
        path = unquote(urlparse(request.url).path)
        calls.append((request.method, path))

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
        if path == "/api/brain/auth/me":
            route.fulfill(json=_session_payload())
            return
        if path == f"/api/brain/brain/profile/{PERSON_ID}":
            route.fulfill(status=profile_status, json=resolved_brain)
            return
        if path == "/api/brain/candidate/career-intelligence":
            route.fulfill(json=_career_intelligence())
            return
        if path == f"/api/brain/candidate/archetype/{PERSON_ID}":
            route.fulfill(json={"archetype": "Builder", "description": "Safe"})
            return
        if path in {
            f"/api/career-dna/career-dna/{PERSON_ID}",
            f"/api/career-dna/career-dna/profile/{PERSON_ID}",
        }:
            route.fulfill(json=resolved_graph)
            return
        if path.startswith("/api/"):
            route.fulfill(json={})
            return

        target = UI_DIR / path.lstrip("/")
        if target.is_file():
            content_type = mimetypes.guess_type(target.name)[0]
            route.fulfill(
                body=target.read_bytes(),
                content_type=content_type or "application/octet-stream",
            )
            return
        route.fulfill(status=404, body="not found", content_type="text/plain")

    page.route("https://**/*", lambda route: route.abort())
    page.route(f"{APP_ORIGIN}/**", route_app)
    return calls


def _new_page(browser):
    page = browser.new_page(viewport={"width": 1280, "height": 900})
    page.add_init_script(
        """
        window.__storedXssExecuted = 0;
        window.google = {accounts:{id:{
          initialize() {},
          renderButton() {},
          disableAutoSelect() {}
        }}};
        """
    )
    return page


def _wait_for_product_render(page, page_name: str) -> None:
    if page_name == "profile.html":
        page.wait_for_function(
            "document.querySelector('#p-name')?.textContent === 'Safe Person'"
        )
    elif page_name == "analytics.html":
        page.get_by_role(
            "heading", name="Career Intelligence Report", exact=True
        ).wait_for()
    else:
        page.locator("#resume-paper .rname").filter(
            has_text="Safe Person"
        ).wait_for()


@pytest.mark.parametrize(
    "page_name",
    ["profile.html", "analytics.html", "resume.html"],
)
def test_product_pages_neutralize_persisted_numeric_xss(page_name: str):
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        _install_deployed_routes(
            page,
            brain_profile=_brain_profile(HTML_PAYLOAD),
            graph_profile=_graph_profile(HTML_PAYLOAD),
        )

        page.goto(
            f"{APP_ORIGIN}/product/{page_name}",
            wait_until="domcontentloaded",
        )
        _wait_for_product_render(page, page_name)
        page.wait_for_timeout(100)

        assert page.locator("[data-xss-probe]").count() == 0
        assert page.evaluate("window.__storedXssExecuted") == 0
        assert page_errors == []

        rendered_widths = page.locator(".bar i").evaluate_all(
            "elements => elements.map(el => parseFloat(el.style.width))"
            ".filter(Number.isFinite)"
        )
        assert all(0 <= width <= 100 for width in rendered_widths)

        if page_name == "profile.html":
            assert page.locator("#m-completeness").inner_text() == "0%"
            assert page.locator("#p-exp").inner_text() == "—"
            skills = page.locator("#skills-list").inner_text()
            assert "Payload proficiency\n50%" in skills
            assert "Overflow proficiency\n100%" in skills
            assert "Negative proficiency\n0%" in skills
            assert HTML_PAYLOAD in page.locator("#edu-content").inner_text()
            assert ATTRIBUTE_PAYLOAD in page.locator("#cert-content").inner_text()
            proof = page.locator("#proof-content").inner_text()
            assert "Payload stars" in proof
            assert "Overflow stars" in proof
            assert "⭐ 1000000000" in proof
        elif page_name == "analytics.html":
            report = page.locator("#analytics-main").inner_text()
            assert "Profile Completeness\n70%" in report
            assert "Payload proficiency\n50%" in report
            assert "Overflow proficiency\n100%" in report
            assert "100% Readiness" in report
            assert "100% Match" in report
            assert HTML_PAYLOAD not in report
            assert ATTRIBUTE_PAYLOAD not in report
        else:
            assert page.locator("#s-completeness").inner_text() == "75/100"
            assert HTML_PAYLOAD in page.locator("#resume-paper").inner_text()

        browser.close()


@pytest.mark.parametrize(
    ("page_name", "expected_selector", "expected_text"),
    [
        ("profile.html", "#m-completeness", "100%"),
        ("analytics.html", ".scorebox", "Profile Completeness\n100%"),
        ("resume.html", "#s-completeness", "100/100"),
    ],
)
def test_product_pages_clamp_oversized_numbers(
    page_name: str,
    expected_selector: str,
    expected_text: str,
):
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        _install_deployed_routes(
            page,
            brain_profile=_brain_profile(999),
            graph_profile=_graph_profile(999),
        )

        page.goto(
            f"{APP_ORIGIN}/product/{page_name}",
            wait_until="domcontentloaded",
        )
        _wait_for_product_render(page, page_name)

        assert expected_text in page.locator(expected_selector).inner_text()
        assert "1000%" not in page.locator("body").inner_text()
        assert all(
            0 <= width <= 100
            for width in page.locator(".bar i").evaluate_all(
                "elements => elements.map(el => parseFloat(el.style.width))"
                ".filter(Number.isFinite)"
            )
        )
        if page_name in {"profile.html", "analytics.html"}:
            assert "80 years" in page.locator("body").inner_text()
            assert "999 years" not in page.locator("body").inner_text()

        browser.close()


def test_signup_profile_lookup_failure_shows_retry_without_starting_onboarding():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        calls = _install_deployed_routes(page, profile_status=503)

        page.goto(
            f"{APP_ORIGIN}/product/signup.html",
            wait_until="domcontentloaded",
        )
        page.locator("#profile-retry").wait_for(state="visible")

        assert page.locator("#page-signup").is_visible()
        assert page.locator("#page-resume").is_hidden()
        assert "We could not load your profile" in page.locator(
            "#signin-error"
        ).inner_text()
        assert calls.count(("GET", f"/api/brain/brain/profile/{PERSON_ID}")) == 1
        assert not any("/ingest/" in path for _, path in calls)

        browser.close()


def test_new_signup_preserves_safe_return_target_until_onboarding_finishes():
    sync_api = _require_browser_tests()
    target = "/product/roadmap.html?status=archived#plan-7"

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        _install_deployed_routes(page)

        page.goto(
            f"{APP_ORIGIN}/product/signup.html?return_to={quote(target, safe='')}",
            wait_until="domcontentloaded",
        )
        page.locator("#page-resume").wait_for(state="visible")

        assert page.url.startswith(f"{APP_ORIGIN}/product/signup.html")
        assert page.locator("#page-signup").is_hidden()
        assert page.evaluate(
            "sessionStorage.getItem('starity_post_onboarding_return')"
        ) == target

        browser.close()


def test_existing_signup_honors_safe_return_target():
    sync_api = _require_browser_tests()
    target = "/product/analytics.html?view=strengths#skills"

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        _install_deployed_routes(
            page,
            brain_profile=_brain_profile(5),
            graph_profile=_graph_profile(80),
        )

        page.goto(
            f"{APP_ORIGIN}/product/signup.html?return_to={quote(target, safe='')}",
            wait_until="domcontentloaded",
        )
        page.wait_for_url(f"{APP_ORIGIN}{target}")

        assert page.url == f"{APP_ORIGIN}{target}"
        assert page.locator("#page-resume").count() == 0

        browser.close()
