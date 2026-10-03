from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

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
    active_discovery: dict[str, object] | None = None,
    session: dict[str, object] | None = None,
    session_status: int = 200,
    password_login: dict[str, object] | None = None,
    password_login_status: int = 200,
    password_signup: dict[str, object] | None = None,
    posted: dict[str, dict[str, object]] | None = None,
) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []
    # Like the real server: signed out until a sign-in is posted, signed in
    # from then on, so the page a sign-in lands on can load its session.
    state = {"signed_in": session_status == 200}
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
            if not state["signed_in"]:
                route.fulfill(status=401, json={"detail": "Authentication is required."})
                return
            route.fulfill(json=session or _session_payload())
            return
        if path in {"/api/brain/auth/login", "/api/brain/auth/signup"}:
            if posted is not None:
                posted[path] = json.loads(request.post_data or "{}")
            if path.endswith("/login"):
                body = password_login or _session_payload()
                status = password_login_status
            else:
                body = password_signup or {**_session_payload(), "profile_exists": False}
                status = 200
            if status == 200:
                state["signed_in"] = True
            route.fulfill(
                status=status,
                headers={
                    "Set-Cookie": (
                        "browser_session=signed-session; Path=/; "
                        "HttpOnly; SameSite=Lax"
                    ),
                },
                json=body,
            )
            return
        if path == f"/api/brain/brain/profile/{PERSON_ID}":
            route.fulfill(status=profile_status, json=resolved_brain)
            return
        if path == f"/api/career-dna/career-dna/discovery/active/{PERSON_ID}":
            route.fulfill(json=active_discovery or {"active": False})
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


def test_feedback_submission_opens_an_encoded_local_mail_draft():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        calls = _install_deployed_routes(page)
        page.add_init_script(
            """
            window.__feedbackMailto = '';
            document.addEventListener('click', function(event) {
              var link = event.target && event.target.closest
                ? event.target.closest('#feedback-mailto')
                : null;
              if (!link) return;
              event.preventDefault();
              window.__feedbackMailto = link.getAttribute('href') || '';
            }, true);
            """
        )
        page.goto(
            f"{APP_ORIGIN}/product/feedback.html",
            wait_until="domcontentloaded",
        )
        submit = page.get_by_role("button", name="Open email draft")
        submit.wait_for()
        page.wait_for_function(
            "!document.querySelector('#feedback-submit').disabled"
        )

        page.get_by_label("Subject").fill("Career DNA onboarding")
        page.get_by_label("Feedback", exact=True).fill(
            "Please keep the approved resume upload step visible before chat."
        )
        submit.click()
        page.get_by_text(
            "Your email draft is opening. Send it from your email app to share your feedback.",
            exact=True,
        ).wait_for()

        mailto = urlparse(page.evaluate("window.__feedbackMailto"))
        assert mailto.scheme == "mailto"
        assert mailto.path == "hello@starity.co"
        assert parse_qs(mailto.query) == {
            "subject": ["Career DNA onboarding"],
            "body": [
                "Please keep the approved resume upload step visible before chat."
            ],
        }
        assert not any(
            method == "POST" and path == "/api/brain/feedback"
            for method, path in calls
        )
        assert page_errors == []

        browser.close()


def test_analytics_uses_canonical_profile_and_ignores_production_cache():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        cached_profile = json.dumps({
            "person_id": PERSON_ID,
            "summary": "PRIVATE LOCAL CAREER SUMMARY",
            "work_setup": "PRIVATE LOCAL WORK SETUP",
        })
        page.add_init_script(
            "localStorage.setItem('starity_career_dna', "
            + json.dumps(cached_profile)
            + ");"
        )
        calls = _install_deployed_routes(
            page,
            brain_profile=_brain_profile(7),
            graph_profile=_graph_profile(72),
        )
        captured: dict[str, object] = {}

        def route_intelligence(route):
            captured["payload"] = json.loads(route.request.post_data or "{}")
            route.fulfill(json=_career_intelligence())

        page.route(
            f"{APP_ORIGIN}/api/brain/candidate/career-intelligence",
            route_intelligence,
        )
        page.goto(
            f"{APP_ORIGIN}/product/analytics.html",
            wait_until="domcontentloaded",
        )
        _wait_for_product_render(page, "analytics.html")

        report = page.locator("#analytics-main").inner_text()
        assert "PRIVATE LOCAL CAREER SUMMARY" not in report
        assert "PRIVATE LOCAL WORK SETUP" not in report
        assert captured["payload"]["career_dna_summary"] == ""
        assert (
            "GET",
            f"/api/career-dna/career-dna/profile/{PERSON_ID}",
        ) in calls
        assert (
            "GET",
            f"/api/career-dna/career-dna/{PERSON_ID}",
        ) not in calls

        browser.close()


