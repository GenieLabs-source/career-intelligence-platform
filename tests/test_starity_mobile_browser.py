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
        invalid_chooser_info.value.set_files(
            {
                "name": "not-a-resume.txt",
                "mimeType": "text/plain",
                "buffer": b"not a supported resume",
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
        assert voice_mode.get_attribute("aria-disabled") == "true"
        assert voice_mode.is_disabled()
        assert "coming soon" in voice_mode.inner_text().lower()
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
