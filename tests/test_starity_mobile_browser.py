from __future__ import annotations

import http.server
import json
import os
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import pytest


def _require_browser_tests():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Starity browser tests")
    return pytest.importorskip("playwright.sync_api")


@contextmanager
def _serve_ui():
    ui_dir = Path(__file__).resolve().parents[1] / "ui"

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    handler = lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(  # noqa: E731
        *args,
        directory=str(ui_dir),
        **kwargs,
    )
    with ReusableTCPServer(("127.0.0.1", 0), handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}"
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize(
    ("page_name", "sidebar_selector", "heading"),
    [
        ("coach.html", ".rail", "Starity Coach"),
        ("settings.html", ".rail", "Settings"),
        ("pricing.html", ".side", "Plans & Billing"),
        ("roadmap.html", ".side", "Roadmap & Accountability"),
    ],
)
def test_additive_pages_have_usable_mobile_layout(
    page_name: str,
    sidebar_selector: str,
    heading: str,
):
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.route("https://**/*", lambda route: route.abort())
        page.add_init_script(
            """
            window.fetch = async () => ({
              ok: true,
              status: 200,
              json: async () => ({plans: [], turns: [], configured: true})
            });
            """
        )
        page.goto(f"{base_url}/{page_name}", wait_until="domcontentloaded")

        nav = page.locator(".mobile-nav")
        first_heading = page.get_by_role("heading", name=heading, exact=True).first
        result = page.evaluate(
            """
            (sidebarSelector) => ({
              viewportWidth: window.innerWidth,
              documentWidth: document.documentElement.scrollWidth,
              bodyWidth: document.body.scrollWidth,
              sidebarDisplay: getComputedStyle(document.querySelector(
                sidebarSelector
              )).display,
              navDisplay: getComputedStyle(document.querySelector('.mobile-nav')).display
            })
            """,
            sidebar_selector,
        )
        heading_box = first_heading.bounding_box()

        assert nav.is_visible()
        # The requirement is a usable mobile nav, not one exact length: coach
        # carries a Plans entry the others do not, and pinning the count meant
        # adding one legitimate link broke this instead of the layout.
        assert nav.locator("a").count() >= 5
        assert result["sidebarDisplay"] == "none"
        assert result["navDisplay"] == "grid"
        assert result["documentWidth"] <= result["viewportWidth"]
        assert result["bodyWidth"] <= result["viewportWidth"]
        assert heading_box is not None
        assert 0 <= heading_box["x"] < 390
        assert 0 <= heading_box["y"] < 844
        assert heading_box["x"] + heading_box["width"] <= 390
        assert page_errors == []
        browser.close()


def test_canonical_dashboard_uses_authenticated_central_api_client():
    source = (
        Path(__file__).resolve().parents[1] / "ui" / "index.html"
    ).read_text(encoding="utf-8")

    assert '<script src="starity-api.js"></script>' in source
    assert "const BAPI = StarityAPI.base('brain');" in source
    assert "const DAPI = StarityAPI.base('careerDna');" in source
    assert "fetch(" not in source
    assert source.count("StarityAPI.request(") >= 30


def test_canonical_dashboard_forwards_oidc_bearer_token():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
        authorization = page.evaluate(
            """
            async () => {
              sessionStorage.setItem(
                'starity_access_token',
                'browser-oidc-token'
              );
              let captured = '';
              window.fetch = async (url, options = {}) => {
                captured = options.headers?.Authorization || '';
                return {ok: true, status: 200, json: async () => ({})};
              };
              await StarityAPI.request(BAPI + '/health');
              return captured;
            }
            """
        )
        browser.close()

    assert authorization == "Bearer browser-oidc-token"


@pytest.mark.parametrize(
    ("page_name", "required_text"),
    [
        ("roadmap.html", "Sign in to view your roadmaps"),
        ("settings.html", "Sign in to manage your settings"),
        ("pricing.html", "Sign in to manage a plan."),
    ],
)
def test_deployed_pages_never_fall_back_to_demo_identity(
    page_name: str,
    required_text: str,
):
    sync_api = _require_browser_tests()
    ui_dir = Path(__file__).resolve().parents[1] / "ui"
    api_calls: list[str] = []

    def serve_deployed_page(route):
        path = urlparse(route.request.url).path
        target = ui_dir / path.lstrip("/")
        if target.is_file():
            content_type = (
                "application/javascript"
                if target.suffix == ".js"
                else "text/html"
            )
            route.fulfill(
                body=target.read_bytes(),
                content_type=content_type,
            )
            return
        route.abort()

    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.route("https://**/*", lambda route: route.abort())
        page.route("https://app.starity.test/**", serve_deployed_page)
        page.route(
            "http://localhost:8000/**",
            lambda route: (
                api_calls.append(route.request.url),
                route.fulfill(json={}),
            )[-1],
        )
        page.goto(
            f"https://app.starity.test/{page_name}",
            wait_until="domcontentloaded",
        )
        required = page.get_by_text(required_text, exact=True)
        required.wait_for()

        assert page.locator("body").get_attribute("data-identity-state") == (
            "required"
        )
        assert required.is_visible()
        assert api_calls == []
        assert page.evaluate(
            """
            () => ({
              personId: localStorage.getItem('starity_person_id'),
              legacyId: localStorage.getItem('gc_uid')
            })
            """
        ) == {"personId": None, "legacyId": None}
        assert page_errors == []
        browser.close()


