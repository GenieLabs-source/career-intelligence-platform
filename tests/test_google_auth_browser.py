from __future__ import annotations

import http.server
import json
import os
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest


def _require_browser_tests():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Google auth browser tests")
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
            yield f"http://localhost:{httpd.server_address[1]}"
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


def _cors_headers(origin: str) -> dict[str, str]:
    return {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Credentials": "true",
        "Access-Control-Allow-Headers": "content-type,x-csrf-token",
        "Access-Control-Allow-Methods": "GET,POST,DELETE,OPTIONS",
        "Content-Type": "application/json",
    }


@pytest.mark.parametrize(
    ("viewport_name", "viewport"),
    [
        ("desktop", {"width": 1280, "height": 900}),
        ("mobile", {"width": 390, "height": 844}),
    ],
)
def test_google_browser_flow_uses_server_identity_cookie_and_csrf(
    viewport_name,
    viewport,
):
    sync_api = _require_browser_tests()
    calls: dict[str, dict] = {}
    screenshot = (
        Path(__file__).resolve().parents[1]
        / "testruns"
        / f"google-auth-browser-{viewport_name}.png"
    )
    signin_screenshot = (
        Path(__file__).resolve().parents[1]
        / "testruns"
        / f"google-auth-signin-{viewport_name}.png"
    )
    screenshot.parent.mkdir(exist_ok=True)

    with _serve_ui() as origin:
        with sync_api.sync_playwright() as playwright:
            executable_path = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
            browser = playwright.chromium.launch(
                executable_path=executable_path or None,
            )
            page = browser.new_page(viewport=viewport)

            page.route(
                "https://accounts.google.com/gsi/client",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/javascript",
                    body="""
                      window.google = {accounts:{id:{
                        initialize(options) { window.__googleCallback = options.callback; },
                        renderButton(container) {
                          const button = document.createElement('button');
                          button.type = 'button';
                          button.textContent = 'Continue with Google';
                          button.addEventListener('click', () => {
                            window.__googleCallback({credential: 'g'.repeat(160)});
                          });
                          container.appendChild(button);
                        },
                        disableAutoSelect() {}
                      }}};
                    """,
                ),
            )

            def brain_route(route):
                request = route.request
                if request.method == "OPTIONS":
                    route.fulfill(status=204, headers=_cors_headers(origin))
                    return
                calls[request.url] = {
                    "method": request.method,
                    "headers": request.headers,
                    "body": json.loads(request.post_data or "{}"),
                }
                if request.url.endswith("/auth/google"):
                    route.fulfill(
                        status=200,
                        headers={
                            **_cors_headers(origin),
                            "Set-Cookie": (
                                "browser_session=signed-session; Path=/; "
                                "HttpOnly; SameSite=Lax"
                            ),
                        },
                        body=json.dumps({
                            "status": "authenticated",
                            "user": {
                                "person_id": "server-issued-person-id",
                                "email": "verified@example.com",
                                "name": "Verified User",
                                "picture": "",
                            },
                            "csrf_token": "session-csrf-token-" + ("c" * 32),
                            "expires_at": 4_102_444_800,
                        }),
                    )
                    return
                route.fulfill(
                    status=200,
                    headers={
                        **_cors_headers(origin),
                        "Set-Cookie": (
                            "browser_session=; Path=/; Max-Age=0; "
                            "HttpOnly; SameSite=Lax"
                        ),
                    },
                    body=json.dumps({"status": "signed_out"}),
                )

            def career_route(route):
                request = route.request
                if request.method == "OPTIONS":
                    route.fulfill(status=204, headers=_cors_headers(origin))
                    return
                calls[request.url] = {
                    "method": request.method,
                    "headers": request.headers,
                    "body": json.loads(request.post_data or "{}"),
                }
                route.fulfill(
                    status=200,
                    headers=_cors_headers(origin),
                    body=json.dumps({"status": "ok"}),
                )

            page.route("http://localhost:8000/auth/**", brain_route)
            page.route("http://localhost:8001/career-dna/outcomes", career_route)
            page.goto(f"{origin}/index.html", wait_until="load")
            page.evaluate(
                "async () => { if(_authBootstrapPromise) await _authBootstrapPromise; }"
            )
            page.evaluate(
                """
                () => {
                  localStorage.setItem('starity_access_token', 'stale-local-token');
                  sessionStorage.setItem('starity_access_token', 'stale-session-token');
                  _authConfig = {
                    google_enabled: true,
                    google_client_id: 'test-client.apps.googleusercontent.com',
                    auth_required: true,
                    demo_login_enabled: false,
                    csrf_token: 'login-csrf-token-' + 'l'.repeat(32)
                  };
                  _configureAuthControls();
                  showAuth('signin');
                }
                """
            )

            auth_layout = page.evaluate(
                """
                () => {
                  const card = document.querySelector('#page-auth .auth-card');
                  const google = document.getElementById('google-signin-button');
                  const cardRect = card.getBoundingClientRect();
                  const googleRect = google.getBoundingClientRect();
                  return {
                    viewportWidth: window.innerWidth,
                    scrollWidth: document.documentElement.scrollWidth,
                    cardLeft: cardRect.left,
                    cardRight: cardRect.right,
                    googleLeft: googleRect.left,
                    googleRight: googleRect.right
                  };
                }
                """
            )
            assert auth_layout["scrollWidth"] <= auth_layout["viewportWidth"]
            assert auth_layout["cardLeft"] >= 0
            assert auth_layout["cardRight"] <= auth_layout["viewportWidth"] + 1
            assert auth_layout["googleLeft"] >= auth_layout["cardLeft"]
            assert auth_layout["googleRight"] <= auth_layout["cardRight"] + 1
            page.screenshot(path=str(signin_screenshot), full_page=True)
            page.get_by_role("button", name="Continue with Google").click()
            page.locator("#page-ob1.active").wait_for()

            assert page.evaluate("() => _personId()") == "server-issued-person-id"
            assert page.evaluate("() => _user.email") == "verified@example.com"
            assert page.evaluate(
                "() => localStorage.getItem('starity_person_id')"
            ) == "server-issued-person-id"
            assert page.evaluate(
                "() => localStorage.getItem('starity_access_token')"
            ) is None
            assert page.evaluate(
                "() => sessionStorage.getItem('starity_access_token')"
            ) is None
            assert page.locator("#auth-demo-form").is_hidden()
            google_call = calls["http://localhost:8000/auth/google"]
            assert google_call["body"]["csrf_token"].startswith("login-csrf-token-")
            assert google_call["body"]["credential"] == "g" * 160

            result = page.evaluate(
                """
                async () => {
                  const response = await API.dna('/career-dna/outcomes', {
                    method: 'POST',
                    headers: {'Content-Type':'application/json'},
                    body: JSON.stringify({
                      person_id: _personId(),
                      application_id: 'app-1',
                      outcome_type: 'applied',
                      company: 'Example',
                      job_title: 'Engineer'
                    })
                  });
                  return response.json();
                }
                """
            )
            assert result == {"status": "ok"}
            career_call = calls["http://localhost:8001/career-dna/outcomes"]
            assert career_call["body"]["person_id"] == "server-issued-person-id"
            assert career_call["headers"]["x-csrf-token"].startswith(
                "session-csrf-token-"
            )
            assert "browser_session=signed-session" in career_call["headers"].get(
                "cookie",
                "",
            )

            page.screenshot(path=str(screenshot), full_page=True)
            assert page.evaluate("() => signOutUser()") is True
            logout_call = calls["http://localhost:8000/auth/logout"]
            assert logout_call["headers"]["x-csrf-token"].startswith(
                "session-csrf-token-"
            )
            assert page.evaluate("() => _user") is None
            assert page.evaluate("() => _sessionAuthenticated") is False
            browser.close()


