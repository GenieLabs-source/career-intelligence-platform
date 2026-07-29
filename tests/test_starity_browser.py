from __future__ import annotations

import http.server
import os
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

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


def test_signup_upload_grounds_discovery_in_committed_career_dna():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(f"{base_url}/signup.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            async () => {
              const calls = [];
              window.fetch = async (url, options = {}) => {
                const parsedBody = options.body instanceof FormData
                  ? Object.fromEntries(options.body.entries())
                  : options.body ? JSON.parse(options.body) : null;
                calls.push({url: String(url), body: parsedBody});
                if (String(url).endsWith('/career-dna/ingest/resume/reserve')) {
                  return {ok: true, json: async () => ({upload_order: 7})};
                }
                if (String(url).endsWith('/career-dna/ingest/resume/upload')) {
                  return {ok: true, json: async () => ({status: 'success'})};
                }
                if (String(url).includes('/career-dna/profile/')) {
                  return {
                    ok: true,
                    json: async () => ({
                      roles: [
                        {
                          id: 'role-staff',
                          title_raw: 'Staff Engineer',
                          company: 'Acme',
                          sequence: 1
                        },
                        {
                          id: 'role-platform',
                          title: 'Platform Engineer',
                          company: 'Beta Labs',
                          sequence: 2
                        },
                        {
                          id: 'role-intern',
                          title_canonical: 'Engineering Intern',
                          employer: 'Gamma',
                          sequence: 3
                        }
                      ],
                      achievements: [
                        {
                          description: 'Reduced platform latency by 40%',
                          role_id: 'role-staff',
                          role_title: 'Staff Engineer',
                          in_role_sequence: 1
                        },
                        {
                          description: 'Built a self-service delivery platform',
                          in_role_sequence: 2
                        }
                      ],
                      skills: [{name: 'Distributed Systems'}],
                      education: []
                    })
                  };
                }
                if (String(url).includes('/career-dna/narrative/')) {
                  return {
                    ok: true,
                    json: async () => ({narrative: 'Canonical graph narrative'})
                  };
                }
                if (String(url).endsWith('/career-dna/discovery/start')) {
                  return {
                    ok: true,
                    json: async () => ({
                      session_id: 'discovery-1',
                      message: 'Grounded first question'
                    })
                  };
                }
                return {ok: true, json: async () => ({})};
              };
              currentFile = new File(
                ['A sufficiently long test resume body for browser contract testing.'],
                'test-resume.txt',
                {type: 'text/plain'}
              );
              localStorage.setItem('starity_person_id', 'person-browser-1');
              localStorage.setItem('starity_career_dna', JSON.stringify({
                risk_tolerance: 8,
                custom_answer: {work_mode: 'remote-first'}
              }));
              await startCareerAnalysis();
              loadBullets();
              startDiscoverySession();
              await new Promise(resolve => setTimeout(resolve, 50));
              return {
                calls,
                bullets: ivBullets,
                sidebarRoles: Array.from(
                  document.querySelectorAll('#iv-bullets .iv-b-role'),
                  element => element.textContent
                ),
                sessionId: ivSessionId,
                messages: document.getElementById('iv-messages')?.innerText || ''
              };
            }
            """
        )
        browser.close()

    upload = next(
        call for call in result["calls"]
        if call["url"].endswith("/career-dna/ingest/resume/upload")
    )
    discovery = next(
        call for call in result["calls"]
        if call["url"].endswith("/career-dna/discovery/start")
    )
    assert upload["body"]["upload_order"] == "7"
    assert discovery["body"]["career_dna_summary"] == "Canonical graph narrative"
    assert discovery["body"]["onboarding_answers"] == {
        "risk_tolerance": 8,
        "custom_answer": {"work_mode": "remote-first"},
    }
    assert result["bullets"] == [
        {
            "role": "Staff Engineer @ Acme",
            "text": "Reduced platform latency by 40%",
        },
        {
            "role": "Platform Engineer @ Beta Labs",
            "text": "Built a self-service delivery platform",
        },
        {
            "role": "Engineering Intern @ Gamma",
            "text": "Role found in your resume",
        },
    ]
    assert result["sidebarRoles"] == [
        "Staff Engineer @ Acme",
        "Platform Engineer @ Beta Labs",
        "Engineering Intern @ Gamma",
    ]
    assert result["sessionId"] == "discovery-1"
    assert "Grounded first question" in result["messages"]


def test_signup_discovery_failure_is_explicit_and_has_no_scripted_ai_fallback():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(f"{base_url}/signup.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            async () => {
              window.fetch = async (url) => {
                if (String(url).includes('/career-dna/narrative/')) {
                  return {ok: true, json: async () => ({narrative: ''})};
                }
                if (String(url).endsWith('/career-dna/discovery/start')) {
                  return {ok: false, status: 503, json: async () => ({})};
                }
                return {ok: true, json: async () => ({})};
              };
              localStorage.setItem('starity_person_id', 'failure-person');
              document.getElementById('phase2').style.display = 'block';
              startDiscoverySession();
              await new Promise(resolve => setTimeout(resolve, 50));
              return {
                sessionId: ivSessionId,
                messages: document.getElementById('iv-messages').innerText,
                hasLocalFallback: typeof window.respondLocally === 'function'
              };
            }
            """
        )
        browser.close()

    assert result["sessionId"] is None
    assert "Career discovery could not start." in result["messages"]
    assert result["hasLocalFallback"] is False