def test_profile_uses_canonical_records_and_ignores_production_cache():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        cached_profile = json.dumps({
            "person_id": PERSON_ID,
            "name": "PRIVATE CACHED NAME",
            "career_stage": "PRIVATE CACHED STAGE",
            "work_setup": "PRIVATE CACHED WORK SETUP",
        })
        page.add_init_script(
            "localStorage.setItem('starity_career_dna', "
            + json.dumps(cached_profile)
            + ");"
        )
        _install_deployed_routes(
            page,
            brain_profile=_brain_profile(7),
            graph_profile=_graph_profile(72),
        )

        page.goto(
            f"{APP_ORIGIN}/product/profile.html",
            wait_until="domcontentloaded",
        )
        _wait_for_product_render(page, "profile.html")

        rendered = page.locator("body").inner_text()
        assert "PRIVATE CACHED NAME" not in rendered
        assert "PRIVATE CACHED STAGE" not in rendered
        assert "PRIVATE CACHED WORK SETUP" not in rendered
        assert page.locator("#p-name").inner_text() == "Safe Person"
        assert page.locator("#f-stage").inner_text() == "Experienced professional"

        browser.close()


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
            assert page.locator("#s-completeness").inner_text() == "—"
            assert page.locator("#s-pct").inner_text() == "Unavailable"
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


def test_active_discovery_waits_on_resume_step_for_an_explicit_choice():
    sync_api = _require_browser_tests()
    active_session = {
        "session_id": "unfinished-discovery-session",
        "status": "active",
        "turn": 2,
        "messages": [
            {
                "role": "assistant",
                "content": "Tell me what you want to explore next.",
            }
        ],
        "completed_request_ids": [],
    }

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        calls = _install_deployed_routes(
            page,
            session_status=401,
            password_login={**_session_payload(), "profile_exists": True},
            brain_profile=_brain_profile(5),
            active_discovery={"active": True, "session": active_session},
        )

        _sign_in_with_password(
            page,
            email="safe@example.test",
            password="correct horse battery",
        )
        page.locator("#resume-recovery-section").wait_for(state="visible")

        assert page.locator("#page-resume").is_visible()
        assert page.locator("#page-welcome").is_hidden()
        assert page.locator("#page-analysis").is_hidden()
        assert page.locator("#upload-section").is_hidden()
        assert page.locator("#resume-existing-continue").is_visible()
        assert page.locator("#resume-reupload").is_visible()
        assert page.locator("#phase2").is_hidden()

        page.locator("#resume-reupload").click()
        assert page.locator("#upload-section").is_visible()
        assert page.locator("#resume-recovery-section").is_hidden()
        assert page.locator("#dropzone").is_visible()
        assert page.locator("#resume-continue").is_disabled()
        assert page.locator("#page-analysis").is_hidden()

        page.reload(wait_until="domcontentloaded")
        page.locator("#resume-recovery-section").wait_for(state="visible")
        page.locator("#resume-existing-continue").click()
        page.locator("#phase2").wait_for(state="visible")

        assert page.locator("#page-analysis").is_visible()
        assert "Tell me what you want to explore next." in page.locator(
            "#iv-messages"
        ).inner_text()
        assert not any(
            method == "POST" and path.endswith("/career-dna/discovery/start")
            for method, path in calls
        )
        # The profile lookup may run alongside the discovery lookup now, but
        # the unfinished discovery still wins over the saved profile.
        assert page.url.startswith(f"{APP_ORIGIN}/product/signup.html")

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


