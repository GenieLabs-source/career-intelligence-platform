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
                """
                () => {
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
            page.locator("#page-role.active").wait_for()

            assert page.evaluate("() => _personId()") == "server-issued-person-id"
            assert page.evaluate("() => _user.email") == "verified@example.com"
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
            page.evaluate("() => signOutUser()")
            page.wait_for_timeout(100)
            logout_call = calls["http://localhost:8000/auth/logout"]
            assert logout_call["headers"]["x-csrf-token"].startswith(
                "session-csrf-token-"
            )
            assert page.evaluate("() => _user") is None
            assert page.evaluate("() => _sessionAuthenticated") is False
            browser.close()