def test_signup_discovery_message_http_failure_restores_answer_for_retry():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(f"{base_url}/signup.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            async () => {
              window.fetch = async () => ({
                ok: false,
                status: 503,
                json: async () => ({detail: 'provider unavailable'})
              });
              document.getElementById('phase2').style.display = 'block';
              ivSessionId = 'discovery-message-failure';
              const input = document.getElementById('iv-input');
              input.value = 'I reduced latency by 40%';
              sendMessage();
              await new Promise(resolve => setTimeout(resolve, 50));
              return {
                input: input.value,
                processing: ivIsProcessing,
                messages: document.getElementById('iv-messages').innerText
              };
            }
            """
        )
        browser.close()

    assert result["input"] == "I reduced latency by 40%"
    assert result["processing"] is False
    assert "Your answer was not saved." in result["messages"]
    assert "Retry" in result["messages"]


def test_api_client_ignores_nonlocal_demo_override_and_blocks_token_exfiltration():
    sync_api = _require_browser_tests()
    api_client = (
        Path(__file__).resolve().parents[1] / "ui" / "starity-api.js"
    ).read_bytes()

    def serve_harness(route):
        path = urlparse(route.request.url).path
        if path == "/starity-api.js":
            route.fulfill(
                body=api_client,
                content_type="application/javascript",
            )
            return
        route.fulfill(
            body=(
                "<!doctype html><script>"
                "localStorage.setItem('gc_api','https://untrusted.example');"
                "sessionStorage.setItem('starity_access_token','oidc-secret');"
                "</script><script src='/starity-api.js'></script>"
            ),
            content_type="text/html",
        )

    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.route("https://app.starity.test/**", serve_harness)
        page.goto(
            "https://app.starity.test/security-harness?demo=1",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              const calls = [];
              window.fetch = async (url, options = {}) => {
                calls.push({
                  url: String(url),
                  authorization: options.headers?.Authorization || '',
                  personId: options.headers?.['X-Person-Id'] || ''
                });
                return {ok: true, status: 200, json: async () => ({})};
              };
              let blockedError = '';
              try {
                await StarityAPI.request(
                  'https://untrusted.example/collect',
                  {headers: {Authorization: 'Bearer caller-secret'}}
                );
              } catch (error) {
                blockedError = error.message;
              }
              await StarityAPI.request(
                StarityAPI.base('brain') + '/health',
                {headers: {'X-Person-Id': 'caller-controlled-person'}}
              );
              return {
                base: StarityAPI.base('brain'),
                isLocalDemo: StarityAPI.isLocalDemo(),
                blockedError,
                calls
              };
            }
            """
        )
        browser.close()

    assert result["base"] == "https://app.starity.test/api/brain"
    assert result["isLocalDemo"] is False
    assert result["blockedError"] == "Blocked untrusted API endpoint"
    assert result["calls"] == [
        {
            "url": "https://app.starity.test/api/brain/auth/me",
            "authorization": "Bearer oidc-secret",
            "personId": "",
        },
        {
            "url": "https://app.starity.test/api/brain/health",
            "authorization": "Bearer oidc-secret",
            "personId": "",
        }
    ]