def test_deployed_coach_redirects_to_sign_in_without_demo_identity():
    sync_api = _require_browser_tests()
    ui_dir = Path(__file__).resolve().parents[1] / "ui"
    api_calls: list[str] = []

    def serve_deployed_page(route):
        path = urlparse(route.request.url).path
        if path.startswith("/api/"):
            api_calls.append(route.request.url)
            route.fulfill(
                status=401,
                json={"detail": "authenticated principal is required"},
            )
            return
        target = ui_dir / path.lstrip("/")
        if target.is_file():
            content_type = (
                "application/javascript"
                if target.suffix == ".js"
                else "text/html"
            )
            route.fulfill(body=target.read_bytes(), content_type=content_type)
            return
        route.abort()

    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.route("https://**/*", serve_deployed_page)
        page.goto(
            "https://app.starity.test/coach.html?mode=discovery#resume",
            wait_until="domcontentloaded",
        )
        page.wait_for_url("**/product/signup.html?return_to=**")

        redirected = urlparse(page.url)
        return_target = parse_qs(redirected.query)["return_to"][0]
        assert redirected.path == "/product/signup.html"
        assert return_target == (
            "/product/coach.html?mode=discovery#resume"
        )
        assert api_calls
        assert all(call.startswith("https://app.starity.test/api/") for call in api_calls)
        assert page.evaluate(
            """
            () => ({
              personId: localStorage.getItem('starity_person_id'),
              legacyId: localStorage.getItem('gc_uid')
            })
            """
        ) == {"personId": None, "legacyId": None}
        assert page_errors == []
        browser.close()


@pytest.mark.parametrize(
    ("page_name", "hidden_config_selector"),
    [
        ("settings.html", "#devSection"),
        ("pricing.html", ".cfgrow"),
    ],
)
def test_deployed_settings_and_pricing_ignore_caller_identity_and_api(
    page_name: str,
    hidden_config_selector: str,
):
    sync_api = _require_browser_tests()
    ui_dir = Path(__file__).resolve().parents[1] / "ui"
    api_calls: list[str] = []
    untrusted_calls: list[str] = []

    def serve_deployed_page(route):
        path = urlparse(route.request.url).path
        if path.startswith("/api/brain/"):
            serve_api(route)
            return
        target = ui_dir / path.lstrip("/")
        if target.is_file():
            content_type = (
                "application/javascript"
                if target.suffix == ".js"
                else "text/html"
            )
            route.fulfill(
                body=target.read_bytes(),
                content_type=content_type,
            )
            return
        route.abort()

    def serve_api(route):
        api_calls.append(route.request.url)
        path = urlparse(route.request.url).path
        path = path.removeprefix("/api/brain")
        if path == "/billing/plans":
            route.fulfill(json={"configured": True, "plans": []})
        elif path.startswith("/billing/status/"):
            route.fulfill(json={"plan": "free", "status": "active"})
        elif path.startswith("/billing/usage/"):
            route.fulfill(json={"usage": {}})
        else:
            route.fulfill(json={})

    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.add_init_script(
            """
            localStorage.setItem(
              'starity_person_id',
              'authenticated-person'
            );
            localStorage.setItem('gc_uid', 'legacy-person');
            localStorage.setItem('gc_api', 'https://untrusted.example');
            localStorage.setItem('pay_api', 'https://untrusted.example');
            localStorage.setItem('pay_uid', 'caller-person');
            """
        )
        page.route("https://**/*", lambda route: route.abort())
        page.route("https://app.starity.test/**", serve_deployed_page)
        page.route("http://localhost:8000/**", serve_api)
        page.route(
            "https://untrusted.example/**",
            lambda route: (
                untrusted_calls.append(route.request.url),
                route.fulfill(json={}),
            )[-1],
        )

        page.goto(
            (
                f"https://app.starity.test/{page_name}"
                "?demo=1&user=caller-person&api=https%3A%2F%2Funtrusted.example"
            ),
            wait_until="domcontentloaded",
        )
        page.wait_for_timeout(100)

        state = page.evaluate(
            """
            () => ({
              personId: localStorage.getItem('starity_person_id'),
              legacyId: localStorage.getItem('gc_uid'),
              apiOverride: localStorage.getItem('gc_api'),
              inputUser: document.querySelector('#uid')?.value || '',
              inputApi: document.querySelector('#api')?.value || ''
            })
            """
        )
        person_calls = [
            url
            for url in api_calls
            if "/billing/status/" in url or "/billing/usage/" in url
        ]

        assert state["personId"] == "authenticated-person"
        assert state["legacyId"] == "legacy-person"
        assert state["apiOverride"] == "https://untrusted.example"
        assert state["inputUser"] == "authenticated-person"
        expected_input_api = (
            "https://app.starity.test/api/brain"
            if page_name == "settings.html"
            else "http://localhost:8000"
        )
        assert state["inputApi"] == expected_input_api
        assert page.locator(hidden_config_selector).is_hidden()
        assert page.locator("body").get_attribute("data-identity-state") is None
        assert untrusted_calls == []
        assert person_calls
        assert all(
            url.endswith("/authenticated-person")
            for url in person_calls
        )
        assert page_errors == []
        browser.close()