def test_recruiter_deep_link_does_not_poison_generic_google_sign_in():
    sync_api = _require_browser_tests()

    with _serve_ui() as origin:
        with sync_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.route(
                "https://accounts.google.com/gsi/client",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/javascript",
                    body="""
                      window.google = {accounts:{id:{
                        initialize() {},
                        renderButton(container) {
                          const button = document.createElement('button');
                          button.textContent = 'Continue with Google';
                          container.appendChild(button);
                        },
                        disableAutoSelect() {}
                      }}};
                    """,
                ),
            )

            def auth_route(route):
                request = route.request
                if request.method == "OPTIONS":
                    route.fulfill(status=204, headers=_cors_headers(origin))
                    return
                if request.url.endswith("/auth/config"):
                    route.fulfill(
                        status=200,
                        headers=_cors_headers(origin),
                        body=json.dumps({
                            "google_enabled": True,
                            "google_client_id": (
                                "test-client.apps.googleusercontent.com"
                            ),
                            "auth_required": True,
                            "demo_login_enabled": False,
                            "csrf_token": "login-csrf-" + ("x" * 32),
                        }),
                    )
                    return
                route.fulfill(
                    status=401,
                    headers=_cors_headers(origin),
                    body=json.dumps({"detail": "authentication required"}),
                )

            page.route("http://localhost:8000/auth/**", auth_route)
            page.goto(f"{origin}/index.html#recruiter", wait_until="load")
            page.locator("#page-auth.active").wait_for()
            assert page.locator("#google-signin-button").is_hidden()

            page.get_by_text("Back to home", exact=False).click()
            page.locator("#page-landing .btn-ghost").filter(
                has_text="Sign in"
            ).first.click()

            assert page.evaluate("() => _pendingRole") is None
            assert page.locator("#page-auth .auth-role-bar").count() == 0
            assert page.locator("#google-signin-button").is_visible()
            browser.close()