def test_resume_empty_state_reuploads_and_refreshes_current_server_profile():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        _install_deployed_routes(
            page,
            brain_profile=_brain_profile(0),
            graph_profile={"person_id": PERSON_ID},
        )
        upload_state: dict[str, object] = {
            "complete": False,
            "upload_count": 0,
            "reserve_headers": {},
            "upload_headers": {},
            "multipart": b"",
        }

        def route_graph(route):
            if upload_state["complete"]:
                route.fulfill(
                    json={
                        "person_id": PERSON_ID,
                        "current_resume_fingerprint": "current-resume-fingerprint",
                        "completeness_pct": 42,
                        "roles": [{
                            "id": "role-current",
                            "title": "Staff Platform Engineer",
                            "employer": "Northstar",
                            "is_current": True,
                            "start_date": "2025",
                        }],
                        "skills": [{"name": "Distributed Systems"}],
                        "achievements": [],
                        "education": [],
                        "certifications": [],
                        "proof_of_work": [],
                    }
                )
            else:
                route.fulfill(
                    json={
                        "person_id": PERSON_ID,
                        "roles": [],
                        "skills": [],
                        "achievements": [],
                        "education": [],
                        "certifications": [],
                    }
                )

        def route_reserve(route):
            upload_state["reserve_headers"] = route.request.all_headers()
            route.fulfill(
                json={
                    "person_id": PERSON_ID,
                    "upload_order": 12,
                    "identity_epoch": 4,
                }
            )

        def route_upload(route):
            upload_state["upload_headers"] = route.request.all_headers()
            upload_state["multipart"] = route.request.post_data_buffer or b""
            upload_state["complete"] = True
            upload_state["upload_count"] += 1
            route.fulfill(
                json={
                    "status": (
                        "ok" if upload_state["upload_count"] == 1 else "partial"
                    ),
                    "person_id": PERSON_ID,
                    "filename": "replacement.txt",
                    "memory_sync": {
                        "status": "failed",
                        "retryable": True,
                    },
                }
            )

        page.route(
            f"{APP_ORIGIN}/api/career-dna/career-dna/profile/{PERSON_ID}",
            route_graph,
        )
        page.route(
            f"{APP_ORIGIN}/api/career-dna/career-dna/ingest/resume/reserve",
            route_reserve,
        )
        page.route(
            f"{APP_ORIGIN}/api/career-dna/career-dna/ingest/resume/upload",
            route_upload,
        )
        page.goto(
            f"{APP_ORIGIN}/product/resume.html",
            wait_until="domcontentloaded",
        )
        page.get_by_role(
            "heading", name="No resume uploaded yet"
        ).wait_for()
        toolbar_upload = page.locator("#btn-upload-resume")
        assert toolbar_upload.is_visible()
        assert toolbar_upload.get_attribute("aria-label") == "Upload Resume"

        page.locator("#resume-file").set_input_files({
            "name": "replacement.txt",
            "mimeType": "text/plain",
            "buffer": (
                b"Safe Person\nPlatform Engineer\n"
                + b"Built reliable distributed systems for customers. " * 5
            ),
        })
        page.locator(".job .r").filter(
            has_text="Staff Platform Engineer"
        ).wait_for()
        reupload_button = page.locator("#btn-upload-resume")
        assert reupload_button.is_visible()
        assert reupload_button.get_attribute("aria-label") == (
            "Re-upload Resume"
        )
        assert reupload_button.evaluate(
            "button => button.previousElementSibling.id"
        ) == "btn-view-original"
        original_button = page.locator("#btn-view-original")
        assert original_button.get_attribute("aria-label") == (
            "View the resume you uploaded"
        )
        assert original_button.evaluate(
            "button => button.previousElementSibling.id"
        ) == "btn-optimize"

        reserve_headers = upload_state["reserve_headers"]
        upload_headers = upload_state["upload_headers"]
        multipart = upload_state["multipart"]
        assert reserve_headers["x-csrf-token"] == _session_payload()["csrf_token"]
        assert upload_headers["x-csrf-token"] == _session_payload()["csrf_token"]
        assert "multipart/form-data" in upload_headers["content-type"]
        assert PERSON_ID.encode() in multipart
        assert b"replacement.txt" in multipart
        assert b'name="upload_order"\r\n\r\n12' in multipart
        assert b'name="identity_epoch"\r\n\r\n4' in multipart
        assert b'name="retry"\r\n\r\ntrue' in multipart
        assert "current resume" in page.locator("#save-status").inner_text()
        assert "processed successfully" in page.locator(
            "#page-message"
        ).inner_text()

        page.locator("#resume-file").set_input_files({
            "name": "replacement.txt",
            "mimeType": "text/plain",
            "buffer": (
                b"Safe Person\nPlatform Engineer\n"
                + b"Built reliable distributed systems for customers. " * 5
            ),
        })
        page.get_by_text(
            "semantic-memory synchronization did not finish",
            exact=False,
        ).wait_for()
        assert page.locator("#page-message").get_attribute("class") == (
            "notice error"
        )
        assert upload_state["upload_count"] == 2
        assert page_errors == []

        browser.close()