def test_signup_visible_controls_complete_career_dna_journey():
    sync_api = _require_browser_tests()
    calls: list[dict[str, object]] = []
    message_count = 0

    def handle_brain(route):
        path = unquote(urlparse(route.request.url).path)
        if path.endswith("/auth/config") or path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "test session not configured"})
            return
        if path.endswith("/brain/profile"):
            route.fulfill(json={"status": "saved"})
            return
        if "/brain/profile/" in path:
            route.fulfill(json={"profile": {}})
            return
        route.fulfill(json={})

    def handle_career_dna(route):
        nonlocal message_count
        request = route.request
        path = unquote(urlparse(request.url).path)
        calls.append(
            {
                "method": request.method,
                "path": path,
                "post_data": request.post_data or "",
            }
        )

        if path.endswith("/career-dna/ingest/resume/reserve"):
            route.fulfill(json={"upload_order": 1, "identity_epoch": 0})
            return
        if path.endswith("/career-dna/ingest/resume/upload"):
            route.fulfill(json={"status": "ok"})
            return
        if "/career-dna/narrative/" in path:
            route.fulfill(
                json={
                    "narrative": (
                        "Aditi is a platform engineer with measured reliability "
                        "and mentoring impact."
                    )
                }
            )
            return
        if path.endswith("/career-dna/discovery/start"):
            route.fulfill(
                json={
                    "session_id": "visible-e2e-session",
                    "message": (
                        "Hi Aditi, welcome. I reviewed your Platform Engineer "
                        "work at Northstar. To start easy, how are you feeling "
                        "about your current role?"
                    ),
                    "turn": 1,
                    "max_turns": 12,
                    "status": "active",
                }
            )
            return
        if path.endswith("/career-dna/discovery/visible-e2e-session/message"):
            message_count += 1
            responses = [
                (
                    "Thanks for sharing that. What does a really good week at "
                    "Northstar look like for you?"
                ),
                (
                    "That helps me understand your rhythm. Which parts of "
                    "platform engineering give you the most energy?"
                ),
                (
                    "You mentioned the deployment reliability program across "
                    "six services. What did you personally own?"
                ),
                (
                    "Introducing runbooks and recovery drills was a concrete "
                    "choice. How did you decide those were the right interventions?"
                ),
                (
                    "Recovery time fell by 45%. What evidence confirmed that "
                    "improvement?"
                ),
                (
                    "Looking back at that Northstar program, what was the "
                    "hardest trade-off you had to make?"
                ),
                (
                    "Thank you, Aditi. I now understand both your working style "
                    "and how you create measurable reliability impact."
                ),
            ]
            ready = message_count >= len(responses)
            route.fulfill(
                json={
                    "message": responses[min(message_count, len(responses)) - 1],
                    "turn": message_count + 1,
                    "max_turns": 12,
                    "extraction_ready": ready,
                    "can_complete": ready,
                    "status": "ready_to_complete" if ready else "active",
                }
            )
            return
        if path.endswith("/career-dna/discovery/visible-e2e-session/complete"):
            route.fulfill(json={"status": "completed"})
            return
        if "/career-dna/profile/" in path:
            person_id = path.rsplit("/", 1)[-1]
            route.fulfill(
                json={
                    "person_id": person_id,
                    "roles": [
                        {
                            "title": "Platform Engineer",
                            "company": "Northstar",
                        }
                    ],
                    "achievements": [
                        {
                            "description": (
                                "Reduced deployment recovery time by 45%."
                            ),
                            "in_role_sequence": 1,
                        }
                    ],
                    "skills": [{"name": "Platform Engineering"}],
                    "education": [],
                    "additional_evidence": [
                        {
                            "category": "Leadership",
                            "text": "Mentored four engineers.",
                        }
                    ],
                    "work_style": [
                        {
                            "remote_preference": "onsite",
                            "collaboration": "small_team",
                            "risk_tolerance": "high",
                            "source": "discovery_chat",
                        },
                        {
                            "work_setups": ["remote", "hybrid"],
                            "risk_tolerance": "medium",
                            "source": "phase1_mcq",
                        },
                    ],
                }
            )
            return

        route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page_errors: list[str] = []
        page.on("pageerror", lambda error: page_errors.append(str(error)))
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.route("http://localhost:8001/**", handle_career_dna)
        page.goto(f"{base_url}/product/signup.html", wait_until="domcontentloaded")

        page.evaluate(
            """
            () => {
              localStorage.setItem(
                'starity_user',
                JSON.stringify({name: 'Aditi Sharma', email: 'aditi@example.com'})
              );
              _adoptPersonId('visible-onboarding-person');
              showPage('page-resume');
            }
            """
        )
        assert page.locator("#page-resume").is_visible()
        assert page.get_by_text("Skip — I'll type my details").count() == 0
        assert page.locator("#resume-continue").is_disabled()

        with page.expect_file_chooser() as invalid_chooser_info:
            page.locator("#dropzone").focus()
            page.locator("#dropzone").press("Enter")
        page.once("dialog", lambda dialog: dialog.accept())
        # A text resume is readable now (StarityAPI.isSupportedResumeFile), so
        # the file refused here is one no resume reader accepts.
        invalid_chooser_info.value.set_files(
            {
                "name": "not-a-resume.zip",
                "mimeType": "application/zip",
                "buffer": b"PK\x03\x04not a supported resume",
            }
        )
        assert page.locator("#resume-continue").is_disabled()

        with page.expect_file_chooser() as chooser_info:
            page.locator("#dropzone").focus()
            page.locator("#dropzone").press("Enter")
        chooser_info.value.set_files(
            {
                "name": "aditi-platform-engineer.docx",
                "mimeType": (
                    "application/vnd.openxmlformats-officedocument."
                    "wordprocessingml.document"
                ),
                "buffer": (
                    b"Aditi Sharma\nPlatform Engineer\n"
                    b"Reduced deployment recovery time by 45%."
                ),
            }
        )
        assert page.locator("#file-name").inner_text() == (
            "aditi-platform-engineer.docx"
        )
        assert page.locator("#resume-continue").is_enabled()
        page.locator("#resume-continue").click()

        student = page.locator(".ca-opt").filter(has_text="Student")
        assert student.get_attribute("role") == "radio"
        student.focus()
        student.press("Space")
        assert student.get_attribute("aria-checked") == "true"
        page.locator("#ca-next-btn").click()

        page.locator(".ca-opt").filter(has_text="Impact").click()
        page.locator(".ca-opt").filter(has_text="Learning").click()
        page.locator("#ca-next-btn").click()

        page.locator(".ca-opt").filter(has_text="Level Up").click()
        page.locator("#ca-next-btn").click()

        remote = page.locator(".ca-opt").filter(has_text="Remote")
        hybrid = page.locator(".ca-opt").filter(has_text="Hybrid")
        assert remote.get_attribute("role") == "checkbox"
        remote.focus()
        remote.press("Enter")
        hybrid.focus()
        hybrid.press("Space")
        assert "selected" in (remote.get_attribute("class") or "")
        assert "selected" in (hybrid.get_attribute("class") or "")
        page.locator("#ca-next-btn").click()

        # Risk appetite opens on 5, which is an answer, so Next is live before
        # the slider is touched. Wait for the card first: the previous Next is
        # still on screen, disabled, while its save is in flight.
        page.get_by_role("heading", name="Risk appetite").wait_for()
        risk_slider = page.locator("#ca-slider")
        assert page.locator("#ca-next-btn").is_enabled()
        risk_slider.click()
        risk_slider.press("ArrowRight")
        risk_slider.press("ArrowRight")
        page.locator("#ca-next-btn").click()

        page.get_by_role("heading", name="Salary expectation").wait_for()
        salary_slider = page.locator("#ca-slider")
        assert page.locator("#ca-next-btn").is_enabled()
        assert salary_slider.get_attribute("aria-labelledby") == "ca-question-title"
        # Setting the range through Playwright's form control path dispatches
        # the same input event without occasionally losing a rapid key repeat
        # on a loaded browser runner.
        salary_slider.fill("27")
        assert salary_slider.input_value() == "27"
        assert page.locator("#ca-next-btn").is_enabled()
        # nextCard replaces this button as soon as its mocked save resolves.
        # Keyboard dispatch avoids Playwright retrying the already-successful
        # click against the newly rendered card's button with the same id.
        page.locator("#ca-next-btn").focus()
        page.keyboard.press("Enter")

        # Current compensation is the one slider that still asks to be set: a
        # figure nobody typed would enter the profile as a stated salary.
        page.get_by_role("heading", name="Current compensation").wait_for()
        current_slider = page.locator("#ca-slider")
        assert page.locator("#ca-next-btn").is_disabled()
        current_slider.fill("14")
        assert page.locator("#ca-next-btn").is_enabled()
        page.locator("#ca-next-btn").focus()
        page.keyboard.press("Enter")

        page.locator("#ca-city-toggle").wait_for()

        page.locator("#ca-city-toggle").click()
        page.locator("#ca-city-search").press("ArrowDown")
        assert page.evaluate(
            "document.activeElement && document.activeElement.getAttribute('role')"
        ) == "option"
        page.keyboard.press("Escape")
        assert page.locator("#ca-city-toggle").get_attribute("aria-expanded") == "false"
        assert page.evaluate("document.activeElement && document.activeElement.id") == "ca-city-toggle"
        page.locator("#ca-city-toggle").click()
        page.get_by_role("option", name="Bengaluru (Bangalore)").click()
        page.get_by_role("option", name="Pune").click()
        assert "Bengaluru, Pune" in page.locator("#ca-city-value").inner_text()
        page.get_by_role("button", name="Continue to Interview").click()
        page.get_by_role("button", name="Start Interview").click()
        assert "interview-active" in (
            page.locator("#phase2").get_attribute("class") or ""
        )
        assert page.locator("#phase2").evaluate(
            "element => element.getBoundingClientRect().width"
        ) > 900
        assert page.locator("#iv-chat-title").inner_text() == "Starity Coach"
        assert page.get_by_text("Career discovery", exact=True).is_visible()
        assert page.get_by_role("button", name="Text").get_attribute(
            "aria-pressed"
        ) == "true"
        voice_mode = page.locator(".iv-mode-btn").filter(has_text="Voice")
        assert voice_mode.get_attribute("aria-pressed") == "false"
        assert voice_mode.get_attribute("aria-disabled") is None
        assert voice_mode.is_enabled()
        assert voice_mode.inner_text() == "Voice"
        page.locator(".iv-msg.ai").filter(
            has_text="Hi Aditi, welcome."
        ).wait_for()

        answers = [
            "I feel proud of the work, but I want broader technical ownership.",
            "A good week mixes focused engineering with useful team collaboration.",
            "Reliability problems and mentoring engineers give me the most energy.",
            "I owned the rollout plan and aligned service owners across six teams.",
            "I used incident reviews to prioritize runbooks, drills, and ownership checks.",
            "We compared recovery-time medians over two quarters and saw a 45% reduction.",
            "The hardest trade-off was slowing feature work to build lasting reliability.",
        ]
        expected_responses = [
            "What does a really good week at Northstar look like for you?",
            "Which parts of platform engineering give you the most energy?",
            "What did you personally own?",
            "How did you decide those were the right interventions?",
            "What evidence confirmed that improvement?",
            "what was the hardest trade-off you had to make?",
            "Thank you, Aditi.",
        ]
        for index, answer in enumerate(answers):
            page.locator("#iv-input").fill(answer)
            page.locator("#iv-send").click()
            page.locator(".iv-msg.user").filter(has_text=answer).wait_for()
            page.locator(".iv-msg.ai").filter(
                has_text=expected_responses[index]
            ).wait_for()

        # Enrichment can settle immediately against these deterministic mocks,
        # making the analyzing page too brief to observe. The durable completion,
        # enrichment calls, and canonical destination are the real contract.
        page.wait_for_url(
            f"{base_url}/product/profile.html",
            timeout=12_000,
        )
        page.wait_for_function(
            "document.getElementById('f-worksetup')?.textContent === 'Remote, Hybrid'"
        )
        page.wait_for_function(
            "document.getElementById('workstyle-content')?.textContent.includes('medium')"
        )
        stored = page.evaluate(
            """
            () => {
              const dna = JSON.parse(
                localStorage.getItem('starity_career_dna') || '{}'
              );
              return {
                user: JSON.parse(localStorage.getItem('starity_user') || '{}'),
                careerStage: dna.career_stage,
                workSetup: dna.work_setup,
                salaryTarget: dna.salary_target,
                locations: dna.locations,
                backendProfile: dna.backend_profile || null,
                narrative: dna.narrative || ''
              };
            }
            """
        )
        assert page_errors == []
        browser.close()

    paths = [call["path"] for call in calls]
    assert message_count == 7
    assert "/career-dna/ingest/resume/reserve" in paths
    assert "/career-dna/ingest/resume/upload" in paths
    resume_upload = next(
        call
        for call in calls
        if call["path"].endswith("/career-dna/ingest/resume/upload")
    )
    assert 'name="identity_epoch"\r\n\r\n0' in resume_upload["post_data"]
    assert "/career-dna/discovery/start" in paths
    assert "/career-dna/discovery/visible-e2e-session/complete" in paths
    phase1_calls = [
        call
        for call in calls
        if call["path"].endswith("/career-dna/ingest/phase1")
    ]
    phase1_payloads = [json.loads(call["post_data"]) for call in phase1_calls]
    assert [payload["answer_key"] for payload in phase1_payloads] == [
        "career_stage",
        "motivators",
        "next_move",
        "work_setup",
        "risk_tolerance",
        "salary_target",
        "current_salary",
        "locations",
        "completed",
    ]
    phase1_call = next(
        call
        for call, payload in zip(phase1_calls, phase1_payloads)
        if payload["answer_key"] == "completed"
    )
    payload = json.loads(phase1_call["post_data"])
    assert stored == {
        "user": {"name": "Aditi Sharma", "email": "aditi@example.com"},
        "careerStage": "Student",
        "workSetup": ["Remote", "Hybrid"],
        "salaryTarget": 27,
        "locations": ["Bengaluru", "Pune"],
        "backendProfile": {
            "person_id": "visible-onboarding-person",
            "roles": [
                {"title": "Platform Engineer", "company": "Northstar"}
            ],
            "achievements": [
                {
                    "description": "Reduced deployment recovery time by 45%.",
                    "in_role_sequence": 1,
                }
            ],
            "skills": [{"name": "Platform Engineering"}],
            "education": [],
            "additional_evidence": [
                {
                    "category": "Leadership",
                    "text": "Mentored four engineers.",
                }
            ],
            "work_style": [
                {
                    "remote_preference": "onsite",
                    "collaboration": "small_team",
                    "risk_tolerance": "high",
                    "source": "discovery_chat",
                },
                {
                    "work_setups": ["remote", "hybrid"],
                    "risk_tolerance": "medium",
                    "source": "phase1_mcq",
                },
            ],
        },
        "narrative": (
            "Aditi is a platform engineer with measured reliability and "
            "mentoring impact."
        ),
    }
    assert payload["career_stage"] == "Student"
    assert payload["work_setup"] == ["Remote", "Hybrid"]
    assert payload["salary_target"] == 27
    assert payload["locations"] == ["Bengaluru", "Pune"]