def test_api_client_adds_local_demo_identity_only_on_loopback():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            async () => {
              localStorage.setItem(
                'jg_user',
                JSON.stringify({personId: 'local-browser-person'})
              );
              let captured = null;
              window.fetch = async (url, options = {}) => {
                captured = {
                  url: String(url),
                  personId: options.headers?.['X-Person-Id'] || ''
                };
                return {ok: true, status: 200, json: async () => ({})};
              };
              await StarityAPI.request(StarityAPI.base('brain') + '/health');
              return captured;
            }
            """
        )
        browser.close()

    assert result == {
        "url": "http://localhost:8000/health",
        "personId": "local-browser-person",
    }


def test_signout_clears_browser_identity_and_credentials():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            () => {
              const identityKeys = [
                'gc_account',
                'gc_uid',
                'pay_uid',
                'starity_access_token',
                'starity_career_dna',
                'starity_person_id',
                'starity_phase1_summary',
                'starity_user'
              ];
              identityKeys.forEach(key => {
                localStorage.setItem(key, 'local-secret');
                sessionStorage.setItem(key, 'session-secret');
              });
              localStorage.setItem('jg_user', '{"personId":"person-1"}');
              sessionStorage.setItem('jg_transient', 'person-1');
              localStorage.setItem('gc_api', 'http://localhost:8000');
              signOutUser();
              return {
                local: identityKeys.concat(['jg_user']).map(
                  key => localStorage.getItem(key)
                ),
                session: identityKeys.concat(['jg_transient']).map(
                  key => sessionStorage.getItem(key)
                ),
                api: localStorage.getItem('gc_api')
              };
            }
            """
        )
        browser.close()

    assert result["local"] == [None] * 9
    assert result["session"] == [None] * 9
    assert result["api"] == "http://localhost:8000"