def test_resume_pdf_and_ai_finalize_are_working_grounded_actions():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        brain_profile = _brain_profile(7)
        brain_profile["summary"] = (
            "Current salary 90 LPA; risk tolerance high; targeting Staff Engineer."
        )
        brain_profile["profile"]["identity"]["summary"] = (
            "Motivated by growth; salary floor 95 LPA."
        )
        brain_profile["profile"]["career_history"] = [{
            "title": "Platform Engineer",
            "company": "Northstar",
            "responsibilities": ["Stale Postgres responsibility"],
        }]
        graph_profile = _graph_profile(76)
        graph_profile["current_resume_fingerprint"] = "resume-current"
        graph_profile["roles"][0].update({
            "id": "role-current",
            "title_raw": "Platform Eng. (source title)",
            "employer_raw": "Northstar Pvt. Ltd.",
            "source": "resume",
        })
        graph_profile["achievements"] = [
            {
                "role_id": "role-current",
                "description": "Reduced request latency.",
                "metric": "38%",
                "context": "API rollout",
                "source": "resume",
            },
            {
                "description": "Won the engineering excellence award.",
                "source": "resume",
            },
        ]
        graph_profile["additional_evidence"] = [
            {
                "category": "summary",
                "text": "Source-backed summary from the uploaded resume.",
                "source": "resume",
            },
            {
                "category": "project",
                "text": "Open-source accessibility project",
                "source": "resume",
            },
            {
                "category": "discovery_user_answer",
                "text": "Private coaching answer: salary floor 95 LPA.",
                "source": "discovery_chat",
            },
            {
                "category": "onboarding_answers",
                "text": "Private onboarding answer: risk tolerance is high.",
                "source": "discovery_onboarding",
            },
        ]
        _install_deployed_routes(
            page,
            brain_profile=brain_profile,
            graph_profile=graph_profile,
        )
        captured: dict[str, object] = {}

        def route_optimize(route):
            captured["payload"] = json.loads(route.request.post_data or "{}")
            captured["headers"] = route.request.all_headers()
            route.fulfill(
                json={
                    "person_id": PERSON_ID,
                    "job_title": "Staff Engineer",
                    "ats_score": {
                        "score": 78,
                        "grade": "B",
                        "percentile": "Top 1% of applicants",
                        "missing_keywords": [HTML_PAYLOAD],
                        "critical_fixes": [{
                            "issue": "Impact is not quantified",
                            "fix": "Add a verified delivery metric",
                            "impact": "high",
                        }],
                        "resume_bullets_to_improve": [],
                    },
                    "bullet_improvements": {
                        "bullets": [{
                            "original": "Built an internal tool.",
                            "improved": "Built an internal tool with 900% impact.",
                            "missing_info": "A source-backed impact metric",
                            "confidence": 0.4,
                        }]
                    },
                    "achievement_verification": {
                        "verifications": [{
                            "claim": "Built an internal tool with 900% impact.",
                            "status": "UNVERIFIED",
                            "evidence": "No external evidence was supplied.",
                            "action": "Confirm the metric from a source.",
                        }]
                    },
                }
            )

        page.route(
            f"{APP_ORIGIN}/api/brain/candidate/resume/optimize",
            route_optimize,
        )
        page.goto(
            f"{APP_ORIGIN}/product/resume.html",
            wait_until="domcontentloaded",
        )
        _wait_for_product_render(page, "resume.html")
        resume_body = page.locator("#resume-paper").inner_text()
        assert "Current salary 90 LPA" not in resume_body
        assert "Motivated by growth" not in resume_body
        assert page.locator("#resume-paper .sec-title").filter(
            has_text="Professional Summary"
        ).count() == 1
        assert page.locator("#resume-paper .body").filter(
            has_text="Source-backed summary from the uploaded resume."
        ).count() == 1
        assert "Platform Eng. (source title)" in resume_body
        assert "Northstar Pvt. Ltd." in resume_body
        assert "Stale Postgres responsibility" not in resume_body
        assert "Metric: 38%" in resume_body
        assert "Won the engineering excellence award" in resume_body
        assert "Open-source accessibility project" in resume_body
        assert "Private coaching answer" not in resume_body
        assert "Private onboarding answer" not in resume_body
        assert "Safety Board" in resume_body
        assert page.locator("#completeness-label").inner_text() == (
            "Career DNA completeness"
        )

        page.evaluate(
            "window.__printCalled = 0; "
            "window.print = () => { window.__printCalled += 1; }; void 0;"
        )
        page.get_by_role("button", name="Print or save as PDF").click()
        assert page.evaluate("window.__printCalled") == 1

        page.get_by_role("button", name="AI Finalize").click()
        page.locator("#optimize-dialog").wait_for(state="visible")
        assert captured == {}
        assert page.locator("#optimize-role").input_value() == "Staff Engineer"
        job_description = (
            "Lead platform architecture and distributed systems. "
            "Measure reliability, delivery impact, and technical leadership."
        )
        page.locator("#optimize-jd").fill(job_description)
        page.get_by_role("button", name="Analyze Resume").click()
        page.locator("#ai-review").wait_for(state="visible")

        payload = captured["payload"]
        headers = captured["headers"]
        assert payload["person_id"] == PERSON_ID
        assert payload["job_title"] == "Staff Engineer"
        assert payload["job_description"] == job_description
        assert "Safe Person" in payload["resume_text"]
        assert "Open-source accessibility project" in payload["resume_text"]
        assert "Private coaching answer" not in payload["resume_text"]
        assert "Private onboarding answer" not in payload["resume_text"]
        assert payload["career_dna_summary"] is None
        assert headers["x-csrf-token"] == _session_payload()["csrf_token"]
        assert page.locator("#s-ats").inner_text() == "78/100"
        assert "Impact is not quantified" in page.locator(
            "#ai-review"
        ).inner_text()
        assert "Built an internal tool with 900% impact" in page.locator(
            "#ai-review"
        ).inner_text()
        assert "Missing source information" in page.locator(
            "#ai-review"
        ).inner_text()
        assert "UNVERIFIED" in page.locator("#ai-review").inner_text()
        assert "Top 1% of applicants" not in page.locator(
            "#ai-review"
        ).inner_text()
        assert page.get_by_role("button", name="Apply to preview").count() == 0
        assert HTML_PAYLOAD in page.locator("#ai-review").inner_text()
        assert page.locator("#ai-review [data-xss-probe]").count() == 0
        assert page.evaluate("window.__storedXssExecuted") == 0
        assert page_errors == []

        browser.close()