# Every signed-in page in ui/product/ hides its desktop sidebar on a phone. The
# four legacy pages above already carried their own inline mobile nav, so that
# parametrize list passed while the product pages -- the ones a signed-in user
# actually lands on -- had no navigation at all. ui/product/starity-mobile-nav.js
# is the shared replacement; these cases pin its contract.
PRODUCT_PAGES = [
    ("product/profile.html", ".side", 1000, "Profile"),
    ("product/roadmap.html", ".side", 900, "Roadmap"),
    ("product/settings.html", ".rail", 820, "Settings"),
    ("product/pricing.html", ".side", 820, "Plans"),
    ("product/feedback.html", ".rail", 820, "Feedback"),
    ("product/analytics.html", ".side", 960, "Profile"),
    ("product/resume.html", ".side", 1000, "Profile"),
]


# window.fetch is stubbed wholesale below, which also swallows the sign-out
# request. This wrapper is layered on top so a test can still see which calls a
# control made. It logs into sessionStorage rather than a window property
# because sign out navigates away, and a window property would not survive it.
_RECORD_FETCH_CALLS = """
(() => {
  const inner = window.fetch;
  window.fetch = function recordingFetch(url, options) {
    try {
      const log = JSON.parse(sessionStorage.getItem('__fetch_log') || '[]');
      log.push(((options && options.method) || 'GET') + ' ' + String(url));
      sessionStorage.setItem('__fetch_log', JSON.stringify(log));
    } catch (error) {
      // Storage may be unavailable; the call itself still goes through.
    }
    return inner(url, options);
  };
})();
"""