def test_standalone_settings_deletion_clears_local_and_session_identity():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script(
            """
            localStorage.setItem('starity_person_id', 'settings-delete-person');
            localStorage.setItem('starity_access_token', 'local-token');
            localStorage.setItem('starity_career_dna', '{"private":true}');
            localStorage.setItem('gc_api', 'http://localhost:8000');
            sessionStorage.setItem('starity_person_id', 'settings-delete-person');
            sessionStorage.setItem('starity_access_token', 'session-token');
            window.fetch = async () => ({
              ok: true,
              status: 200,
              json: async () => ({
                status: 'deleted',
                plan: 'free',
                usage: {}
              })
            });
            """
        )
        page.goto(f"{base_url}/settings.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            async () => {
              const confirm = document.getElementById('confirmEmail');
              confirm.value = 'settings-delete-person';
              confirm.dispatchEvent(new Event('input', {bubbles: true}));
              document.getElementById('confirmDelete').click();
              await new Promise(resolve => setTimeout(resolve, 80));
              return {
                localPerson: localStorage.getItem('starity_person_id'),
                localToken: localStorage.getItem('starity_access_token'),
                localDna: localStorage.getItem('starity_career_dna'),
                sessionPerson: sessionStorage.getItem('starity_person_id'),
                sessionToken: sessionStorage.getItem('starity_access_token'),
                api: localStorage.getItem('gc_api')
              };
            }
            """
        )
        browser.close()

    assert result == {
        "localPerson": None,
        "localToken": None,
        "localDna": None,
        "sessionPerson": None,
        "sessionToken": None,
        "api": "http://localhost:8000",
    }


def test_roadmap_logout_clears_local_and_session_identity():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script(
            """
            window.fetch = async () => ({
              ok: true,
              status: 200,
              json: async () => ({plans: [], sessions: []})
            });
            """
        )
        page.goto(f"{base_url}/roadmap.html", wait_until="domcontentloaded")
        page.evaluate(
            """
            () => {
              localStorage.setItem('starity_person_id', 'roadmap-person');
              localStorage.setItem('starity_access_token', 'local-token');
              localStorage.setItem('gc_api', 'http://localhost:8000');
              sessionStorage.setItem('starity_person_id', 'roadmap-person');
              sessionStorage.setItem('starity_access_token', 'session-token');
            }
            """
        )
        page.locator("#logout").click()
        page.wait_for_url(f"{base_url}/index.html")
        result = page.evaluate(
            """
            () => ({
              localPerson: localStorage.getItem('starity_person_id'),
              localToken: localStorage.getItem('starity_access_token'),
              sessionPerson: sessionStorage.getItem('starity_person_id'),
              sessionToken: sessionStorage.getItem('starity_access_token'),
              api: localStorage.getItem('gc_api')
            })
            """
        )
        browser.close()

    assert result == {
        "localPerson": None,
        "localToken": None,
        "sessionPerson": None,
        "sessionToken": None,
        "api": "http://localhost:8000",
    }


@pytest.mark.parametrize(
    ("method", "expected_csrf"),
    [
        ("GET", ""),
        ("POST", "restored-session-csrf"),
    ],
)
def test_standalone_page_restores_session_before_request(method, expected_csrf):
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(f"{base_url}/roadmap.html", wait_until="domcontentloaded")
        page.wait_for_timeout(100)
        calls = page.evaluate(
            """
            async (method) => {
              StarityAPI.clearIdentity();
              StarityAPI.clearSession();
              sessionStorage.setItem('starity_session_hint', '1');
              localStorage.setItem('starity_access_token', 'stale-bearer');
              const observed = [];
              window.fetch = async (url, options = {}) => {
                observed.push({
                  url: String(url),
                  method: options.method || 'GET',
                  csrf: (options.headers || {})['X-CSRF-Token'] || '',
                  authorization: (options.headers || {}).Authorization || ''
                });
                if(String(url).endsWith('/auth/me')) {
                  return {
                    ok: true,
                    json: async () => ({
                      authenticated: true,
                      csrf_token: 'restored-session-csrf'
                    })
                  };
                }
                return {ok: true, json: async () => ({status: 'ok'})};
              };
              await StarityAPI.request('http://localhost:8000/protected', {
                method,
                headers: {'Content-Type':'application/json'},
                body: '{}'
              });
              return observed;
            }
            """,
            method,
        )
        browser.close()

    assert calls == [
        {
            "url": "http://localhost:8000/auth/me",
            "method": "GET",
            "csrf": "",
            "authorization": "Bearer stale-bearer",
        },
        {
            "url": "http://localhost:8000/protected",
            "method": method,
            "csrf": expected_csrf,
            "authorization": "",
        },
    ]


def test_coach_plan_renders_ai_fields_as_text():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.goto(
            f"{base_url}/coach-test.html?demo=1",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              window.coachXssExecuted = false;
              window.fetch = async () => ({
                ok: true,
                status: 200,
                json: async () => ({
                  plan: {
                    title: '<img src=x onerror="window.coachXssExecuted=true">',
                    horizon: '90 days',
                    summary: '<svg onload="window.coachXssExecuted=true"></svg>',
                    action_points: [{
                      title: '<script>window.coachXssExecuted=true</script>',
                      why: '<img src=x onerror="window.coachXssExecuted=true">',
                      due_date: '<svg onload="window.coachXssExecuted=true"></svg>'
                    }]
                  }
                })
              });
              document.getElementById('buildPlan').click();
              await new Promise(resolve => setTimeout(resolve, 50));
              const plan = document.getElementById('plan');
              return {
                text: plan.innerText,
                images: plan.querySelectorAll('img').length,
                scripts: plan.querySelectorAll('script').length,
                svgs: plan.querySelectorAll('svg').length,
                executed: window.coachXssExecuted
              };
            }
            """
        )
        browser.close()

    assert "<img src=x" in result["text"]
    assert "<script>" in result["text"]
    assert result["images"] == 0
    assert result["scripts"] == 0
    assert result["svgs"] == 0
    assert result["executed"] is False