def _sign_in_with_password(page, *, email: str, password: str, mode: str = "signin"):
    page.goto(
        f"{APP_ORIGIN}/product/signup.html?mode={mode}",
        wait_until="domcontentloaded",
    )
    page.locator("#password-form").wait_for(state="visible")
    if mode == "signup":
        page.locator("#signup-name").fill("Safe Person")
    page.locator("#signup-email").fill(email)
    page.locator("#signup-password").fill(password)
    page.locator("#password-submit").click()


def test_password_sign_in_opens_the_saved_profile_without_a_profile_lookup():
    """The sign-in response says a profile exists, so the page goes straight
    there: one discovery lookup, no profile lookup, no idle pause."""
    sync_api = _require_browser_tests()
    posted: dict[str, dict[str, object]] = {}

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        calls = _install_deployed_routes(
            page,
            session_status=401,
            password_login={**_session_payload(), "profile_exists": True},
            brain_profile=_brain_profile(5),
            graph_profile=_graph_profile(80),
            posted=posted,
        )

        _sign_in_with_password(page, email="safe@example.test", password="correct horse battery")
        page.wait_for_url(f"{APP_ORIGIN}/product/profile.html")

        login = posted["/api/brain/auth/login"]
        assert login["email"] == "safe@example.test"
        assert login["password"] == "correct horse battery"
        assert login["csrf_token"].startswith("login-csrf-")
        assert "name" not in login
        assert calls.count(("POST", "/api/brain/auth/login")) == 1
        assert calls.count(
            ("GET", f"/api/career-dna/career-dna/discovery/active/{PERSON_ID}")
        ) == 1
        assert ("GET", f"/api/brain/brain/profile/{PERSON_ID}") not in calls
        assert page.evaluate("localStorage.getItem('starity_person_id')") == PERSON_ID
        stored_user = json.loads(page.evaluate("localStorage.getItem('starity_user')"))
        assert stored_user["email"] == "safe@example.test"
        assert "password" not in json.dumps(stored_user)

        browser.close()