@contextmanager
def _product_page(playwright, base_url, page_name, viewport, extra_init=None):
    browser = playwright.chromium.launch()
    page = browser.new_page(viewport=viewport)
    page.route("https://**/*", lambda route: route.abort())
    # These pages redirect to signup.html the moment a session lookup comes
    # back without a person, which would take the assertions to the wrong DOM.
    page.add_init_script(
        """
        const account = {person_id: 'browser-test-person', email: 'test@example.com'};
        window.fetch = async () => ({
          ok: true,
          status: 200,
          headers: {get: () => null},
          json: async () => ({
            authenticated: true,
            csrf_token: 'browser-test-csrf',
            user: account,
            person_id: account.person_id,
            plans: [], turns: [], sections: [], items: [],
            configured: true
          }),
          text: async () => '{}'
        });
        """
    )
    # Added after the stub so it wraps it, not the other way round.
    if extra_init:
        page.add_init_script(extra_init)
    try:
        # "load", not "domcontentloaded": these pages link a Google Fonts
        # stylesheet that this test aborts, and while a render-blocking sheet
        # is still in flight Chromium hands back stale computed styles, which
        # made the font-size assertions below flap.
        page.goto(f"{base_url}/{page_name}", wait_until="load")
        yield page
    finally:
        browser.close()