def test_api_client_supports_explicit_trusted_production_api_injection():
    sync_api = _require_browser_tests()
    api_client = (
        Path(__file__).resolve().parents[1] / "ui" / "starity-api.js"
    ).read_bytes()

    def serve_harness(route):
        path = urlparse(route.request.url).path
        if path == "/starity-api.js":
            route.fulfill(
                body=api_client,
                content_type="application/javascript",
            )
            return
        route.fulfill(
            body=(
                "<!doctype html><script>"
                "window.STARITY_CONFIG={"
                "brainApi:'https://api.starity.test/v1',"
                "trustedApiOrigins:['https://api.starity.test']};"
                "sessionStorage.setItem('starity_access_token','oidc-secret');"
                "</script><script src='/starity-api.js'></script>"
            ),
            content_type="text/html",
        )

    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.route("https://app.starity.test/**", serve_harness)
        page.goto(
            "https://app.starity.test/security-harness",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let captured = null;
              window.fetch = async (url, options = {}) => {
                captured = {
                  url: String(url),
                  authorization: options.headers?.Authorization || ''
                };
                return {ok: true, status: 200, json: async () => ({})};
              };
              await StarityAPI.request(StarityAPI.base('brain') + '/health');
              return {base: StarityAPI.base('brain'), captured};
            }
            """
        )
        browser.close()

    assert result == {
        "base": "https://api.starity.test/v1",
        "captured": {
            "url": "https://api.starity.test/v1/health",
            "authorization": "Bearer oidc-secret",
        },
    }


def test_api_client_rejects_non_loopback_override_on_localhost():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script(
            "localStorage.setItem('gc_api','https://untrusted.example');"
        )
        page.route("https://**/*", lambda route: route.abort())
        page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            () => ({
              base: StarityAPI.base('brain'),
              isLocalDemo: StarityAPI.isLocalDemo()
            })
            """
        )
        browser.close()

    assert result == {
        "base": "http://localhost:8000",
        "isLocalDemo": True,
    }


def test_resume_derived_sidebar_values_render_as_text():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.route("https://**/*", lambda route: route.abort())
        page.goto(f"{base_url}/signup.html", wait_until="domcontentloaded")
        result = page.evaluate(
            """
            async () => {
              window.resumeXssExecuted = false;
              ivBullets = [{
                role: '<img src=x onerror="window.resumeXssExecuted=true">',
                text: '<svg onload="window.resumeXssExecuted=true">achievement</svg>'
              }];
              loadBullets();
              await new Promise(resolve => setTimeout(resolve, 20));
              const sidebar = document.getElementById('iv-bullets');
              return {
                text: sidebar.innerText,
                images: sidebar.querySelectorAll('img').length,
                svgs: sidebar.querySelectorAll('svg').length,
                executed: window.resumeXssExecuted
              };
            }
            """
        )
        browser.close()

    assert "<img src=x" in result["text"]
    assert "<svg onload=" in result["text"]
    assert result["images"] == 0
    assert result["svgs"] == 0
    assert result["executed"] is False