def test_password_sign_up_shows_preparation_before_the_resume_step():
    sync_api = _require_browser_tests()
    posted: dict[str, dict[str, object]] = {}

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        calls = _install_deployed_routes(page, session_status=401, posted=posted)

        _sign_in_with_password(
            page, email="new@example.test", password="a long enough passphrase", mode="signup"
        )
        page.locator("#page-welcome").wait_for(state="visible")

        signup = posted["/api/brain/auth/signup"]
        assert signup["name"] == "Safe Person"
        assert signup["email"] == "new@example.test"
        assert calls.count(("POST", "/api/brain/auth/signup")) == 1
        assert ("GET", f"/api/brain/brain/profile/{PERSON_ID}") not in calls
        assert page.locator("#page-signup").is_hidden()
        assert page.locator("#page-resume").is_hidden()
        assert page.locator("#welcome-title").inner_text() == (
            "Thank you for taking the first step toward advancing your career."
        )
        assert page.locator("#welcome-title").evaluate(
            "element => document.activeElement === element"
        )
        assert page.evaluate("document.getElementById('signup-password').value") == ""

        page.locator("#welcome-continue").click()
        page.locator("#page-resume").wait_for(state="visible")
        assert page.locator("#page-welcome").is_hidden()
        assert page.locator("#resume-title").evaluate(
            "element => document.activeElement === element"
        )

        browser.close()


def test_password_sign_in_failure_is_reported_and_the_form_stays_usable():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        calls = _install_deployed_routes(
            page,
            session_status=401,
            password_login={"detail": "Email or password is incorrect."},
            password_login_status=401,
        )

        _sign_in_with_password(page, email="safe@example.test", password="not the password")
        page.locator("#signin-error").filter(
            has_text="Email or password is incorrect."
        ).wait_for()

        assert page.locator("#page-signup").is_visible()
        assert page.locator("#password-submit").is_enabled()
        assert page.locator("#signin-status").is_hidden()
        assert not page.evaluate(
            "document.getElementById('card-signup').classList.contains('is-busy')"
        )
        assert not any(path.endswith("/discovery/active/" + PERSON_ID) for _, path in calls)
        # The password field is still filled: a typo can be corrected without
        # retyping the whole thing.
        assert page.evaluate("document.getElementById('signup-password').value") == "not the password"

        browser.close()


def test_returning_session_with_a_profile_hint_skips_the_profile_lookup():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        calls = _install_deployed_routes(
            page,
            session={**_session_payload(), "profile_exists": True},
            brain_profile=_brain_profile(5),
            graph_profile=_graph_profile(80),
        )

        page.goto(f"{APP_ORIGIN}/product/signup.html", wait_until="domcontentloaded")
        page.wait_for_url(f"{APP_ORIGIN}/product/profile.html")

        assert ("GET", f"/api/brain/brain/profile/{PERSON_ID}") not in calls
        assert calls.count(
            ("GET", f"/api/career-dna/career-dna/discovery/active/{PERSON_ID}")
        ) == 1

        browser.close()


# -- The timeline is a list of positions, not of graph rows -------------------


def _engagement_graph() -> dict[str, object]:
    """Two employers, five Role rows, one position each.

    The graph keeps every entry a resume lists under its work heading - a
    resume that lists the projects delivered at a firm produces one row per
    project. Rendered one row each, that read as five jobs. Two of these rows
    predate entry_kind and carry none, so the dates decide for them; the
    labelled project with no employer must still be listed, on its own.
    """
    return {
        "person_id": PERSON_ID,
        "career_stage": "Experienced professional",
        "completeness_pct": 60,
        "roles": [
            {"title": "Principal Engineer", "employer": "Applied AI Consulting",
             "start_date_raw": "2020-01", "is_current": True, "sequence": 1},
            {"title": "Software Engineer", "employer": "Hitachi Vantara",
             "start_date_raw": "2018-01", "end_date_raw": "2020-01", "sequence": 2},
            # The user's own rows: same employer, same years, no label.
            {"title": "Scrum Master AI Agent", "employer": "Applied AI Consulting",
             "start_date_raw": "2020-01", "is_current": True, "sequence": 3},
            {"title": "Offer Fulfillment Automation Agents - Banking Domain",
             "employer": "Applied AI Consulting", "start_date_raw": "2020-01",
             "is_current": True, "entry_kind": "project", "sequence": 4},
            {"title": "QualityX aiTest - AI-Powered QA Platform",
             "entry_kind": "project", "sequence": 5},
        ],
        "skills": [], "achievements": [], "goals": [], "motivators": [],
        "work_style": [], "education": [], "certifications": [],
        "proof_of_work": [],
    }