# Both legs of the layout test below measure the same things: the phone leg
# needs the bar-geometry fields on top, and the desktop leg needs the width
# invariants just as much -- they were originally asserted only at 390px, which
# is why two live defects just above the pages' own breakpoints (profile.html
# clipping a primary button behind .app{overflow:hidden} at 1001px, pricing.html
# scrolling sideways at 821px) went unseen.
_LAYOUT_MEASURE = """
(sidebarSelector) => {
  const nav = document.querySelector('nav.mobile-nav');
  const link = nav && nav.querySelector('a');
  const links = nav ? Array.from(nav.querySelectorAll('a')) : [];
  const host = document.querySelector('.starity-mnav-host');
  return {
    viewportWidth: window.innerWidth,
    viewportHeight: window.innerHeight,
    documentWidth: document.documentElement.scrollWidth,
    bodyWidth: document.body.scrollWidth,
    hostWidth: host ? host.scrollWidth : -1,
    hostClientWidth: host ? host.clientWidth : -1,
    lowestTabBottom: links.length ? Math.max(
      ...links.map((tab) => tab.getBoundingClientRect().bottom)
    ) : -1,
    sidebarDisplay: getComputedStyle(
      document.querySelector(sidebarSelector)
    ).display,
    navDisplay: nav ? getComputedStyle(nav).display : 'missing',
    navBottom: nav ? Math.round(nav.getBoundingClientRect().bottom) : -1,
    linkHeight: link ? Math.round(link.getBoundingClientRect().height) : -1,
    smallControls: Array.from(
      document.querySelectorAll('input, select, textarea')
    ).filter((control) => (
      control.type !== 'checkbox'
      && control.type !== 'radio'
      && control.type !== 'hidden'
      && parseFloat(getComputedStyle(control).fontSize) < 16
    )).length
  };
}
"""


def _assert_nothing_extends_past_the_viewport(measured, page_name, width):
    """No page may put content where the viewport cannot reach it.

    documentWidth/bodyWidth alone are necessary but not sufficient: profile.html
    sets .app{height:100vh;overflow:hidden}, which CLIPS horizontal overflow, so
    the document reads a clean width while the right-hand edge of the content
    column -- a primary action button, in the measured case -- is off-screen and
    unscrollable. Measuring the content host, the element the nav script
    resolves and marks, is what actually pins that down.
    """
    where = f"{page_name} at {width}px"
    assert measured["documentWidth"] <= measured["viewportWidth"], (
        f"{where}: document scrolls sideways "
        f"({measured['documentWidth']} > {measured['viewportWidth']})"
    )
    assert measured["bodyWidth"] <= measured["viewportWidth"], (
        f"{where}: body scrolls sideways "
        f"({measured['bodyWidth']} > {measured['viewportWidth']})"
    )
    assert measured["hostWidth"] > 0, f"{where}: the nav script found no content host"
    assert measured["hostWidth"] <= measured["viewportWidth"], (
        f"{where}: content host is wider than the viewport "
        f"({measured['hostWidth']} > {measured['viewportWidth']})"
    )
    assert measured["hostWidth"] <= measured["hostClientWidth"], (
        f"{where}: content overflows the host and is clipped, not scrollable "
        f"({measured['hostWidth']} > {measured['hostClientWidth']})"
    )