def test_settings_shows_usage_unavailable_after_api_failure():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.add_init_script(
            """
            localStorage.setItem('starity_person_id', 'settings-person');
            localStorage.setItem('gc_uid', 'settings-person');
            """
        )
        page.route("https://**/*", lambda route: route.abort())
        page.route(
            "http://localhost:8000/**",
            lambda route: route.fulfill(
                status=503,
                json={"detail": "billing unavailable"},
            ),
        )
        page.goto(f"{base_url}/settings.html", wait_until="domcontentloaded")
        page.locator("#usageRows[data-state=unavailable]").wait_for()
        result = page.evaluate(
            """
            () => ({
              plan: document.getElementById('planName').textContent,
              badge: document.getElementById('planBadge').textContent,
              values: ['uChat', 'uVoice', 'uRoad', 'uExpires'].map(
                id => document.getElementById(id).textContent
              )
            })
            """
        )
        browser.close()

    assert result == {
        "plan": "Unavailable",
        "badge": "UNAVAILABLE",
        "values": ["Unavailable"] * 4,
    }


def test_deployed_dashboard_local_authentication_fails_closed():
    sync_api = _require_browser_tests()
    ui_dir = Path(__file__).resolve().parents[1] / "ui"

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
        page = browser.new_page()
        page.add_init_script(
            """
            localStorage.setItem('jg_user', JSON.stringify({
              name: 'Stale Demo',
              email: 'stale@example.com',
              role: 'seeker'
            }));
            """
        )
        page.route("https://**/*", lambda route: route.abort())
        page.route("https://app.starity.test/**", serve_deployed_page)
        page.goto(
            "https://app.starity.test/index.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            () => {
              showAuth('signin');
              document.getElementById('auth-email').value = 'user@example.com';
              document.getElementById('auth-pass').value = 'not-a-real-login';
              authWithEmail();
              authWithLocalDemo();
              return {
                localDemo: IS_LOCAL_DEMO,
                activePage: document.querySelector('.page.active')?.id || '',
                userLoaded: _user !== null,
                error: document.getElementById('auth-err').textContent,
                emailDisabled: document.getElementById('auth-email').disabled,
                submitDisabled: document.getElementById(
                  'email-auth-button'
                ).disabled
              };
            }
            """
        )
        browser.close()

    assert result == {
        "localDemo": False,
        "activePage": "page-auth",
        "userLoaded": False,
        "error": "Sign-in is not configured for this deployment.",
        "emailDisabled": True,
        "submitDisabled": True,
    }


@pytest.mark.parametrize("fixture_page", ["profile.html", "resume.html", "analytics.html"])
def test_sample_report_pages_require_explicit_demo_mode(fixture_page: str):
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})

        page.goto(f"{base_url}/{fixture_page}", wait_until="domcontentloaded")
        page.wait_for_url(f"{base_url}/index.html")
        canonical_text = page.locator("body").inner_text()

        page.goto(
            f"{base_url}/{fixture_page}?demo=1",
            wait_until="domcontentloaded",
        )
        demo_url = page.url
        browser.close()

    assert "Sarah Mitchell" not in canonical_text
    assert demo_url == f"{base_url}/{fixture_page}?demo=1"


@pytest.mark.parametrize(
    "fixture_page",
    ["profile.html", "resume.html", "analytics.html", "coach-test.html"],
)
def test_deployed_sample_pages_reject_demo_query_parameter(fixture_page: str):
    sync_api = _require_browser_tests()
    ui_dir = Path(__file__).resolve().parents[1] / "ui"

    def serve_deployed_page(route):
        path = urlparse(route.request.url).path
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
        page = browser.new_page()
        page.route("https://**/*", lambda route: route.abort())
        page.route("https://app.starity.test/**", serve_deployed_page)
        page.goto(
            f"https://app.starity.test/{fixture_page}?demo=1",
            wait_until="domcontentloaded",
        )
        page.wait_for_url("https://app.starity.test/index.html")
        final_url = page.url
        browser.close()

    assert final_url == "https://app.starity.test/index.html"