def test_profile_timeline_lists_positions_and_nests_the_projects_under_them():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        _install_deployed_routes(
            page,
            brain_profile=_brain_profile(7),
            graph_profile=_engagement_graph(),
        )

        page.goto(
            f"{APP_ORIGIN}/product/profile.html",
            wait_until="domcontentloaded",
        )
        _wait_for_product_render(page, "profile.html")

        rows = page.locator("#timeline-content .t")
        leads = [
            rows.nth(index).locator(".role").first.inner_text()
            for index in range(rows.count())
        ]
        # Two positions, most recent first, then the project with nowhere to
        # nest - never a row per graph entry.
        assert leads == [
            "Applied AI Consulting", "Hitachi Vantara",
            "QualityX aiTest - AI-Powered QA Platform",
        ]
        # The two projects delivered at the current employer sit under it.
        chips = page.locator("#timeline-content [data-engagements] .chip")
        assert chips.all_inner_texts() == [
            "Scrum Master AI Agent",
            "Offer Fulfillment Automation Agents - Banking Domain",
        ]
        assert page.locator("#timeline-projects").count() == 1
        # The metric beside it counts positions too.
        assert page.locator("#m-roles").inner_text() == "2"
        # And every entry the graph holds is still on the page.
        rendered = page.locator("#timeline-content").inner_text()
        for title in (
            "Principal Engineer", "Software Engineer", "Scrum Master AI Agent",
            "Offer Fulfillment Automation Agents - Banking Domain",
            "QualityX aiTest - AI-Powered QA Platform",
        ):
            assert title in rendered, title

        browser.close()


def test_resume_separates_positions_from_projects_without_dropping_evidence():
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        _install_deployed_routes(
            page,
            brain_profile=_brain_profile(7),
            graph_profile=_engagement_graph(),
        )
        captured: dict[str, object] = {}

        def route_optimize(route):
            captured["payload"] = json.loads(route.request.post_data or "{}")
            route.fulfill(json={})

        page.route(
            f"{APP_ORIGIN}/api/brain/candidate/resume/optimize",
            route_optimize,
        )

        page.goto(
            f"{APP_ORIGIN}/product/resume.html",
            wait_until="domcontentloaded",
        )
        _wait_for_product_render(page, "resume.html")

        result = page.evaluate(
            """
            () => {
              const sections = Array.from(
                document.querySelectorAll('#resume-paper section.sec')
              );
              const named = name => sections.find(section =>
                section.querySelector('.sec-title')?.textContent.trim() === name
              );
              const work = named('Work Experience');
              const projects = named('Projects & Engagements');
              return {
                header: document.querySelector('#resume-paper .rrole')?.textContent || '',
                roleCount: document.getElementById('r-roles')?.textContent || '',
                workJobs: work?.querySelectorAll('.job').length || 0,
                workText: work?.innerText || '',
                projectJobs: projects?.querySelectorAll('.job').length || 0,
                projectText: projects?.innerText || ''
              };
            }
            """
        )

        assert result["header"] == "Principal Engineer"
        assert result["roleCount"] == "2"
        assert result["workJobs"] == 2
        assert "Scrum Master AI Agent" not in result["workText"]
        assert "Offer Fulfillment Automation Agents" not in result["workText"]
        assert result["projectJobs"] == 3
        assert "Scrum Master AI Agent" in result["projectText"]
        assert "Offer Fulfillment Automation Agents" in result["projectText"]
        assert "QualityX aiTest" in result["projectText"]

        page.get_by_role("button", name="AI Finalize").click()
        page.locator("#optimize-jd").fill(
            "Lead a platform organization and ship reliable AI products."
        )
        page.get_by_role("button", name="Analyze Resume").click()
        page.locator("#optimize-dialog").wait_for(state="hidden")

        optimization_text = captured["payload"]["resume_text"]
        assert "WORK EXPERIENCE" in optimization_text
        assert "PROJECTS & ENGAGEMENTS" in optimization_text
        assert "Principal Engineer" in optimization_text
        assert "Scrum Master AI Agent" in optimization_text
        assert "Offer Fulfillment Automation Agents" in optimization_text
        assert "QualityX aiTest" in optimization_text

        browser.close()


# -- A withheld section on the resume page names its price ----------------------