@pytest.mark.parametrize(
    ("page_name", "sidebar_selector", "breakpoint", "active_label"),
    PRODUCT_PAGES,
)
def test_product_pages_have_mobile_navigation(
    page_name: str,
    sidebar_selector: str,
    breakpoint: int,
    active_label: str,
):
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _product_page(
            playwright, base_url, page_name, {"width": 390, "height": 844}
        ) as page:
            nav = page.locator("nav.mobile-nav")
            measured = page.evaluate(_LAYOUT_MEASURE, sidebar_selector)
            active = nav.locator('a[aria-current="page"]')

            assert nav.is_visible()
            assert measured["sidebarDisplay"] == "none"
            assert measured["navDisplay"] == "grid"
            # Same destinations as the desktop sidebar, plus Sign out, which
            # otherwise only exists inside the hidden sidebar.
            assert nav.locator("a").count() >= 7
            assert active.count() == 1
            assert active.inner_text().strip() == active_label
            # Anchored to the bottom edge, within a thumb's reach.
            assert measured["navBottom"] == 844
            assert measured["linkHeight"] >= 44
            # iOS Safari zooms the page when a focused control is under 16px.
            assert measured["smallControls"] == 0
            # Every tab sits fully inside the viewport. The bar is 54px and
            # the tabs used to be 54px plus 3px of vertical margin, so each one
            # hung 4px below the bottom edge and the active pill lost its lower
            # rounded corners. Nothing above catches that: the bar's own rect
            # ends at the viewport edge either way.
            assert measured["lowestTabBottom"] <= measured["viewportHeight"]
            _assert_nothing_extends_past_the_viewport(measured, page_name, 390)

        # Just above the page's own breakpoint the sidebar is back and the bar
        # must be gone: the two are never visible at once, and never absent
        # at once.
        with _product_page(
            playwright,
            base_url,
            page_name,
            {"width": breakpoint + 1, "height": 900},
        ) as page:
            desktop = page.evaluate(_LAYOUT_MEASURE, sidebar_selector)
            assert desktop["sidebarDisplay"] != "none"
            assert desktop["navDisplay"] == "none"
            # The width invariants hold here too, and this is the width where
            # they are hardest: the sidebar is back at its full fixed width with
            # only one pixel of slack for the content column beside it. Both
            # pages that shipped a clipped or sideways-scrolling layout did it
            # exactly here, and passed at 390px.
            _assert_nothing_extends_past_the_viewport(
                desktop, page_name, breakpoint + 1
            )


_MOBILE_NAV_LABEL_GEOMETRY = """
() => {
  const links = Array.from(document.querySelectorAll('.starity-mnav a'));
  return links.map((link, index) => {
    const cell = link.getBoundingClientRect();
    const textRange = document.createRange();
    textRange.selectNodeContents(link);
    const text = textRange.getBoundingClientRect();
    const next = index + 1 < links.length
      ? links[index + 1].getBoundingClientRect() : null;
    return {
      label: link.textContent.trim(),
      cellLeft: cell.left,
      cellRight: cell.right,
      textLeft: text.left,
      textRight: text.right,
      nextCellLeft: next ? next.left : null,
    };
  });
}
"""


@pytest.mark.parametrize("width", [320, 360])
def test_product_mobile_nav_labels_stay_inside_their_cells(width: int):
    """Long labels must not paint into the neighbouring phone-sized tab."""
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _product_page(
            playwright,
            base_url,
            "product/profile.html",
            {"width": width, "height": 844},
        ) as page:
            labels = page.evaluate(_MOBILE_NAV_LABEL_GEOMETRY)

    assert len(labels) == 7
    for label in labels:
        name = label["label"]
        assert label["textLeft"] >= label["cellLeft"] - 0.25, (
            f"{width}px: {name!r} paints left of its navigation cell"
        )
        assert label["textRight"] <= label["cellRight"] + 0.25, (
            f"{width}px: {name!r} paints right of its navigation cell"
        )
        if label["nextCellLeft"] is not None:
            assert label["textRight"] <= label["nextCellLeft"] - 1, (
                f"{width}px: {name!r} touches the next navigation cell"
            )


def test_product_mobile_nav_signs_the_person_out():
    """Sign out is the one capability the bar adds that no page offered before.

    On a phone the only sign-out control lived inside the hidden sidebar, so
    there was no way to leave the account at all. The click has to reach the
    session endpoint and land back on the signed-out site, not merely navigate.
    """
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _product_page(
            playwright,
            base_url,
            "product/settings.html",
            {"width": 390, "height": 844},
            extra_init=_RECORD_FETCH_CALLS,
        ) as page:
            sign_out = page.locator("nav.mobile-nav a.starity-mnav-out")

            assert sign_out.count() == 1
            assert sign_out.inner_text().strip() == "Sign out"

            brain_base = page.evaluate("() => window.StarityAPI.base('brain')")
            with page.expect_navigation(url=f"{base_url}/"):
                sign_out.click()

            # Survives the navigation because it is kept in sessionStorage.
            calls = json.loads(
                page.evaluate("() => sessionStorage.getItem('__fetch_log') || '[]'")
            )

            # The server session is ended, not just the local copy of it.
            assert f"POST {brain_base}/auth/logout" in calls
            # And the person lands on the signed-out site rather than sitting on
            # a product page that no longer has an account behind it.
            assert page.url == f"{base_url}/"


def test_product_mobile_nav_is_a_single_shared_asset():
    product = Path(__file__).resolve().parents[1] / "ui" / "product"
    asset = product / "starity-mobile-nav.js"

    assert asset.is_file()

    # The breakpoint at which each page drops its sidebar differs, so every
    # page declares its own. A page that includes the asset without one would
    # silently fall back to 820px and leave a band where nothing navigates.
    for page_name, _selector, breakpoint, _label in PRODUCT_PAGES:
        source = (product / Path(page_name).name).read_text(encoding="utf-8")
        assert (
            '<script src="starity-mobile-nav.js" data-starity-mobile-nav '
            f'data-breakpoint="{breakpoint}"></script>'
        ) in source
        # The markup lives in the shared asset, never pasted into the page.
        assert 'class="mobile-nav"' not in source