def test_pending_auth_bootstrap_preserves_open_generic_sign_in():
    sync_api = _require_browser_tests()

    with _serve_ui() as origin:
        with sync_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.add_init_script(
                """
                window.__resolveAuthMe = null;
                window.fetch = async (url) => {
                  const target = String(url);
                  if(target.endsWith('/auth/config')) {
                    return {
                      ok: true,
                      json: async () => ({
                        google_enabled: false,
                        google_client_id: '',
                        auth_required: true,
                        demo_login_enabled: false,
                        csrf_token: 'login-csrf-' + 'x'.repeat(32)
                      })
                    };
                  }
                  if(target.endsWith('/auth/me')) {
                    return new Promise((resolve) => {
                      window.__resolveAuthMe = () => resolve({
                        ok: false,
                        status: 401,
                        json: async () => ({detail: 'authentication required'})
                      });
                    });
                  }
                  throw new Error('Unexpected request: ' + target);
                };
                """
            )
            page.route("https://accounts.google.com/**", lambda route: route.abort())
            page.goto(f"{origin}/index.html", wait_until="domcontentloaded")
            page.wait_for_function("() => typeof window.__resolveAuthMe === 'function'")

            page.evaluate("() => showAuth('signin')")
            page.locator("#page-auth.active").wait_for()
            page.evaluate("() => window.__resolveAuthMe()")
            page.evaluate(
                """
                async () => {
                  await _authBootstrapPromise;
                  await new Promise(resolve => setTimeout(resolve, 0));
                }
                """
            )

            assert page.locator("#page-auth.active").count() == 1
            assert page.locator("#auth-title").inner_text() == "Welcome back"
            browser.close()


def test_failed_logout_preserves_session_and_shows_visible_error():
    sync_api = _require_browser_tests()

    with _serve_ui() as origin:
        with sync_api.sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            page.route("https://accounts.google.com/**", lambda route: route.abort())
            page.goto(f"{origin}/index.html", wait_until="domcontentloaded")
            page.evaluate(
                "async () => { if(_authBootstrapPromise) await _authBootstrapPromise; }"
            )
            result = page.evaluate(
                """
                async () => {
                  window.fetch = async () => ({
                    ok: false,
                    status: 503,
                    json: async () => ({detail: 'temporary sign-out failure'})
                  });
                  _sessionAuthenticated = true;
                  _user = {
                    name: 'Verified User',
                    email: 'verified@example.com',
                    role: 'seeker',
                    personId: 'server-issued-person-id'
                  };
                  StarityAPI.setCSRFToken('session-csrf-token');
                  showPage('page-ob1');
                  const signedOut = await signOutUser();
                  return {
                    signedOut,
                    email: _user?.email || '',
                    authenticated: _sessionAuthenticated,
                    page: document.querySelector('.page.active')?.id || ''
                  };
                }
                """
            )

            assert result == {
                "signedOut": False,
                "email": "verified@example.com",
                "authenticated": True,
                "page": "page-ob1",
            }
            assert "temporary sign-out failure" in page.locator(".toast").inner_text()
            browser.close()


def test_our_google_button_waits_until_googles_did_not_draw():
    """Both used to be visible at once for a second and a half on every load.

    _initGoogleSignin runs on DOMContentLoaded, so Google's own button renders
    straight away; ours started visible and hid itself 1500ms later. Two
    identical "Continue with Google" buttons stacked, then one disappeared.
    """
    import pathlib

    page = (
        pathlib.Path(__file__).resolve().parents[1]
        / "ui" / "product" / "signup.html"
    ).read_text(encoding="utf-8")

    assert 'id="google-fallback" onclick="handleGoogleSignup()" hidden' in page
    assert "fallback.hidden = container.childElementCount > 0" in page
    # A visitor Google cannot serve still needs something to click.
    assert "if (fallback) fallback.hidden = false;" in page


def _signup_source():
    import pathlib

    return (
        pathlib.Path(__file__).resolve().parents[1]
        / "ui" / "product" / "signup.html"
    ).read_text(encoding="utf-8")


def test_the_synthesis_steps_report_work_instead_of_performing_it():
    """They advanced on a timer and all five ticked green by 5400ms.

    Wired to nothing: they reported success whether or not the work behind them
    ran, or failed.
    """
    page = _signup_source()

    assert "animateProgress" not in page
    assert "function markStep" in page
    assert "async function runStep" in page
    # Each enrichment read ticks its own step.
    assert page.count("await runStep(") == 3


def test_no_step_claims_a_score_is_computed():
    """Nothing computes a Career DNA score.

    The profile on the other side of this screen leaves every such tile empty
    for that reason, so a green tick saying it had been scored was the last
    thing a person saw before reading "Not scored".
    """
    import re

    # The comment above the step list explains what was removed and why, so
    # look at what ships rather than at what the file says about it.
    shipped = re.sub(r"<!--.*?-->", "", _signup_source(), flags=re.DOTALL)

    assert "Computing Career DNA scores" not in shipped
    assert "Reading your Career DNA" in shipped


def test_the_screen_promises_no_duration_it_cannot_keep():
    """The animation ended at 5.4s, the redirect at 6s, and the real ingest is
    neither."""
    page = _signup_source()

    assert "This takes about 15 seconds" not in page


def test_the_redirect_waits_for_the_work_with_a_backstop():
    """It used to fire on a fixed six-second timer whatever happened below it.

    A stalled read must still not trap anyone on this screen, so the timer
    survives as the backstop rather than as the trigger.
    """
    page = _signup_source()

    assert "var backstop = setTimeout(leave, 15000);" in page
    assert "clearTimeout(backstop);" in page