def test_resume_page_puts_the_upgrade_pill_beside_a_withheld_section():
    """The profile blurs a locked card behind "Available on Starter - Upgrade".
    The resume page explains a withheld section in its own words instead, and
    used to stop there: a free user read that skills were "not on your plan"
    with nothing to tap. The same pill now stands beside the explanation."""
    sync_api = _require_browser_tests()

    graph = _graph_profile(60)
    graph["skills"] = []
    graph["proof_of_work"] = []
    graph["withheld_features"] = ["skills_intelligence", "evidence_vault"]

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        _install_deployed_routes(
            page, brain_profile=_brain_profile(7), graph_profile=graph,
        )

        page.goto(
            f"{APP_ORIGIN}/product/resume.html",
            wait_until="domcontentloaded",
        )
        _wait_for_product_render(page, "resume.html")

        pills = page.locator(".plan-lock-inline")
        assert pills.count() >= 2, "one pill per withheld section"
        texts = pills.all_inner_texts()
        assert all("Upgrade" in text for text in texts), texts
        # The explanation is still there, in the page's own words.
        body = page.locator("body").inner_text()
        assert "Skills are not on your plan" in body
        assert "Career Evidence Vault is not on your plan" in body
        # The link goes to the plans page, not nowhere.
        assert page.locator(".plan-lock-inline .plan-lock-cta").first.get_attribute("href") == "pricing.html"

        browser.close()


# -- An accepted upload is followed to the end ------------------------------------


def test_resume_upload_polls_the_accepted_job_until_it_finishes():
    """Production answers 202 and the page has to wait; the other upload test
    covers only the synchronous "ok" branch. The poll must be bound to this
    upload's reservation, and one "processing" after another must not be read
    as failure."""
    sync_api = _require_browser_tests()

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = _new_page(browser)
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        _install_deployed_routes(
            page,
            brain_profile=_brain_profile(0),
            graph_profile={"person_id": PERSON_ID},
        )
        state: dict[str, object] = {"accepted": False, "polls": [], "done": False}
        poll_path = (
            f"/career-dna/ingest/resume/status/{PERSON_ID}?upload_order=12&identity_epoch=4"
        )

        def route_graph(route):
            roles = [{
                "id": "role-current", "title": "Staff Platform Engineer",
                "employer": "Northstar", "is_current": True, "start_date": "2025",
            }] if state["done"] else []
            route.fulfill(json={
                "person_id": PERSON_ID, "roles": roles, "skills": [],
                "achievements": [], "education": [], "certifications": [],
            })

        def route_reserve(route):
            route.fulfill(json={"person_id": PERSON_ID, "upload_order": 12, "identity_epoch": 4})

        def route_upload(route):
            state["accepted"] = True
            route.fulfill(status=202, json={
                "status": "processing", "person_id": PERSON_ID,
                "upload_order": 12, "identity_epoch": 4, "poll": poll_path,
            })

        def route_status(route):
            if not state["accepted"]:
                route.fulfill(json={"status": "no_job", "person_id": PERSON_ID})
                return
            state["polls"].append(route.request.url)
            if len(state["polls"]) < 3:
                route.fulfill(json={"status": "processing", "person_id": PERSON_ID})
                return
            state["done"] = True
            route.fulfill(json={"status": "ok", "person_id": PERSON_ID, "filename": "cv.txt"})

        page.route(f"{APP_ORIGIN}/api/career-dna/career-dna/profile/{PERSON_ID}", route_graph)
        page.route(f"{APP_ORIGIN}/api/career-dna/career-dna/ingest/resume/reserve", route_reserve)
        page.route(f"{APP_ORIGIN}/api/career-dna/career-dna/ingest/resume/upload", route_upload)
        page.route(
            f"{APP_ORIGIN}/api/career-dna/career-dna/ingest/resume/status/{PERSON_ID}*",
            route_status,
        )
        page.goto(f"{APP_ORIGIN}/product/resume.html", wait_until="domcontentloaded")
        page.get_by_role("heading", name="No resume uploaded yet").wait_for()

        page.locator("#resume-file").set_input_files({
            "name": "cv.txt", "mimeType": "text/plain",
            "buffer": b"Safe Person\nPlatform Engineer\n" + b"Built reliable systems. " * 5,
        })
        page.locator(".job .r").filter(has_text="Staff Platform Engineer").wait_for(timeout=30000)

        assert page_errors == []
        assert len(state["polls"]) == 3
        # Bound to this upload, never to whatever job is newest.
        assert all("upload_order=12" in url and "identity_epoch=4" in url for url in state["polls"])
        assert "processed successfully" in page.locator("body").inner_text()
        assert page.locator("#btn-upload-resume").is_enabled()

        browser.close()