# -- The profile's own cards, at phone width ----------------------------------
#
# _assert_nothing_extends_past_the_viewport above measures the page and the
# content host, and cannot see either of these: both defects live inside a card
# that is itself comfortably narrower than the viewport, and .card sets no
# overflow, so nothing about the document width changes while they are live.

PHONE_WIDTHS = [360, 390, 412]

_PROFILE_TILES = """
() => {
  const exec = document.querySelector('.exec');
  const card = exec.closest('.card');
  const cardRight = card.getBoundingClientRect().right;
  const spilling = (selector) => Array.from(document.querySelectorAll(selector))
    .filter((el) => el.scrollWidth - el.clientWidth > 1 && el.clientWidth > 0)
    .map((el) => `${el.className || el.tagName}: ${el.textContent.trim().slice(0, 30)}`);
  return {
    execColumns: getComputedStyle(exec).gridTemplateColumns.split(' ').length,
    tilesPastCard: Array.from(exec.querySelectorAll('.e'))
      .filter((tile) => tile.getBoundingClientRect().right > cardRight + 1)
      .map((tile) => tile.textContent.trim().slice(0, 30)),
    spillingText: spilling('.main .e > div, .main .metric > div, .main .cols3 p'),
  };
}
"""


@pytest.mark.parametrize("width", PHONE_WIDTHS)
def test_profile_value_tiles_stay_inside_their_box_on_a_phone(width: int):
    """The Executive Intelligence Summary must not paint past its tiles.

    Its phone rules sat ABOVE the base rules they override. A media query adds
    no specificity, so the later base rule won at every width: four tiles stayed
    four across on a 390px screen, "Not scored" wrapped to two lines in a 44px
    box and the words ran out over the tile borders. Nothing in the file's own
    CSS was wrong in isolation - only the order was - which is why this asserts
    the computed result rather than the text of a rule.
    """
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _product_page(
            playwright, base_url, "product/profile.html",
            {"width": width, "height": 844},
        ) as page:
            measured = page.evaluate(_PROFILE_TILES)

    assert measured["execColumns"] == 2, (
        f"{width}px: the executive tiles are {measured['execColumns']} across"
    )
    assert measured["tilesPastCard"] == [], (
        f"{width}px: tiles hang off the card: {measured['tilesPastCard']}"
    )
    assert measured["spillingText"] == [], (
        f"{width}px: text wider than its box: {measured['spillingText']}"
    )


_LOCKED_SECTIONS = """
() => {
  const feedback = document.querySelector('.mobile-feedback');
  const feedbackLeft = feedback && getComputedStyle(feedback).display !== 'none'
    ? feedback.getBoundingClientRect().left : Infinity;
  return Array.from(document.querySelectorAll('[data-feature]')).map((section) => {
    const lock = section.querySelector(':scope > .plan-lock');
    const pill = lock && lock.querySelector('.plan-lock-copy');
    const box = section.getBoundingClientRect();
    const pillBox = pill ? pill.getBoundingClientRect() : null;
    return {
      feature: section.dataset.feature,
      locked: section.classList.contains('is-locked'),
      display: getComputedStyle(section).display,
      blurred: !!section.querySelector('.plan-locked-body'),
      pillWidth: pillBox ? Math.round(pillBox.width) : 0,
      pillHeight: pillBox ? Math.round(pillBox.height) : 0,
      // How far a reader has to scroll past the heading before the lock that
      // explains the blur comes into view.
      sectionHeight: Math.round(box.height),
      coveredByFeedbackPill: !!pillBox && pillBox.right > feedbackLeft,
    };
  });
}
"""


def test_every_locked_section_shows_its_lock_on_a_phone():
    """A withheld section has to say it is withheld, on the screen it is on.

    Three separate ways that failed here. The Career Map was display:none'd
    whenever skills were empty - which is exactly the unsubscribed state, since
    the server empties what the plan has not paid for - so the one card a free
    user most needed a price on had no lock at all. The blurred body was
    uncapped, and a phone stacks the two-column bodies, so a card could run past
    a phone viewport with its lock pinned to the bottom edge, out of sight of
    anything a reader was looking at. And the fixed Feedback pill sat on top of
    the lock's only call to action.
    """
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        with _product_page(
            playwright, base_url, "product/profile.html",
            {"width": 390, "height": 844},
        ) as page:
            sections = page.evaluate(_LOCKED_SECTIONS)

    assert len(sections) >= 8, "the gated sections went missing from the page"
    for section in sections:
        where = section["feature"]
        assert section["locked"], f"{where}: not gated with no entitlements"
        assert section["display"] != "none", (
            f"{where}: hidden, so its lock is hidden with it"
        )
        assert section["blurred"], f"{where}: withheld content is not blurred"
        assert section["pillWidth"] > 0 and section["pillHeight"] > 0, (
            f"{where}: the lock is not painted"
        )
        assert section["sectionHeight"] <= 844, (
            f"{where}: {section['sectionHeight']}px tall on an 844px screen, so "
            "its lock cannot be on screen with the blur it explains"
        )
        assert not section["coveredByFeedbackPill"], (
            f"{where}: the fixed Feedback pill covers the Upgrade link"
        )
