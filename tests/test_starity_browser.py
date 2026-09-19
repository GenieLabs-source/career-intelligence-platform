from __future__ import annotations

import base64
import hashlib
import http.server
import io
import os
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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


def test_signup_discovery_voice_control_starts_and_finalizes_provider_session():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        page.evaluate(
            """
            () => {
              personId = 'voice-person';
              ivSessionId = 'discovery-session';
              window.__voiceBrainCalls = [];
              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), window.location.href).pathname;
                const body = options.body ? JSON.parse(options.body) : null;
                window.__voiceBrainCalls.push({path, body});
                const payload = path.endsWith('/voice/session/start')
                  ? {
                      session_token: 'voice-token',
                      session_id: 'voice-session',
                      connection_url: 'wss://voice.example/session',
                      career_dna_summary: 'Grounded career context'
                    }
                  : {ok: true, usage_pending: false};
                return {
                  ok: true,
                  status: 200,
                  json: async () => payload
                };
              };
              window.loadInterviewVoiceClient = async () => ({
                Conversation: {
                  startSession: async (options) => {
                    window.__voiceProviderOptions = options;
                    return {
                      endSession: async () => {
                        window.__voiceProviderEnded =
                          (window.__voiceProviderEnded || 0) + 1;
                      }
                    };
                  }
                }
              });
              showPage('page-analysis');
              document.getElementById('phase2').style.display = 'block';
              setInterviewInputEnabled(true);
            }
            """
        )

        voice_mode = page.get_by_role("button", name="Voice", exact=True)
        assert voice_mode.is_enabled()
        voice_mode.click()
        assert voice_mode.get_attribute("aria-pressed") == "true"
        assert page.locator("#iv-input").is_hidden()

        microphone = page.get_by_role("button", name="Start voice conversation")
        assert microphone.is_visible()
        assert microphone.is_enabled()
        page.locator("#iv-mic").click()
        page.locator('#iv-mic[aria-label="End voice conversation"]').wait_for()

        connected = page.evaluate(
            """
            () => ({
              calls: window.__voiceBrainCalls,
              signedUrl: window.__voiceProviderOptions.signedUrl,
              dynamicMode: window.__voiceProviderOptions.dynamicVariables.mode,
              extraBodyMode: window.__voiceProviderOptions.customLlmExtraBody.mode,
              token: window.__voiceProviderOptions.dynamicVariables.session_token,
              label: document.getElementById('iv-mic').getAttribute('aria-label')
            })
            """
        )
        assert connected == {
            "calls": [
                {
                    "path": "/voice/session/start",
                    "body": {"user_id": "voice-person"},
                }
            ],
            "signedUrl": "wss://voice.example/session",
            "dynamicMode": "discovery",
            "extraBodyMode": "discovery",
            "token": "voice-token",
            "label": "End voice conversation",
        }

        page.locator("#iv-mic").click()
        page.evaluate("() => ivVoiceTeardownPromise")
        assert page.evaluate("window.__voiceBrainCalls[1]") == {
            "path": "/voice/session/end",
            "body": {
                "user_id": "voice-person",
                "session_token": "voice-token",
            },
        }
        assert page.evaluate("window.__voiceProviderEnded") == 1
        browser.close()


def test_signup_voice_to_text_waits_for_provider_and_backend_teardown():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        page.evaluate(
            """
            () => {
              personId = 'voice-transition-person';
              ivSessionId = 'discovery-session';
              window.__voiceBrainCalls = [];
              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), window.location.href).pathname;
                const body = options.body ? JSON.parse(options.body) : null;
                window.__voiceBrainCalls.push({path, body});
                if (path.endsWith('/voice/session/start')) {
                  return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                      session_token: 'transition-token',
                      session_id: 'voice-session',
                      connection_url: 'wss://voice.example/session'
                    })
                  };
                }
                if (path.endsWith('/voice/session/end')) {
                  return new Promise((resolve) => {
                    window.__resolveBackendEnd = () => {
                      window.__backendEndSettled = true;
                      resolve({
                        ok: true,
                        status: 200,
                        json: async () => ({ok: true})
                      });
                    };
                  });
                }
                throw new Error(`Unexpected request: ${path}`);
              };
              window.loadInterviewVoiceClient = async () => ({
                Conversation: {
                  startSession: async () => ({
                    endSession: () => new Promise((resolve) => {
                      window.__resolveProviderEnd = () => {
                        window.__providerEndSettled = true;
                        resolve();
                      };
                    })
                  })
                }
              });
              showPage('page-analysis');
              document.getElementById('phase2').style.display = 'block';
              setInterviewInputEnabled(true);
            }
            """
        )

        page.get_by_role("button", name="Voice", exact=True).click()
        page.locator("#iv-mic").click()
        page.locator('#iv-mic[aria-label="End voice conversation"]').wait_for()

        page.get_by_role("button", name="Text", exact=True).click()
        page.wait_for_function(
            "() => ivVoiceTransitioning && "
            "Boolean(window.__resolveProviderEnd) && Boolean(window.__resolveBackendEnd)"
        )
        assert page.locator("#iv-input").is_visible()
        assert page.locator("#iv-input").is_disabled()
        assert page.locator("#iv-send").is_disabled()
        assert all(
            page.locator(".iv-mode-btn").nth(index).is_disabled()
            for index in range(2)
        )

        # The JavaScript guards reject a programmatic send as well as a click.
        page.evaluate(
            """
            () => {
              document.getElementById('iv-input').value = 'must stay local';
              sendMessage();
            }
            """
        )
        assert page.locator("#iv-messages .iv-msg.user").count() == 0

        page.evaluate("() => window.__resolveProviderEnd()")
        page.wait_for_function("() => window.__providerEndSettled === true")
        assert page.evaluate("ivVoiceTransitioning") is True
        assert page.locator("#iv-input").is_disabled()

        page.evaluate("() => window.__resolveBackendEnd()")
        page.wait_for_function("() => ivVoiceTransitioning === false")
        assert page.locator("#iv-input").is_enabled()
        assert page.locator("#iv-send").is_enabled()
        assert all(
            page.locator(".iv-mode-btn").nth(index).is_enabled()
            for index in range(2)
        )
        end_calls = page.evaluate(
            "() => window.__voiceBrainCalls.filter(call => "
            "call.path.endsWith('/voice/session/end'))"
        )
        assert end_calls == [
            {
                "path": "/voice/session/end",
                "body": {
                    "user_id": "voice-transition-person",
                    "session_token": "transition-token",
                },
            }
        ]
        browser.close()


def test_signup_voice_to_text_cancels_a_hung_provider_start():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        page.evaluate(
            """
            () => {
              personId = 'voice-start-cancel-person';
              ivSessionId = 'discovery-session';
              window.__voiceBrainCalls = [];
              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), window.location.href).pathname;
                const body = options.body ? JSON.parse(options.body) : null;
                window.__voiceBrainCalls.push({path, body});
                const payload = path.endsWith('/voice/session/start')
                  ? {
                      session_token: 'hung-start-token',
                      session_id: 'voice-session',
                      connection_url: 'wss://voice.example/session'
                    }
                  : {ok: true};
                return {
                  ok: true,
                  status: 200,
                  json: async () => payload
                };
              };
              window.loadInterviewVoiceClient = async () => ({
                Conversation: {
                  startSession: () => {
                    window.__providerStartCalled = true;
                    return new Promise(() => {});
                  }
                }
              });
              showPage('page-analysis');
              document.getElementById('phase2').style.display = 'block';
              setInterviewInputEnabled(true);
            }
            """
        )

        page.get_by_role("button", name="Voice", exact=True).click()
        page.locator("#iv-mic").click()
        page.wait_for_function("() => window.__providerStartCalled === true")
        assert page.locator("#iv-mic").get_attribute("title") == (
            "Connecting to Starity voice"
        )

        page.get_by_role("button", name="Text", exact=True).click()
        page.wait_for_function("() => ivVoiceTransitioning === false")
        assert page.locator("#iv-input").is_enabled()
        assert page.locator("#iv-send").is_enabled()
        assert page.evaluate("ivVoiceProviderStartCancel") is None
        assert page.evaluate("ivVoiceStartPromise") is None
        assert page.evaluate(
            "() => window.__voiceBrainCalls.filter(call => "
            "call.path.endsWith('/voice/session/end'))"
        ) == [
            {
                "path": "/voice/session/end",
                "body": {
                    "user_id": "voice-start-cancel-person",
                    "session_token": "hung-start-token",
                },
            }
        ]
        browser.close()


def test_signup_late_provider_start_is_closed_after_cancellation():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              window.__lateProviderEnds = 0;
              let resolveStart;
              window.loadInterviewVoiceClient = async () => ({
                Conversation: {
                  startSession: () => new Promise((resolve) => {
                    resolveStart = resolve;
                  })
                }
              });
              const pending = _startInterviewVoiceProvider({
                signedUrl: 'wss://voice.example/session'
              });
              while (!resolveStart) await Promise.resolve();
              ivVoiceProviderStartCancel('test cancellation');
              const cancelled = await pending.then(
                () => false,
                error => error.voiceProviderStartCancelled === true
              );
              resolveStart({
                endSession: async () => { window.__lateProviderEnds += 1; }
              });
              await new Promise(resolve => setTimeout(resolve, 0));
              return {
                cancelled,
                providerEnds: window.__lateProviderEnds,
                cancelCleared: ivVoiceProviderStartCancel === null
              };
            }
            """
        )
        assert result == {
            "cancelled": True,
            "providerEnds": 1,
            "cancelCleared": True,
        }
        browser.close()


def test_signup_hung_voice_provider_is_bounded_and_can_reconnect():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        page.evaluate(
            """
            () => {
              personId = 'voice-reconnect-person';
              ivSessionId = 'discovery-session';
              IV_PROVIDER_END_TIMEOUT_MS = 25;
              window.__voiceBrainCalls = [];
              window.__providerStarts = 0;
              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), window.location.href).pathname;
                const body = options.body ? JSON.parse(options.body) : null;
                window.__voiceBrainCalls.push({path, body});
                const sequence = window.__voiceBrainCalls.filter(
                  call => call.path.endsWith('/voice/session/start')
                ).length;
                const payload = path.endsWith('/voice/session/start')
                  ? {
                      session_token: `voice-token-${sequence}`,
                      session_id: `voice-session-${sequence}`,
                      connection_url: 'wss://voice.example/session'
                    }
                  : {ok: true};
                return {
                  ok: true,
                  status: 200,
                  json: async () => payload
                };
              };
              window.loadInterviewVoiceClient = async () => ({
                Conversation: {
                  startSession: async () => {
                    window.__providerStarts += 1;
                    return {
                      endSession: () => window.__providerStarts === 1
                        ? new Promise(() => {})
                        : Promise.resolve()
                    };
                  }
                }
              });
              showPage('page-analysis');
              document.getElementById('phase2').style.display = 'block';
              setInterviewInputEnabled(true);
            }
            """
        )

        page.get_by_role("button", name="Voice", exact=True).click()
        page.locator("#iv-mic").click()
        page.locator('#iv-mic[aria-label="End voice conversation"]').wait_for()

        page.get_by_role("button", name="Text", exact=True).click()
        page.wait_for_function("() => ivVoiceTransitioning === false")
        assert page.locator("#iv-input").is_enabled()
        assert page.evaluate(
            "() => window.__voiceBrainCalls.filter(call => "
            "call.path.endsWith('/voice/session/end')).length"
        ) == 1

        page.get_by_role("button", name="Voice", exact=True).click()
        page.locator("#iv-mic").click()
        page.wait_for_function("() => window.__providerStarts === 2")
        page.locator('#iv-mic[aria-label="End voice conversation"]').wait_for()
        assert page.evaluate("ivVoiceTeardownPromise") is None
        browser.close()


def test_signup_upload_grounds_discovery_in_committed_career_dna():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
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
                  return {
                    ok: true,
                    json: async () => ({upload_order: 7, identity_epoch: 3})
                  };
                }
                if (String(url).endsWith('/career-dna/ingest/resume/upload')) {
                  return {ok: true, json: async () => ({status: 'ok'})};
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
                          description: 'Mentored six engineers through promotion',
                          role_id: 'role-staff',
                          role_title: 'Staff Engineer',
                          in_role_sequence: 1
                        },
                        {
                          description: 'Built a self-service delivery platform',
                          in_role_sequence: 2
                        },
                        {
                          description: 'Started a peer learning community',
                          role_title: 'Community Lead'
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
                'test-resume.docx',
                {type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}
              );
              localStorage.setItem('starity_person_id', 'person-browser-1');
              localStorage.setItem('starity_career_dna', JSON.stringify({
                risk_tolerance: 8,
                custom_answer: {work_mode: 'remote-first'}
              }));
              startCareerAnalysis();
              await resumePromise;
              loadBullets();
              startDiscoverySession();
              await new Promise(resolve => setTimeout(resolve, 50));
              const canonicalBullets = ivBullets.map(item => ({...item}));
              const canonicalSidebarRoles = Array.from(
                document.querySelectorAll('#iv-bullets .iv-b-role'),
                element => element.textContent
              );
              hydrateDiscoveryBullets({
                roles: [],
                achievements: [
                  {description: 'Preserved without a role', role_title: 'Legacy role'},
                  {description: 'Repeated evidence', role_title: 'Role A'},
                  {description: 'Repeated evidence', role_title: 'Role B'}
                ]
              });
              return {
                calls,
                bullets: canonicalBullets,
                sidebarRoles: canonicalSidebarRoles,
                noRoleBullets: ivBullets,
                noRoleSidebarTexts: Array.from(
                  document.querySelectorAll('#iv-bullets .iv-b-text'),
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
    assert upload["body"]["identity_epoch"] == "3"
    assert discovery["body"]["career_dna_summary"] == "Canonical graph narrative"
    # Only the explicit onboarding allowlist may leave browser storage. Arbitrary
    # cached keys can contain unrelated or sensitive UI state.
    assert discovery["body"]["onboarding_answers"] == {"risk_tolerance": 8}
    assert "custom_answer" not in discovery["body"]["onboarding_answers"]
    assert result["bullets"] == [
        {
            "role": "Staff Engineer @ Acme",
            "text": "Reduced platform latency by 40%",
        },
        {
            "role": "Staff Engineer @ Acme",
            "text": "Mentored six engineers through promotion",
        },
        {
            "role": "Platform Engineer @ Beta Labs",
            "text": "Built a self-service delivery platform",
        },
        {
            "role": "Engineering Intern @ Gamma",
            "text": "Role found in your resume",
        },
        {
            "role": "Community Lead",
            "text": "Started a peer learning community",
        },
    ]
    assert result["sidebarRoles"] == [
        "Staff Engineer @ Acme",
        "Staff Engineer @ Acme",
        "Platform Engineer @ Beta Labs",
        "Engineering Intern @ Gamma",
        "Community Lead",
    ]
    assert result["noRoleBullets"] == [
        {"role": "Legacy role", "text": "Preserved without a role"},
        {"role": "Role A", "text": "Repeated evidence"},
        {"role": "Role B", "text": "Repeated evidence"},
    ]
    assert result["noRoleSidebarTexts"] == [
        "Preserved without a role",
        "Repeated evidence",
        "Repeated evidence",
    ]
    assert result["sessionId"] == "discovery-1"
    assert "Grounded first question" in result["messages"]


def test_signup_rejects_resume_reservation_without_identity_epoch():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let uploadCalls = 0;
              window.fetch = async (url) => {
                const target = String(url);
                if (target.endsWith('/career-dna/ingest/resume/reserve')) {
                  return {ok: true, json: async () => ({upload_order: 7})};
                }
                if (target.endsWith('/career-dna/ingest/resume/upload')) {
                  uploadCalls += 1;
                  return {ok: true, json: async () => ({status: 'ok'})};
                }
                throw new Error(`Unexpected fetch ${url}`);
              };
              personId = 'missing-epoch-person';
              localStorage.setItem('starity_person_id', personId);
              currentFile = new File(
                ['A sufficiently long resume body for reservation validation.'],
                'resume.docx',
                {type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}
              );

              const outcome = await beginResumeUpload(1);
              return {outcome, uploadCalls, ready: resumeReady};
            }
            """
        )
        browser.close()

    assert result == {
        "outcome": {
            "ok": False,
            "message": "Resume upload reservation returned an invalid identity",
        },
        "uploadCalls": 0,
        "ready": False,
    }


def test_signup_resume_polling_recovers_transient_gaps_and_bounds_missing_jobs():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              const originalFetch = window.fetch;

              async function run(sequence, overrides = {}) {
                let calls = 0;
                let elapsed = 0;
                window.fetch = async () => {
                  const entry = sequence[Math.min(calls, sequence.length - 1)];
                  calls += 1;
                  if (entry.kind === 'network') {
                    throw new TypeError('temporary network failure');
                  }
                  if (entry.kind === 'invalid-json') {
                    return {
                      ok: true,
                      status: 200,
                      json: async () => { throw new SyntaxError('invalid JSON'); }
                    };
                  }
                  if (entry.kind === 'http') {
                    return {
                      ok: false,
                      status: entry.status,
                      json: async () => ({})
                    };
                  }
                  return {
                    ok: true,
                    status: 200,
                    json: async () => entry.body
                  };
                };

                const options = Object.assign({
                  timeoutMs: 50,
                  initialDelayMs: 1,
                  maxDelayMs: 1,
                  maxNoJobResponses: 2,
                  noJobGraceMs: 20,
                  now: () => elapsed,
                  sleep: async ms => { elapsed += ms; }
                }, overrides);
                try {
                  const job = await _awaitResumeIngest('poll-person', options);
                  return {outcome: 'resolved', job, calls, elapsed};
                } catch (error) {
                  return {
                    outcome: 'rejected',
                    message: error && error.message,
                    calls,
                    elapsed
                  };
                }
              }

              try {
                const recovered = await run([
                  {kind: 'network'},
                  {kind: 'http', status: 503},
                  {kind: 'invalid-json'},
                  {body: {status: 'no_job'}},
                  {body: {status: 'processing'}},
                  {body: {status: 'no_job'}},
                  {body: {status: 'ok', work_history: [{title: 'Engineer'}]}}
                ], {maxNoJobResponses: 1});
                const missingByCount = await run(
                  [{body: {status: 'no_job'}}],
                  {maxNoJobResponses: 2, noJobGraceMs: 100}
                );
                const missingByTime = await run(
                  [{body: {status: 'no_job'}}],
                  {maxNoJobResponses: 10, noJobGraceMs: 2}
                );
                const networkOutage = await run(
                  [{kind: 'network'}],
                  {timeoutMs: 3, maxNoJobResponses: 10}
                );
                const processingFailure = await run([
                  {
                    body: {
                      status: 'error',
                      message: 'The resume text could not be extracted.'
                    }
                  }
                ]);
                const unknownTerminal = await run([
                  {body: {status: 'failed'}}
                ]);
                const rejectedStatusCheck = await run([
                  {kind: 'http', status: 404}
                ]);
                const identityConflict = await run([
                  {kind: 'http', status: 409}
                ]);
                return {
                  recovered,
                  missingByCount,
                  missingByTime,
                  networkOutage,
                  processingFailure,
                  unknownTerminal,
                  rejectedStatusCheck,
                  identityConflict
                };
              } finally {
                window.fetch = originalFetch;
              }
            }
            """
        )
        browser.close()

    assert result["recovered"] == {
        "outcome": "resolved",
        "job": {"status": "ok", "work_history": [{"title": "Engineer"}]},
        "calls": 7,
        "elapsed": 7,
    }
    assert result["missingByCount"]["outcome"] == "rejected"
    assert result["missingByCount"]["calls"] == 3
    assert "lost track" in result["missingByCount"]["message"]
    assert result["missingByTime"]["outcome"] == "rejected"
    assert result["missingByTime"]["calls"] == 3
    assert "lost track" in result["missingByTime"]["message"]
    assert result["networkOutage"]["outcome"] == "rejected"
    assert result["networkOutage"]["calls"] == 3
    assert "status checks kept failing" in result["networkOutage"]["message"]
    assert result["processingFailure"] == {
        "outcome": "resolved",
        "job": {
            "status": "error",
            "message": "The resume text could not be extracted.",
        },
        "calls": 1,
        "elapsed": 1,
    }
    assert result["unknownTerminal"] == {
        "outcome": "resolved",
        "job": {"status": "failed"},
        "calls": 1,
        "elapsed": 1,
    }
    assert result["rejectedStatusCheck"]["outcome"] == "rejected"
    assert result["rejectedStatusCheck"]["calls"] == 1
    assert "HTTP 404" in result["rejectedStatusCheck"]["message"]
    assert result["identityConflict"]["outcome"] == "rejected"
    assert result["identityConflict"]["calls"] == 1
    assert "HTTP 409" in result["identityConflict"]["message"]


def test_signup_resume_retry_reuses_the_same_server_reservation():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let reserveCalls = 0;
              const uploads = [];
              window.fetch = async (url, options = {}) => {
                const target = String(url);
                if (target.includes('/career-dna/ingest/resume/reserve')) {
                  reserveCalls += 1;
                  return {
                    ok: true,
                    status: 200,
                    json: async () => ({upload_order: 7, identity_epoch: 3})
                  };
                }
                if (target.includes('/career-dna/ingest/resume/upload')) {
                  uploads.push({
                    uploadOrder: options.body.get('upload_order'),
                    identityEpoch: options.body.get('identity_epoch'),
                    retry: options.body.get('retry'),
                    filename: options.body.get('file').name
                  });
                  if (uploads.length === 1) {
                    return {
                      ok: false,
                      status: 503,
                      json: async () => ({detail: 'Temporary admission failure'})
                    };
                  }
                  return {
                    ok: true,
                    status: 200,
                    json: async () => ({status: 'ok', upload_order: 7})
                  };
                }
                throw new Error('Unexpected request: ' + target);
              };

              personId = 'person-retry';
              currentFile = new File(
                ['A resume body long enough for the mocked upload.'],
                'same-resume.pdf',
                {type: 'application/pdf'}
              );
              resumeReservation = null;
              resumeUploadVersion = 1;
              const first = await beginResumeUpload(1, false);
              resumeUploadVersion = 2;
              const second = await beginResumeUpload(2, true);
              return {reserveCalls, uploads, first, second};
            }
            """
        )
        browser.close()

    assert result["reserveCalls"] == 1
    assert result["uploads"] == [
        {
            "uploadOrder": "7",
            "identityEpoch": "3",
            "retry": "false",
            "filename": "same-resume.pdf",
        },
        {
            "uploadOrder": "7",
            "identityEpoch": "3",
            "retry": "true",
            "filename": "same-resume.pdf",
        },
    ]
    assert result["first"] == {"ok": False, "message": "Temporary admission failure"}
    assert result["second"] == {"ok": True}


def test_signup_concurrent_reserves_are_single_flight_and_stale_safe():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              const reserveBodies = [];
              const releaseReserve = [];
              const uploads = [];
              window.fetch = async (url, options = {}) => {
                const target = String(url);
                if (target.includes('/career-dna/ingest/resume/reserve')) {
                  const order = reserveBodies.length + 1;
                  reserveBodies.push(JSON.parse(options.body));
                  return await new Promise(resolve => {
                    releaseReserve.push(() => resolve({
                      ok: true,
                      status: 200,
                      json: async () => ({upload_order: order, identity_epoch: 3})
                    }));
                  });
                }
                if (target.includes('/career-dna/ingest/resume/upload')) {
                  uploads.push({
                    uploadOrder: options.body.get('upload_order'),
                    filename: options.body.get('file').name
                  });
                  return {
                    ok: true,
                    status: 200,
                    json: async () => ({status: 'ok'})
                  };
                }
                throw new Error('Unexpected request: ' + target);
              };

              async function waitForReserveCount(expected) {
                for (let attempt = 0; attempt < 100; attempt += 1) {
                  if (releaseReserve.length >= expected) return;
                  await new Promise(resolve => setTimeout(resolve, 0));
                }
                throw new Error('Reservation request did not start');
              }

              function select(file, uploadVersion) {
                resumeFileSelectionVersion += 1;
                currentFile = file;
                _clearResumeReservation();
                resumeUploadVersion = uploadVersion;
              }

              personId = 'single-flight-person';
              const firstFile = new File(
                ['concurrent resume bytes'],
                'concurrent.pdf',
                {type: 'application/pdf'}
              );
              select(firstFile, 1);
              const obsoleteAttempt = beginResumeUpload(1, false);
              resumeUploadVersion = 2;
              const currentAttempt = beginResumeUpload(2, false);
              await waitForReserveCount(1);
              releaseReserve[0]();
              const concurrentResults = await Promise.all([
                obsoleteAttempt,
                currentAttempt
              ]);

              const staleFile = new File(
                ['identical resume bytes'],
                'same-resume.pdf',
                {type: 'application/pdf'}
              );
              select(staleFile, 3);
              const staleAttempt = beginResumeUpload(3, false);
              await waitForReserveCount(2);

              const replacementFile = new File(
                ['identical resume bytes'],
                'same-resume.pdf',
                {type: 'application/pdf'}
              );
              select(replacementFile, 4);
              const replacementAttempt = beginResumeUpload(4, false);
              await waitForReserveCount(3);
              releaseReserve[2]();
              const replacementResult = await replacementAttempt;
              releaseReserve[1]();
              const staleResult = await staleAttempt;
              const fallbackFile = {
                arrayBuffer: async () => {
                  throw new Error('SubtleCrypto input unavailable');
                }
              };
              const fallbackKeys = await Promise.all([
                _idempotencyKeyForResume(fallbackFile),
                _idempotencyKeyForResume(fallbackFile)
              ]);

              return {
                reserveBodies,
                uploads,
                concurrentResults,
                replacementResult,
                staleResult,
                fallbackKeys,
                finalReservationOrder: resumeReservation && resumeReservation.upload_order
              };
            }
            """
        )
        browser.close()

    assert len(result["reserveBodies"]) == 3
    assert result["concurrentResults"] == [
        {
            "ok": False,
            "cancelled": True,
            "retryable": False,
            "message": "Resume upload was replaced",
        },
        {"ok": True},
    ]
    assert result["uploads"] == [
        {"uploadOrder": "1", "filename": "concurrent.pdf"},
        {"uploadOrder": "3", "filename": "same-resume.pdf"},
    ]
    assert result["replacementResult"] == {"ok": True}
    assert result["staleResult"] == {
        "ok": False,
        "cancelled": True,
        "retryable": False,
        "message": "Resume upload was replaced",
    }
    assert result["finalReservationOrder"] == 3
    expected_key = hashlib.sha256(b"identical resume bytes").hexdigest()
    assert result["reserveBodies"][1]["idempotency_key"] == expected_key
    assert result["reserveBodies"][2]["idempotency_key"] == expected_key
    assert result["fallbackKeys"][0] == result["fallbackKeys"][1]
    fallback_key = result["fallbackKeys"][0]
    assert len(fallback_key) == 36
    assert [fallback_key[index] for index in (8, 13, 18, 23)] == ["-"] * 4


def test_signup_partial_and_nonretryable_resume_states_do_not_unlock():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let terminal = null;
              let reserveCalls = 0;
              const uploads = [];
              window.fetch = async (url, options = {}) => {
                const target = String(url);
                if (target.includes('/career-dna/ingest/resume/reserve')) {
                  reserveCalls += 1;
                  return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                      upload_order: reserveCalls,
                      identity_epoch: 5
                    })
                  };
                }
                if (target.includes('/career-dna/ingest/resume/upload')) {
                  uploads.push({
                    order: options.body.get('upload_order'),
                    retry: options.body.get('retry')
                  });
                  return {ok: true, status: 200, json: async () => terminal};
                }
                throw new Error('Unexpected request: ' + target);
              };

              function select(contents, name) {
                resumeFileSelectionVersion += 1;
                currentFile = new File([contents], name, {type: 'application/pdf'});
                _clearResumeReservation();
                resumeReady = false;
                resumeUploadVersion += 1;
                return resumeUploadVersion;
              }

              personId = 'terminal-state-person';
              let version = select('partial resume', 'partial.pdf');
              terminal = {
                status: 'partial',
                memory_sync: {
                  status: 'failed',
                  retryable: true,
                  message: 'Career DNA is saved; retry semantic memory sync.'
                }
              };
              const partial = await beginResumeUpload(version, false);
              const partialReservationOrder = resumeReservation.upload_order;
              resumePromise = Promise.resolve(partial);
              await waitForResume();
              const partialUi = {
                ready: resumeReady,
                message: document.getElementById('p2-error-message').textContent,
                retryDisplay: document.getElementById('p2-retry-upload').style.display
              };

              terminal = {status: 'ok'};
              resumeUploadVersion += 1;
              const partialRetry = await beginResumeUpload(
                resumeUploadVersion,
                true
              );

              version = select('nonretryable resume', 'nonretryable.pdf');
              terminal = {
                status: 'error',
                retryable: false,
                message: 'This file cannot produce a valid Career DNA.'
              };
              const nonretryable = await beginResumeUpload(version, false);
              const reservationAfterNonretryable = resumeReservation;
              resumePromise = Promise.resolve(nonretryable);
              await waitForResume();
              const nonretryableUi = {
                ready: resumeReady,
                message: document.getElementById('p2-error-message').textContent,
                retryDisplay: document.getElementById('p2-retry-upload').style.display,
                chooseDisplay: document.querySelector(
                  '#p2-error button[onclick="chooseDifferentResume()"]'
                ).style.display
              };

              version = select('impossible status resume', 'impossible.pdf');
              terminal = {status: 'success'};
              const impossibleSuccess = await beginResumeUpload(version, false);

              return {
                reserveCalls,
                uploads,
                partial,
                partialReservationOrder,
                partialUi,
                partialRetry,
                nonretryable,
                reservationAfterNonretryable,
                nonretryableUi,
                impossibleSuccess,
                readyAfterImpossibleSuccess: resumeReady
              };
            }
            """
        )
        browser.close()

    assert result["reserveCalls"] == 3
    assert result["uploads"] == [
        {"order": "1", "retry": "false"},
        {"order": "1", "retry": "true"},
        {"order": "2", "retry": "false"},
        {"order": "3", "retry": "false"},
    ]
    assert result["partial"] == {
        "ok": False,
        "status": "partial",
        "retryable": True,
        "message": "Career DNA is saved; retry semantic memory sync.",
    }
    assert result["partialReservationOrder"] == 1
    assert result["partialUi"] == {
        "ready": False,
        "message": "Career DNA is saved; retry semantic memory sync.",
        "retryDisplay": "",
    }
    assert result["partialRetry"] == {"ok": True}
    assert result["nonretryable"] == {
        "ok": False,
        "status": "error",
        "retryable": False,
        "message": "This file cannot produce a valid Career DNA.",
    }
    assert result["reservationAfterNonretryable"] is None
    assert result["nonretryableUi"] == {
        "ready": False,
        "message": "This file cannot produce a valid Career DNA.",
        "retryDisplay": "none",
        "chooseDisplay": "",
    }
    assert result["impossibleSuccess"] == {
        "ok": False,
        "status": "success",
        "retryable": False,
        "message": (
            "Resume processing returned an unsupported result. "
            "Choose another resume to continue."
        ),
    }
    assert result["readyAfterImpossibleSuccess"] is False


def test_signup_google_login_installs_session_csrf_before_resume_reserve():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              const loginCsrf = 'login-csrf-token';
              const sessionCsrf = 'session-csrf-token';
              const calls = [];
              window.StarityAPI.clearIdentity();
              window.StarityAPI.clearSession();
              window.fetch = async (url, options = {}) => {
                const headers = new Headers(options.headers || {});
                const call = {
                  url: String(url),
                  method: String(options.method || 'GET').toUpperCase(),
                  csrf: headers.get('X-CSRF-Token') || ''
                };
                calls.push(call);
                if (call.url.endsWith('/auth/google')) {
                  return {
                    ok: true,
                    json: async () => ({
                      user: {
                        person_id: 'authenticated-person',
                        name: 'Authenticated Person',
                        email: 'person@example.com',
                        picture: 'https://example.com/avatar.png'
                      },
                      csrf_token: sessionCsrf
                    })
                  };
                }
                if (call.url.endsWith('/career-dna/discovery/active/authenticated-person')) {
                  return {ok: true, json: async () => ({active: false})};
                }
                if (call.url.endsWith('/brain/profile/authenticated-person')) {
                  return {ok: true, json: async () => ({profile: null, summary: null})};
                }
                if (call.url.endsWith('/career-dna/ingest/resume/reserve')) {
                  return {
                    ok: true,
                    json: async () => ({upload_order: 1, identity_epoch: 0})
                  };
                }
                if (call.url.endsWith('/career-dna/ingest/resume/upload')) {
                  return {ok: true, json: async () => ({status: 'ok'})};
                }
                throw new Error('Unexpected request: ' + call.url);
              };
              _authConfig = {
                google_client_id: 'client.apps.googleusercontent.com',
                csrf_token: loginCsrf
              };
              await _onGoogleCredential({credential: 'google-credential'});
              const preparationPage = document.querySelector('.page.active')?.id || '';
              const preparationTitle = document.getElementById('welcome-title').textContent;
              continueToResumeUpload();
              currentFile = new File(
                ['A sufficiently long resume body for CSRF testing.'],
                'resume.docx',
                {type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}
              );
              resumeUploadVersion = 1;
              await beginResumeUpload(resumeUploadVersion);
              return {
                calls,
                personId,
                loginCsrfAfterAuth: _authConfig.csrf_token,
                preparationPage,
                preparationTitle,
                activePage: document.querySelector('.page.active')?.id || '',
                storedUser: JSON.parse(localStorage.getItem('starity_user') || '{}')
              };
            }
            """
        )
        browser.close()

    assert result == {
        "calls": [
            {
                "url": "http://localhost:8000/auth/google",
                "method": "POST",
                "csrf": "",
            },
            {
                "url": (
                    "http://localhost:8001/career-dna/discovery/active/"
                    "authenticated-person"
                ),
                "method": "GET",
                "csrf": "",
            },
            {
                "url": "http://localhost:8000/brain/profile/authenticated-person",
                "method": "GET",
                "csrf": "",
            },
            {
                "url": "http://localhost:8001/career-dna/ingest/resume/reserve",
                "method": "POST",
                "csrf": "session-csrf-token",
            },
            {
                "url": "http://localhost:8001/career-dna/ingest/resume/upload",
                "method": "POST",
                "csrf": "session-csrf-token",
            },
        ],
        "personId": "authenticated-person",
        "loginCsrfAfterAuth": "",
        "preparationPage": "page-welcome",
        "preparationTitle": (
            "Thank you for taking the first step toward advancing your career."
        ),
        "activePage": "page-resume",
        "storedUser": {
            "person_id": "authenticated-person",
            "name": "Authenticated Person",
            "email": "person@example.com",
            "picture": "https://example.com/avatar.png",
        },
    }


def test_signup_google_login_rejects_response_without_session_csrf():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              window.StarityAPI.clearIdentity();
              window.StarityAPI.clearSession();
              window.fetch = async (url) => {
                if (String(url).endsWith('/auth/google')) {
                  return {
                    ok: true,
                    json: async () => ({
                      user: {person_id: 'authenticated-person'}
                    })
                  };
                }
                throw new Error('Unexpected request: ' + String(url));
              };
              _authConfig = {
                google_client_id: 'client.apps.googleusercontent.com',
                csrf_token: 'login-csrf-token'
              };
              await _onGoogleCredential({credential: 'google-credential'});
              return {
                personId,
                activePage: document.querySelector('.page.active')?.id || '',
                error: document.getElementById('signin-error').textContent
              };
            }
            """
        )
        browser.close()

    assert result == {
        "personId": None,
        "activePage": "page-signup",
        "error": "The account response was incomplete.",
    }


def test_signup_returning_session_installs_csrf_before_resume_reserve():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              const sessionCsrf = 'restored-session-csrf';
              const calls = [];
              window.StarityAPI.clearIdentity();
              window.StarityAPI.clearSession();
              window.fetch = async (url, options = {}) => {
                const headers = new Headers(options.headers || {});
                const call = {
                  url: String(url),
                  method: String(options.method || 'GET').toUpperCase(),
                  csrf: headers.get('X-CSRF-Token') || ''
                };
                calls.push(call);
                if (call.url.endsWith('/auth/me')) {
                  return {
                    ok: true,
                    json: async () => ({
                      authenticated: true,
                      user: {
                        person_id: 'returning-person',
                        name: 'Returning Person',
                        email: 'returning@example.com'
                      },
                      csrf_token: sessionCsrf
                    })
                  };
                }
                if (call.url.endsWith('/career-dna/discovery/active/returning-person')) {
                  return {ok: true, json: async () => ({active: false})};
                }
                if (call.url.endsWith('/brain/profile/returning-person')) {
                  return {ok: true, json: async () => ({profile: null, summary: null})};
                }
                if (call.url.endsWith('/career-dna/ingest/resume/reserve')) {
                  return {
                    ok: true,
                    json: async () => ({upload_order: 2, identity_epoch: 0})
                  };
                }
                if (call.url.endsWith('/career-dna/ingest/resume/upload')) {
                  return {ok: true, json: async () => ({status: 'ok'})};
                }
                throw new Error('Unexpected request: ' + call.url);
              };
              await _resolveSessionPersonId();
              currentFile = new File(
                ['A sufficiently long returning-session resume body.'],
                'resume.docx',
                {type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}
              );
              resumeUploadVersion = 1;
              await beginResumeUpload(resumeUploadVersion);
              return {
                calls,
                personId,
                activePage: document.querySelector('.page.active')?.id || '',
                storedUser: JSON.parse(localStorage.getItem('starity_user') || '{}')
              };
            }
            """
        )
        browser.close()

    assert result == {
        "calls": [
            {
                "url": "http://localhost:8000/auth/me",
                "method": "GET",
                "csrf": "",
            },
            {
                "url": (
                    "http://localhost:8001/career-dna/discovery/active/"
                    "returning-person"
                ),
                "method": "GET",
                "csrf": "",
            },
            {
                "url": "http://localhost:8000/brain/profile/returning-person",
                "method": "GET",
                "csrf": "",
            },
            {
                "url": "http://localhost:8001/career-dna/ingest/resume/reserve",
                "method": "POST",
                "csrf": "restored-session-csrf",
            },
            {
                "url": "http://localhost:8001/career-dna/ingest/resume/upload",
                "method": "POST",
                "csrf": "restored-session-csrf",
            },
        ],
        "personId": "returning-person",
        "activePage": "page-resume",
        "storedUser": {
            "person_id": "returning-person",
            "name": "Returning Person",
            "email": "returning@example.com",
            "picture": "",
        },
    }


def test_protected_product_redirect_preserves_only_same_origin_return_target():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route(
            "http://localhost:8000/**",
            lambda route: route.fulfill(
                status=401,
                json={"detail": "authenticated principal is required"},
            ),
        )
        page.goto(
            f"{base_url}/product/profile.html?tab=skills#evidence",
            wait_until="domcontentloaded",
        )
        page.wait_for_url("**/product/signup.html?return_to=**")
        redirected = urlparse(page.url)
        return_target = parse_qs(redirected.query)["return_to"][0]

        page.goto(
            f"{base_url}/product/signup.html"
            "?return_to=https%3A%2F%2Fevil.example%2Fproduct%2Fprofile.html",
            wait_until="domcontentloaded",
        )
        rejected_external = page.evaluate("_safeReturnTarget()")
        browser.close()

    assert redirected.path == "/product/signup.html"
    assert return_target == "/product/profile.html?tab=skills#evidence"
    assert rejected_external == ""


def test_signup_persists_each_answer_before_advancing_to_the_next_card():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let releaseSave;
              let requestBody;
              window.fetch = async (url, options = {}) => {
                const path = String(url);
                if (!path.endsWith('/career-dna/ingest/phase1')) {
                  throw new Error('Unexpected request: ' + path);
                }
                requestBody = JSON.parse(options.body);
                return new Promise(resolve => {
                  releaseSave = () => resolve({
                    ok: true,
                    status: 200,
                    json: async () => ({
                      interaction_stored: true,
                      interaction_event_id: 'event-1'
                    })
                  });
                });
              };
              _adoptPersonId('first-answer-person');
              caStep = 0;
              renderCard(caQuestions[0], 0);
              document.querySelector('#ca-card-slot .ca-opt[data-idx="2"]').click();

              const saving = nextCard();
              await new Promise(resolve => setTimeout(resolve, 20));
              const whilePending = {
                step: caStep,
                saving: caSaving,
                disabled: document.getElementById('ca-next-btn').disabled,
                label: document.getElementById('ca-next-btn').textContent.trim()
              };
              releaseSave();
              await saving;
              return {
                whilePending,
                step: caStep,
                saving: caSaving,
                requestBody,
                nextQuestion: document.getElementById('ca-question-title').textContent
              };
            }
            """
        )
        browser.close()

    assert result["whilePending"] == {
        "step": 0,
        "saving": True,
        "disabled": True,
        "label": "Saving...",
    }
    assert result["step"] == 1
    assert result["saving"] is False
    assert result["nextQuestion"] == "What drives you?"
    assert result["requestBody"]["person_id"] == "first-answer-person"
    assert result["requestBody"]["answer_key"] == "career_stage"
    assert result["requestBody"]["career_stage"] == "Growth Phase"
    assert result["requestBody"]["question"] == "Where are you in your career?"
    assert len(result["requestBody"]["request_id"]) >= 8


def test_signup_city_search_only_displays_matching_options():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        page.evaluate(
            """
            () => {
              showPage('page-analysis');
              caStep = caQuestions.length - 1;
              renderCard(caQuestions[caStep], caStep);
            }
            """
        )
        page.locator("#ca-city-toggle").click()
        page.locator("#ca-city-search").fill("Nashi")
        matching_cities = page.locator(
            "#ca-city-options .ca-multiselect-option:visible span:last-child"
        ).all_text_contents()
        page.locator("#ca-city-search").fill("not-a-city")
        no_match_display = page.locator("#ca-city-empty").evaluate(
            "element => getComputedStyle(element).display"
        )
        browser.close()

    assert [city.strip() for city in matching_cities] == ["Nashik"]
    assert no_match_display == "block"


def test_signup_phase1_save_failure_stays_recoverable_until_retry_succeeds():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let graphAttempts = 0;
              const graphAnswerKeys = [];
              let brainAttempts = 0;
              window.fetch = async (url, options = {}) => {
                const path = String(url);
                if (path.endsWith('/brain/profile')) {
                  brainAttempts++;
                  return {ok: true, status: 200, json: async () => ({status: 'saved'})};
                }
                if (path.endsWith('/career-dna/ingest/phase1')) {
                  graphAttempts++;
                  graphAnswerKeys.push(JSON.parse(options.body).answer_key);
                  if (graphAttempts === 1) {
                    return {
                      ok: false,
                      status: 503,
                      json: async () => ({detail: 'Career graph is temporarily unavailable'})
                    };
                  }
                  return {ok: true, status: 200, json: async () => ({status: 'ok'})};
                }
                throw new Error('Unexpected request: ' + path);
              };
              _adoptPersonId('phase1-retry-person');
              localStorage.setItem('starity_user', JSON.stringify({name: 'Retry Person'}));
              Object.assign(caData, {
                career_stage: 'Growth Phase',
                motivators: ['Impact'],
                next_move: 'Level Up',
                work_setup: ['Remote'],
                risk_tolerance: 7,
                salary_target: 30
              });
              caStep = caQuestions.length - 1;
              renderCard(caQuestions[caStep], caStep);
              document.querySelector(
                '#ca-city-menu .ca-multiselect-option[data-idx="'
                + caQuestions[caStep].options.findIndex(
                    option => option.value === 'Bengaluru'
                  )
                + '"]'
              ).setAttribute('aria-selected', 'true');
              updateCitySelection();
              resumeReady = true;
              resumePromise = Promise.resolve({ok: true});

              await nextCard();
              const failed = {
                step: caStep,
                phase1Visible: getComputedStyle(document.getElementById('phase1')).display !== 'none',
                introVisible: getComputedStyle(document.getElementById('phase2-intro')).display !== 'none',
                error: document.getElementById('ca-save-error').textContent,
                button: document.getElementById('ca-next-btn').textContent.trim(),
                buttonDisabled: document.getElementById('ca-next-btn').disabled,
                cachedProfile: localStorage.getItem('starity_career_dna')
              };

              await nextCard();
              return {
                failed,
                graphAttempts,
                graphAnswerKeys,
                brainAttempts,
                step: caStep,
                phase1Visible: getComputedStyle(document.getElementById('phase1')).display !== 'none',
                introVisible: getComputedStyle(document.getElementById('phase2-intro')).display !== 'none',
                storedLocations: JSON.parse(
                  localStorage.getItem('starity_career_dna') || '{}'
                ).locations
              };
            }
            """
        )
        browser.close()

    # Card indices moved by one when Current compensation was added to the
    # onboarding run; locations is the last question either way.
    assert result == {
        "failed": {
            "step": 7,
            "phase1Visible": True,
            "introVisible": False,
            "error": "Career graph is temporarily unavailable",
            "button": "Retry saving →",
            "buttonDisabled": False,
            "cachedProfile": None,
        },
        "graphAttempts": 3,
        "graphAnswerKeys": ["locations", "locations", "completed"],
        "brainAttempts": 1,
        "step": 8,
        "phase1Visible": False,
        "introVisible": True,
        "storedLocations": ["Bengaluru"],
    }


def test_signup_phase1_retry_stays_locked_until_both_writes_settle():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let releaseBrain;
              let graphAttempts = 0;
              window.fetch = async (url) => {
                const path = String(url);
                if (path.endsWith('/brain/profile')) {
                  return new Promise(resolve => {
                    releaseBrain = () => resolve({
                      ok: true,
                      status: 200,
                      json: async () => ({stored: true})
                    });
                  });
                }
                if (path.endsWith('/career-dna/ingest/phase1')) {
                  graphAttempts++;
                  if (graphAttempts === 1) {
                    return {
                      ok: true,
                      status: 200,
                      json: async () => ({stored: true})
                    };
                  }
                  return {
                    ok: false,
                    status: 503,
                    json: async () => ({detail: 'Career graph is unavailable'})
                  };
                }
                throw new Error('Unexpected request: ' + path);
              };
              _adoptPersonId('phase1-settlement-person');
              Object.assign(caData, {
                career_stage: 'Growth Phase',
                motivators: ['Impact'],
                next_move: 'Level Up',
                work_setup: ['Remote'],
                risk_tolerance: 7,
                salary_target: 30
              });
              caStep = caQuestions.length - 1;
              renderCard(caQuestions[caStep], caStep);
              document.querySelector(
                '#ca-city-menu .ca-multiselect-option[data-idx="'
                + caQuestions[caStep].options.findIndex(
                    option => option.value === 'Bengaluru'
                  )
                + '"]'
              ).setAttribute('aria-selected', 'true');
              updateCitySelection();

              const saving = nextCard();
              await new Promise(resolve => setTimeout(resolve, 20));
              const whileCompanionPending = {
                saving: caSaving,
                disabled: document.getElementById('ca-next-btn').disabled,
                label: document.getElementById('ca-next-btn').textContent.trim(),
                error: document.getElementById('ca-save-error').textContent
              };
              releaseBrain();
              await saving;
              return {
                whileCompanionPending,
                saving: caSaving,
                disabled: document.getElementById('ca-next-btn').disabled,
                label: document.getElementById('ca-next-btn').textContent.trim(),
                error: document.getElementById('ca-save-error').textContent
              };
            }
            """
        )
        browser.close()

    assert result == {
        "whileCompanionPending": {
            "saving": True,
            "disabled": True,
            "label": "Saving your preferences...",
            "error": "",
        },
        "saving": False,
        "disabled": False,
        "label": "Retry saving →",
        "error": "Career graph is unavailable",
    }


@pytest.mark.parametrize(
    ("upload_status", "upload_body", "expected_error"),
    [
        (503, {"detail": "parser unavailable"}, "parser unavailable"),
        (
            200,
            {
                "status": "superseded",
                "reason": "resume upload was superseded",
            },
            "resume upload was superseded",
        ),
    ],
)
def test_signup_failed_resume_upload_blocks_interview_start(
    upload_status,
    upload_body,
    expected_error,
):
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async (failure) => {
              let discoveryStarts = 0;
              window.fetch = async (url) => {
                const path = String(url);
                if (path.endsWith('/career-dna/ingest/resume/reserve')) {
                  return {
                    ok: true,
                    json: async () => ({upload_order: 1, identity_epoch: 0})
                  };
                }
                if (path.endsWith('/career-dna/ingest/resume/upload')) {
                  return {
                    ok: failure.status >= 200 && failure.status < 300,
                    status: failure.status,
                    json: async () => failure.body
                  };
                }
                if (path.endsWith('/career-dna/discovery/start')) {
                  discoveryStarts++;
                }
                return {ok: true, json: async () => ({})};
              };
              currentFile = new File(
                ['A sufficiently long resume body for failure testing.'],
                'resume.docx',
                {type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}
              );
              localStorage.setItem('starity_person_id', 'resume-failure-person');
              startCareerAnalysis();
              document.getElementById('phase1').style.display = 'none';
              document.getElementById('phase2-intro').style.display = 'block';
              await waitForResume();
              const failedState = {
                ready: resumeReady,
                errorVisible: getComputedStyle(document.getElementById('p2-error')).display !== 'none',
                readyVisible: getComputedStyle(document.getElementById('p2-ready')).display !== 'none',
                error: document.getElementById('p2-error-message').textContent
              };
              startPhase2();
              return {
                failedState,
                interviewVisible: getComputedStyle(document.getElementById('phase2')).display !== 'none',
                discoveryStarts
              };
            }
            """,
            {"status": upload_status, "body": upload_body},
        )
        browser.close()

    assert result == {
        "failedState": {
            "ready": False,
            "errorVisible": True,
            "readyVisible": False,
            "error": expected_error,
        },
        "interviewVisible": False,
        "discoveryStarts": 0,
    }


@pytest.mark.parametrize(
    ("start_status", "start_body"),
    [
        (503, {}),
        (200, {"session_id": "missing-opening-message"}),
    ],
)
def test_signup_discovery_failure_is_explicit_and_has_no_scripted_ai_fallback(
    start_status,
    start_body,
):
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async (failure) => {
              let messageCalls = 0;
              window.fetch = async (url) => {
                if (String(url).includes('/career-dna/narrative/')) {
                  return {ok: true, json: async () => ({narrative: ''})};
                }
                if (String(url).includes('/message')) messageCalls++;
                if (String(url).endsWith('/career-dna/discovery/start')) {
                  await new Promise(resolve => setTimeout(resolve, 20));
                  return {
                    ok: failure.status >= 200 && failure.status < 300,
                    status: failure.status,
                    json: async () => failure.body
                  };
                }
                return {ok: true, json: async () => ({})};
              };
              localStorage.setItem('starity_person_id', 'failure-person');
              document.getElementById('phase2').style.display = 'block';
              const firstStart = startDiscoverySession();
              const secondStart = startDiscoverySession();
              const disabledWhileStarting = [
                'iv-input', 'iv-send', 'iv-mic'
              ].every(id => document.getElementById(id).disabled);
              document.getElementById('iv-input').value = 'Too early';
              sendMessage();
              const userMessagesWhileStarting =
                document.querySelectorAll('.iv-msg.user').length;
              await firstStart;
              return {
                sessionId: ivSessionId,
                messages: document.getElementById('iv-messages').innerText,
                hasLocalFallback: typeof window.respondLocally === 'function',
                sameStart: firstStart === secondStart,
                disabledWhileStarting,
                userMessagesWhileStarting,
                messageCalls,
                questionCount: ivQCount,
                disabledAfterFailure: [
                  'iv-input', 'iv-send', 'iv-mic'
                ].every(id => document.getElementById(id).disabled)
              };
            }
            """,
            {"status": start_status, "body": start_body},
        )
        browser.close()

    assert result["sessionId"] is None
    assert "Career discovery could not start." in result["messages"]
    assert result["hasLocalFallback"] is False
    assert result["sameStart"] is True
    assert result["disabledWhileStarting"] is True
    assert result["userMessagesWhileStarting"] == 0
    assert result["messageCalls"] == 0
    assert result["questionCount"] == 0
    assert result["disabledAfterFailure"] is True


def test_signup_ignores_premature_discovery_completion_signal():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let completionCalls = 0;
              window.fetch = async (url) => {
                if (String(url).endsWith('/complete')) completionCalls++;
                return {
                  ok: true,
                  status: 200,
                  json: async () => ({
                    status: 'ready_to_complete',
                    extraction_ready: true,
                    can_complete: false,
                    message: 'Let us stay with the warm-up. What kind of work gives you energy?'
                  })
                };
              };
              document.getElementById('phase2').style.display = 'block';
              ivSessionId = 'premature-ready-session';
              setInterviewInputEnabled(true);
              const input = document.getElementById('iv-input');
              input.value = 'A good week gives me time to solve difficult problems.';
              sendMessage();
              await new Promise(resolve => setTimeout(resolve, 50));
              return {
                completionCalls,
                processing: ivIsProcessing,
                inputDisabled: input.disabled,
                questionCount: ivQCount,
                messages: document.getElementById('iv-messages').innerText,
                analyzing: document.getElementById('page-analyzing').classList.contains('active'),
                logRole: document.getElementById('iv-messages').getAttribute('role'),
                logLive: document.getElementById('iv-messages').getAttribute('aria-live'),
                inputLabel: input.getAttribute('aria-label'),
                progressNow: document.getElementById('dna-progress').getAttribute('aria-valuenow')
              };
            }
            """
        )
        browser.close()

    assert result == {
        "completionCalls": 0,
        "processing": False,
        "inputDisabled": False,
        "questionCount": 1,
        "messages": (
            "A good week gives me time to solve difficult problems."
            "Let us stay with the warm-up. What kind of work gives you energy?"
        ),
        "analyzing": False,
        "logRole": "log",
        "logLive": "polite",
        "inputLabel": "Your answer",
        "progressNow": "10",
    }


def test_signup_completion_http_failure_stays_in_chat_with_retry():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let completionCalls = 0;
              window.fetch = async (url) => {
                if (String(url).endsWith('/complete')) completionCalls++;
                return {
                  ok: false,
                  status: 503,
                  json: async () => ({detail: 'graph temporarily unavailable'})
                };
              };
              document.getElementById('phase2').style.display = 'block';
              ivSessionId = 'completion-failure-session';
              addAiMessage('Thank you. I have enough context to build your Career DNA.');
              await completeInterview();
              return {
                completionCalls,
                processing: ivIsProcessing,
                inputDisabled: document.getElementById('iv-input').disabled,
                messages: document.getElementById('iv-messages').innerText,
                retries: Array.from(
                  document.querySelectorAll('.iv-msg.ai .ca-next'),
                  button => button.textContent
                ),
                analyzing: document.getElementById('page-analyzing').classList.contains('active')
              };
            }
            """
        )
        browser.close()

    assert result == {
        "completionCalls": 1,
        "processing": False,
        # The composer is handed back. Disabling it and never restoring it
        # left the person with nothing to type into and nothing to press.
        "inputDisabled": False,
        "messages": (
            "Thank you. I have enough context to build your Career DNA."
            "graph temporarily unavailableRetry"
        ),
        "retries": ["Retry"],
        "analyzing": False,
    }


def test_signup_completion_error_body_stays_in_chat_and_can_retry():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              let completionCalls = 0;
              window.fetch = async (url) => {
                if (!String(url).endsWith('/complete')) {
                  throw new Error('Unexpected request: ' + String(url));
                }
                completionCalls++;
                if (completionCalls === 1) {
                  return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                      status: 'error',
                      reason: 'extraction_validation_failed'
                    })
                  };
                }
                return {
                  ok: true,
                  status: 200,
                  json: async () => ({status: 'completed'})
                };
              };
              document.getElementById('phase2').style.display = 'block';
              ivSessionId = 'completion-body-retry-session';
              ivQCount = 7;
              updateDnaProgress();

              await completeInterview();
              const failed = {
                calls: completionCalls,
                processing: ivIsProcessing,
                progress: document.getElementById('dna-pct').textContent,
                retries: Array.from(
                  document.querySelectorAll('.iv-msg.ai .ca-next'),
                  button => button.textContent
                ),
                messages: document.getElementById('iv-messages').innerText
              };
              document.querySelector('.iv-msg.ai .ca-next').click();
              await new Promise(resolve => setTimeout(resolve, 50));
              return {
                failed,
                calls: completionCalls,
                processing: ivIsProcessing,
                progress: document.getElementById('dna-pct').textContent,
                retries: document.querySelectorAll('.iv-msg.ai .ca-next').length,
                analyzing: document.getElementById('page-analyzing').classList.contains('active')
              };
            }
            """
        )
        browser.close()

    assert result == {
        "failed": {
            "calls": 1,
            "processing": False,
            "progress": "70%",
            "retries": ["Retry"],
            # The machine reason is translated: nobody reads
            # "extraction_validation_failed".
            "messages": (
                "The summary of your interview came back incomplete."
                " Retry picks up the same interview \u2014 nothing you said"
                " is lost.Retry"
            ),
        },
        "calls": 2,
        "processing": True,
        "progress": "100%",
        "retries": 0,
        "analyzing": False,
    }


@pytest.mark.parametrize(
    ("failure_status", "failure_body", "expected_message"),
    [
        (
            503,
            {"detail": "provider unavailable"},
            # Neither body said interaction_stored, so the honest answer is
            # that the page does not know - never that the answer was lost.
            "I couldn't confirm whether your answer was saved."
            " provider unavailable Retry when you're ready.Retry",
        ),
        (
            200,
            {},
            "I couldn't confirm whether your answer was saved."
            " The interview did not send back a next question."
            " Retry when you're ready.Retry",
        ),
    ],
)
def test_signup_discovery_message_http_failure_restores_answer_for_retry(
    failure_status,
    failure_body,
    expected_message,
):
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async (failure) => {
              const requestBodies = [];
              window.fetch = async (url, options = {}) => {
                requestBodies.push(JSON.parse(options.body));
                if (requestBodies.length === 1) {
                  return {
                    ok: failure.status >= 200 && failure.status < 300,
                    status: failure.status,
                    json: async () => failure.body
                  };
                }
                return {
                  ok: true,
                  status: 200,
                  json: async () => ({message: 'What measurable result followed?'})
                };
              };
              document.getElementById('phase2').style.display = 'block';
              ivSessionId = 'discovery-message-failure';
              ivQCount = 2;
              updateDnaProgress();
              const input = document.getElementById('iv-input');
              input.value = 'I reduced latency by 40%';
              sendMessage();
              await new Promise(resolve => setTimeout(resolve, 50));
              const failed = {
                input: input.value,
                processing: ivIsProcessing,
                userMessages: document.querySelectorAll('.iv-msg.user').length,
                questionCount: ivQCount,
                dnaPct: ivDnaPct,
                displayedPct: document.getElementById('dna-pct').textContent,
                fillWidth: document.getElementById('dna-fill').style.width,
                messages: document.getElementById('iv-messages').innerText
              };
              document.querySelector('.iv-msg.ai .ca-next').click();
              await new Promise(resolve => setTimeout(resolve, 50));
              return {
                failed,
                requestBodies,
                input: input.value,
                processing: ivIsProcessing,
                userMessages: document.querySelectorAll('.iv-msg.user').length,
                questionCount: ivQCount,
                dnaPct: ivDnaPct,
                displayedPct: document.getElementById('dna-pct').textContent,
                retries: Array.from(
                  document.querySelectorAll('.iv-msg.ai .ca-next'),
                  button => button.textContent
                )
              };
            }
            """,
            {"status": failure_status, "body": failure_body},
        )
        browser.close()

    assert result["failed"] == {
        "input": "I reduced latency by 40%",
        "processing": False,
        "userMessages": 0,
        "questionCount": 2,
        "dnaPct": 20,
        "displayedPct": "20%",
        "fillWidth": "20%",
        "messages": expected_message,
    }
    assert len(result["requestBodies"]) == 2
    assert all(
        body["message"] == "I reduced latency by 40%"
        for body in result["requestBodies"]
    )
    assert result["requestBodies"][0]["request_id"]
    assert (
        result["requestBodies"][0]["request_id"]
        == result["requestBodies"][1]["request_id"]
    )
    assert result["input"] == ""
    assert result["processing"] is False
    assert result["userMessages"] == 1
    assert result["questionCount"] == 3
    assert result["dnaPct"] == 30
    assert result["displayedPct"] == "30%"
    assert result["retries"] == []


_DISCOVERY_SEND_HARNESS = """
async (fixture) => {
  const bodies = [];
  window.fetch = async (url, options = {}) => {
    bodies.push(options && options.body ? JSON.parse(options.body) : null);
    const step = fixture.responses[
      Math.min(bodies.length - 1, fixture.responses.length - 1)
    ];
    if (step.unparseable) {
      return {
        ok: false,
        status: step.status,
        json: async () => { throw new SyntaxError('not json'); }
      };
    }
    return {ok: false, status: step.status, json: async () => step.body};
  };
  document.getElementById('phase2').style.display = 'block';
  ivSessionId = 'discovery-send';
  ivQCount = 2;
  updateDnaProgress();
  const input = document.getElementById('iv-input');
  input.value = 'I reduced latency by 40%';
  sendMessage();
  await new Promise(resolve => setTimeout(resolve, 60));
  for (let attempt = 1; attempt < (fixture.sends || 1); attempt++) {
    const retry = document.querySelector('.iv-msg.ai button');
    if (!retry) break;
    retry.click();
    await new Promise(resolve => setTimeout(resolve, 60));
  }
  const upgrade = document.getElementById('iv-quota-upgrade');
  return {
    messages: document.getElementById('iv-messages').innerText,
    retryButtons: document.querySelectorAll('.iv-msg.ai button').length,
    upgradeHref: upgrade ? upgrade.getAttribute('href') : null,
    input: input.value,
    inputEnabled: document.getElementById('iv-input').disabled === false,
    requestIds: bodies.map(body => body && body.request_id),
    stored: ivPendingAnswer ? ivPendingAnswer.interactionStored : 'no-pending',
    persisted: JSON.parse(
      sessionStorage.getItem(discoveryStorageKey('pending')) || 'null'
    )
  };
}
"""


def _discovery_send_failure(fixture, *, without_shared_module=False):
    """Send one interview answer into a failing backend and read the page."""
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        if without_shared_module:
            page.route(
                "**/starity-interaction-state.js",
                lambda route: route.fulfill(status=404, body=""),
            )
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(_DISCOVERY_SEND_HARNESS, fixture)
        browser.close()
    return result


def test_signup_quota_failure_offers_an_upgrade_not_a_dead_retry():
    """The 402 quota body is FLAT, and the onboarding interview used to read
    only detail.interaction_stored - so a turn the server had written was
    reported to a brand-new user as an answer it had not saved."""
    result = _discovery_send_failure(
        {
            "responses": [
                {
                    "status": 402,
                    "body": {
                        "error": "quota_exceeded",
                        "metric": "chat_daily",
                        "limit": 20,
                        "plan": "free",
                        "upgrade": True,
                        "interaction_stored": True,
                        "retryable": False,
                    },
                }
            ]
        }
    )

    assert "Your answer is saved" in result["messages"]
    assert "wasn't saved" not in result["messages"]
    assert result["stored"] is True
    # retryable:false - the same request_id is re-evaluated identically.
    assert result["retryButtons"] == 0
    assert result["upgradeHref"] == "pricing.html"
    assert "Retrying won't change this." in result["messages"]
    # The metric is an internal token. Nobody is shown "chat_daily".
    assert "chat_daily" not in result["messages"]
    assert "daily coaching messages" in result["messages"]
    assert "all 20" in result["messages"]
    # The answer is still in the composer, and the composer still works.
    assert result["input"] == "I reduced latency by 40%"
    assert result["inputEnabled"] is True


def test_signup_bodyless_gateway_error_never_claims_the_answer_was_lost():
    """A 502 from the CDN carries no parseable body, so the stored flag is
    unknown. Boolean() used to collapse that into an accusation."""
    result = _discovery_send_failure(
        {"responses": [{"status": 502, "unparseable": True}]}
    )

    assert "I couldn't confirm whether your answer was saved." in result["messages"]
    assert "wasn't saved" not in result["messages"]
    assert "is saved" not in result["messages"]
    assert result["stored"] is None
    # Unknown is retryable: the button stays.
    assert result["retryButtons"] == 1
    assert result["upgradeHref"] is None


def test_signup_says_an_answer_was_lost_only_when_a_body_said_so():
    result = _discovery_send_failure(
        {
            "responses": [
                {
                    "status": 503,
                    "body": {
                        "detail": {
                            "error": "discovery_message_unavailable",
                            "message": "Your answer could not be processed.",
                            "interaction_stored": False,
                            "retryable": True,
                        }
                    },
                }
            ]
        }
    )

    assert result["messages"].startswith("Your answer wasn't saved.")
    assert result["stored"] is False
    assert result["persisted"]["interaction_stored"] is False
    assert result["retryButtons"] == 1


def test_signup_stored_answer_wording_survives_a_later_silent_failure():
    """Sticky: once a body has said the answer is safe, a later failure that
    says nothing must not regress the wording."""
    result = _discovery_send_failure(
        {
            "sends": 2,
            "responses": [
                {
                    "status": 503,
                    "body": {
                        "detail": {
                            "error": "discovery_processing_unavailable",
                            "message": (
                                "Your answer was saved, but Career Discovery "
                                "could not continue. Please retry."
                            ),
                            "interaction_stored": True,
                            "retryable": True,
                        }
                    },
                },
                {"status": 504, "unparseable": True},
            ],
        }
    )

    assert result["stored"] is True
    assert result["persisted"]["interaction_stored"] is True
    assert "wasn't saved" not in result["messages"]
    assert "couldn't confirm" not in result["messages"]
    assert "Your answer is saved" in result["messages"]
    # The same request_id is replayed, so the retry cannot double-write.
    assert len(result["requestIds"]) == 2
    assert result["requestIds"][0] == result["requestIds"][1]
    assert result["requestIds"][0]


def test_signup_does_not_state_the_storage_fact_twice():
    """The service says it itself on this path; repeating it reads as a bug."""
    result = _discovery_send_failure(
        {
            "responses": [
                {
                    "status": 503,
                    "body": {
                        "detail": {
                            "message": (
                                "Your answer was saved, but Career Discovery "
                                "could not continue. Please retry."
                            ),
                            "interaction_stored": True,
                            "retryable": True,
                        }
                    },
                }
            ]
        }
    )

    assert result["messages"].count("saved") == 1
    assert "Your answer was saved" in result["messages"]


def test_signup_interview_survives_a_missing_shared_interaction_module():
    """/starity-interaction-state.js is one more request. A 404 must degrade to
    the honest wording, never throw inside the failure handler."""
    result = _discovery_send_failure(
        {
            "responses": [
                {
                    "status": 402,
                    "body": {
                        "error": "quota_exceeded",
                        "metric": "chat_daily",
                        "interaction_stored": True,
                        "retryable": False,
                    },
                }
            ]
        },
        without_shared_module=True,
    )

    assert "I couldn't confirm whether your answer was saved." in result["messages"]
    assert "wasn't saved" not in result["messages"]
    assert "chat_daily" not in result["messages"]
    # The composer is handed back either way.
    assert result["inputEnabled"] is True
    assert result["input"] == "I reduced latency by 40%"
    assert result["retryButtons"] == 1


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


def test_api_client_presigned_upload_sends_only_file_and_content_type():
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
            body="<!doctype html><script src='/starity-api.js'></script>",
            content_type="text/html",
        )

    with sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = browser.new_page()
        page.route("https://app.starity.test/**", serve_harness)
        page.goto(
            "https://app.starity.test/upload-harness",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              localStorage.setItem('starity_access_token', 'never-send-this');
              StarityAPI.setCSRFToken('never-send-csrf');
              let captured = null;
              window.fetch = async (url, options = {}) => {
                captured = {
                  url: String(url),
                  method: options.method,
                  headers: options.headers,
                  credentials: options.credentials,
                  mode: options.mode,
                  redirect: options.redirect,
                  bodySize: options.body.size
                };
                return {ok: true, status: 200};
              };
              const file = new Blob(
                ['private evidence'],
                {type: 'application/pdf'}
              );
              await StarityAPI.uploadPresigned(
                'https://s3.ap-south-1.amazonaws.com/private/key?signature=x',
                file,
                'application/pdf'
              );
              let blockedError = '';
              try {
                await StarityAPI.uploadPresigned(
                  'https://uploads.example.test/collect',
                  file,
                  'application/pdf'
                );
              } catch (error) {
                blockedError = error.message;
              }
              return {captured, blockedError};
            }
            """
        )
        browser.close()

    assert result == {
        "captured": {
            "url": (
                "https://s3.ap-south-1.amazonaws.com/"
                "private/key?signature=x"
            ),
            "method": "PUT",
            "headers": {"Content-Type": "application/pdf"},
            "credentials": "omit",
            "mode": "cors",
            "redirect": "error",
            "bodySize": 16,
        },
        "blockedError": "Blocked untrusted upload endpoint",
    }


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
    malicious_plan = {
        "title": '<img src=x onerror="window.coachXssExecuted=true">',
        "horizon": "90 days",
        "summary": '<svg onload="window.coachXssExecuted=true"></svg>',
        "action_points": [{
            "title": "<script>window.coachXssExecuted=true</script>",
            "why": '<img src=x onerror="window.coachXssExecuted=true">',
            "how": "Complete the documented step.",
            "done_when": "The documented step has been reviewed.",
            "due_date": "2026-10-01",
        }],
    }

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(
                status=401,
                json={"detail": "authenticated principal is required"},
            )
            return
        if path.endswith("/brain/sessions/security-test-person"):
            route.fulfill(json={
                "sessions": [{
                    "session_id": "security-session",
                    "title": "Security test",
                    "started_at": "2026-01-01T00:00:00Z",
                }]
            })
            return
        if path.endswith("/brain/plan/generate"):
            route.fulfill(json={"plan": malicious_plan})
            return
        if "/brain/history/security-test-person" in path:
            route.fulfill(json={"turns": []})
            return
        route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.route("http://localhost:8000/**", handle_brain)
        page.route(
            "http://localhost:8001/**",
            lambda route: route.fulfill(json={}),
        )
        page.goto(
            f"{base_url}/coach.html?user=security-test-person",
            wait_until="domcontentloaded",
        )
        page.wait_for_url("**/product/coach.html?user=security-test-person")
        page.wait_for_function(
            "currentSessionId === 'security-session'"
        )
        page.evaluate("window.coachXssExecuted = false")
        page.evaluate("document.getElementById('buildPlan').click()")
        page.locator("#planOut .plan-head").wait_for()
        result = page.evaluate(
            """
            () => {
              const plan = document.getElementById('planOut');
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


def test_product_roadmap_treats_stored_plan_fields_as_text_and_binds_handlers():
    sync_api = _require_browser_tests()
    action_requests: list[str] = []
    malicious_id = "');window.planXssExecuted=true;//"

    def handle_brain(route):
        request = route.request
        path = urlparse(request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(
                status=401,
                json={"detail": "authenticated principal is required"},
            )
            return
        if "/brain/plans/" in path:
            route.fulfill(
                json={
                    "plans": [{
                        "id": malicious_id,
                        "status": 'active\" onmouseover="window.planXssExecuted=true',
                        "title": '<img src=x onerror="window.planXssExecuted=true">',
                        "summary": '<svg onload="window.planXssExecuted=true"></svg>',
                        "action_points": [{
                            "title": '<script>window.planXssExecuted=true</script>',
                            "status": 'pending\" autofocus onfocus="window.planXssExecuted=true',
                        }],
                    }]
                }
            )
            return
        if "/brain/plan/" in path and path.endswith("/action"):
            action_requests.append(request.url)
            route.fulfill(json={"plan": {}})
            return
        route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script(
            """
            localStorage.setItem('gc_uid', 'roadmap-owner');
            window.planXssExecuted = false;
            """
        )
        page.route("http://localhost:8000/**", handle_brain)
        page.goto(
            f"{base_url}/product/roadmap.html",
            wait_until="domcontentloaded",
        )
        button = page.locator("#plans .status-toggle")
        button.wait_for()
        result = page.evaluate(
            """
            () => {
              const plans = document.getElementById('plans');
              const button = plans.querySelector('.status-toggle');
              return {
                text: plans.innerText,
                images: plans.querySelectorAll('img').length,
                scripts: plans.querySelectorAll('script').length,
                svgs: plans.querySelectorAll('svg').length,
                inlineHandlers: plans.querySelectorAll('[onclick]').length,
                statusClass: button.className,
                executed: window.planXssExecuted
              };
            }
            """
        )
        button.click()
        page.wait_for_timeout(50)
        browser.close()

    assert "<img src=x" in result["text"]
    assert "<script>" in result["text"]
    assert result["images"] == 0
    assert result["scripts"] == 0
    assert result["svgs"] == 0
    assert result["inlineHandlers"] == 0
    assert result["statusClass"] == "status-toggle pending"
    assert result["executed"] is False
    # Invalid stored identifiers are rejected client-side; only canonical UUIDs
    # can become mutation targets.
    assert action_requests == []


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
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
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
    ["profile.html", "resume.html", "analytics.html"],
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


def _minimal_docx_bytes() -> bytes:
    """A real .docx: a zip whose first two bytes are ``PK``.

    The fixtures this file used before were ``new File(['plain text'],
    'x.docx')`` - a text file wearing a .docx name. Reading one as text
    produces the text back, so it could never have caught the preview showing
    a resume as ``PK..[Content_Types].xml``.
    """
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        archive.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        archive.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>Priya Ramanathan</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
    payload = buffer.getvalue()
    assert payload.startswith(b"PK"), "the fixture must be a real zip container"
    return payload


_RESUME_PREVIEW_HARNESS = """
async (fixture) => {
  const paths = [];
  window.fetch = async (url) => {
    const path = new URL(String(url), location.origin).pathname;
    paths.push(path);
    if (fixture.resume === 'throw') throw new Error('network down');
    if (fixture.resume === 'error') {
      return {ok: false, status: 503, json: async () => ({detail: 'busy'})};
    }
    if (fixture.resume === 'malformed') {
      // A 200 whose body is not JSON at all: '<<not json'.
      return {ok: true, status: 200, json: async () => { throw new SyntaxError('<<not json'); }};
    }
    if (fixture.resume === 'absent') {
      return {
        ok: true,
        status: 200,
        json: async () => ({person_id: 'preview-person', has_resume: false, resume_text: ''})
      };
    }
    return {
      ok: true,
      status: 200,
      json: async () => ({
        person_id: 'preview-person',
        has_resume: true,
        resume_text: 'PRIYA RAMANATHAN\\nStaff Engineer <Payments>\\nBengaluru',
        resume_fingerprint: 'abc123',
        upload_order: 1,
        characters: 52
      })
    };
  };
  personId = fixture.withPerson === false ? null : 'preview-person';
  localStorage.removeItem('starity_person_id');
  if (fixture.withPerson !== false) {
    localStorage.setItem('starity_person_id', 'preview-person');
  }
  document.getElementById('phase2').style.display = 'block';
  if (fixture.docxBase64) {
    const bytes = Uint8Array.from(atob(fixture.docxBase64), c => c.charCodeAt(0));
    handleFile(new File([bytes], 'priya-resume.docx', {
      type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
    }));
  }
  if (fixture.afterRefresh) showDiscoveryInterviewShell();
  else loadResumePreview();
  await new Promise(resolve => setTimeout(resolve, 250));
  const pages = document.getElementById('rs-pages');
  return {
    text: pages ? pages.textContent : null,
    html: pages ? pages.innerHTML : null,
    paths
  };
}
"""


def _resume_preview_result(fixture: dict):
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(_RESUME_PREVIEW_HARNESS, fixture)
        browser.close()
    return result


def test_signup_docx_preview_shows_extracted_text_not_zip_bytes():
    """A .docx used to be read in the browser and painted as its own bytes."""
    encoded = base64.b64encode(_minimal_docx_bytes()).decode("ascii")

    result = _resume_preview_result({"docxBase64": encoded})

    assert "PRIYA RAMANATHAN" in result["text"]
    assert "Staff Engineer <Payments>" in result["text"]
    # The angle brackets are text, not markup: textContent, not innerHTML.
    assert "<Payments>" not in result["html"]
    assert "PK" not in result["text"]
    assert "Content_Types" not in result["text"]
    assert any("/career-dna/resume/preview-person" in path for path in result["paths"])


def test_signup_resume_preview_after_a_refresh_reads_the_stored_text():
    """showDiscoveryInterviewShell used to say the preview was simply gone."""
    result = _resume_preview_result({"afterRefresh": True})

    assert "PRIYA RAMANATHAN" in result["text"]
    assert "local preview is unavailable" not in result["text"]


@pytest.mark.parametrize(
    "fixture,expected",
    [
        ({"resume": "error"}, "could not load its text"),
        ({"resume": "throw"}, "could not load its text"),
        ({"resume": "absent"}, "No resume is on file"),
        ({"withPerson": False}, "could not load its text"),
        # A 200 nobody can parse says nothing about this account.
        ({"resume": "malformed"}, "could not load its text"),
    ],
)
def test_signup_resume_preview_always_says_something(fixture, expected):
    """Never an empty panel, and never a spinner nobody ever takes down."""
    result = _resume_preview_result(fixture)

    assert expected in result["text"]
    assert result["text"].strip()


def test_signup_unreadable_resume_response_is_not_reported_as_no_resume():
    """An unparseable 200 used to render "No resume is on file for your
    account yet." - a false statement about the person's own account."""
    result = _resume_preview_result({"resume": "malformed"})

    assert "No resume is on file" not in result["text"]
    assert "could not load its text" in result["text"]


def test_signup_city_question_survives_a_missing_shared_location_list():
    """/locations.js is one more request. A 404 must shorten, not break."""
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("**/locations.js", lambda route: route.abort())
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            () => {
              showPage('page-analysis');
              caStep = caQuestions.length - 1;
              renderCard(caQuestions[caStep], caStep);
              const option = document.querySelector(
                '#ca-city-menu .ca-multiselect-option[data-idx="'
                + caQuestions[caStep].options.findIndex(o => o.value === 'Pune')
                + '"]'
              );
              option.click();
              return {
                shared: typeof window.StarityLocations,
                count: cityOptions.length,
                rendered: document.querySelectorAll(
                  '#ca-city-menu .ca-multiselect-option'
                ).length,
                value: document.getElementById('ca-city-value').textContent
              };
            }
            """
        )
        browser.close()

    assert result == {
        "shared": "undefined",
        "count": 25,
        "rendered": 25,
        "value": "Pune",
    }


def test_signup_city_question_covers_more_than_the_metros_and_takes_custom_places():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            () => {
              showPage('page-analysis');
              caStep = caQuestions.length - 1;
              renderCard(caQuestions[caStep], caStep);
              const values = () => cityOptions.map(o => o.value);
              const selected = () => Array.from(
                document.querySelectorAll(
                  '#ca-city-menu .ca-multiselect-option[aria-selected="true"]'
                ),
                el => caQuestions[caStep].options[+el.dataset.idx].value
              );
              const search = document.getElementById('ca-city-search');
              const add = document.getElementById('ca-city-add');

              // A place that is genuinely new.
              search.value = 'Dharamshala';
              filterCityOptions(search.value);
              const addLabel = add.textContent;
              addCustomCity();

              // A place already on the list, typed in a different case, must
              // select the existing entry rather than store a second one.
              const before = caQuestions[caStep].options.length;
              search.value = 'mYsUrU';
              filterCityOptions(search.value);
              const addHiddenForExisting = add.hidden;
              addCustomCity();
              const after = caQuestions[caStep].options.length;

              return {
                total: cityOptions.length,
                keepsOriginals: [
                  'Bengaluru', 'Gurugram', 'Thiruvananthapuram', 'Visakhapatnam'
                ].every(value => values().includes(value)),
                hasTierTwo: ['Mysuru', 'Dehradun', 'Rourkela', 'Siliguri']
                  .every(value => values().includes(value)),
                hasFlexible: ['Anywhere in India', 'Open to relocating']
                  .every(value => values().includes(value)),
                duplicatesRemote: values().includes('Remote'),
                addLabel,
                addHiddenForExisting,
                grewByOne: after - before,
                selected: selected()
              };
            }
            """
        )
        browser.close()

    assert result["total"] > 25
    assert result["keepsOriginals"] is True
    assert result["hasTierTwo"] is True
    assert result["hasFlexible"] is True
    # "Remote" is the work_setup question, not a place.
    assert result["duplicatesRemote"] is False
    assert result["addLabel"] == "Add “Dharamshala”"
    # An existing city offers no "add": it is a selection.
    assert result["addHiddenForExisting"] is True
    assert result["grewByOne"] == 0
    assert result["selected"] == ["Mysuru", "Dharamshala"]


def test_signup_city_selection_stops_at_the_server_bound():
    """The API stores twelve. Refuse the thirteenth here, visibly."""
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            () => {
              showPage('page-analysis');
              caStep = caQuestions.length - 1;
              renderCard(caQuestions[caStep], caStep);
              const options = Array.from(
                document.querySelectorAll('#ca-city-menu .ca-multiselect-option')
              );
              options.slice(0, MAX_LOCATION_SELECTIONS + 3).forEach(el => el.click());
              const note = document.getElementById('ca-city-limit');

              const search = document.getElementById('ca-city-search');
              search.value = 'x'.repeat(MAX_LOCATION_LENGTH + 1);
              filterCityOptions(search.value);
              const tooLongOffersAdd = !document.getElementById('ca-city-add').hidden;

              return {
                bound: MAX_LOCATION_SELECTIONS,
                maxLength: MAX_LOCATION_LENGTH,
                selected: document.querySelectorAll(
                  '#ca-city-menu .ca-multiselect-option[aria-selected="true"]'
                ).length,
                message: note.textContent,
                visible: getComputedStyle(note).display,
                tooLongOffersAdd
              };
            }
            """
        )
        browser.close()

    assert result == {
        "bound": 12,
        "maxLength": 80,
        "selected": 12,
        "message": "You can pick up to 12 places. Remove one to add another.",
        "visible": "block",
        "tooLongOffersAdd": False,
    }


def test_signup_completion_polls_a_202_until_the_dna_is_built():
    """202 means the extraction is still running, not that it failed."""
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              // Slow enough that the run is still mid-poll when it is
              // sampled below, fast enough not to pad the suite.
              DNA_COMPLETION_POLL_INTERVAL_MS = 120;
              const paths = [];
              let statusCalls = 0;
              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), location.origin).pathname;
                paths.push((options.method || 'GET') + ' ' + path);
                if (path.endsWith('/complete')) {
                  return {
                    ok: true,
                    status: 202,
                    json: async () => ({
                      status: 'in_progress',
                      session_id: 'slow-session',
                      poll: '/career-dna/discovery/slow-session/status'
                    })
                  };
                }
                statusCalls++;
                return {
                  ok: true,
                  status: 200,
                  json: async () => ({
                    session_id: 'slow-session',
                    completion_state: statusCalls < 3 ? 'in_progress' : 'completed',
                    completion_error_reason: null
                  })
                };
              };
              document.getElementById('phase2').style.display = 'block';
              ivSessionId = 'slow-session';
              ivQCount = 7;
              updateDnaProgress();
              const before = document.getElementById('dna-pct').textContent;

              const finished = completeInterview();
              await new Promise(resolve => setTimeout(resolve, 60));
              const midway = {
                status: document.getElementById('dna-status').textContent,
                statusHidden: document.getElementById('dna-status').hidden
              };
              await finished;

              return {
                before,
                midway,
                statusCalls,
                paths,
                progress: document.getElementById('dna-pct').textContent,
                retries: document.querySelectorAll('.iv-msg.ai .ca-next').length,
                messages: document.getElementById('iv-messages').innerText,
                statusHiddenAfter: document.getElementById('dna-status').hidden,
                inputDisabled: document.getElementById('iv-input').disabled
              };
            }
            """
        )
        browser.close()

    assert result["before"] == "70%"
    # The bar does not sit frozen and the panel does not look dead.
    assert result["midway"]["statusHidden"] is False
    assert "Building your Career DNA" in result["midway"]["status"]
    assert result["statusCalls"] == 3
    assert result["paths"][0] == "POST /career-dna/discovery/slow-session/complete"
    assert result["paths"][1:] == [
        "GET /career-dna/discovery/slow-session/status"
    ] * 3
    assert result["progress"] == "100%"
    assert result["retries"] == 0
    assert "couldn't finish" not in result["messages"]
    assert "Great work!" in result["messages"]
    # The crawl is taken down once the answer is known.
    assert result["statusHiddenAfter"] is True


def test_signup_completion_failure_is_plain_language_and_reopens_the_composer():
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              DNA_COMPLETION_POLL_INTERVAL_MS = 20;
              let completeCalls = 0;
              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), location.origin).pathname;
                if (path.endsWith('/complete')) {
                  completeCalls++;
                  if (completeCalls > 1) {
                    return {ok: true, status: 200, json: async () => ({status: 'completed'})};
                  }
                  return {
                    ok: true,
                    status: 202,
                    json: async () => ({
                      status: 'in_progress',
                      session_id: 'failing-session',
                      poll: '/career-dna/discovery/failing-session/status'
                    })
                  };
                }
                return {
                  ok: true,
                  status: 200,
                  json: async () => ({
                    session_id: 'failing-session',
                    completion_state: 'failed',
                    completion_error_reason: 'extraction_provider_timeout'
                  })
                };
              };
              document.getElementById('phase2').style.display = 'block';
              ivSessionId = 'failing-session';
              ivQCount = 7;
              updateDnaProgress();
              await completeInterview();

              const failed = {
                completeCalls,
                messages: document.getElementById('iv-messages').innerText,
                inputDisabled: document.getElementById('iv-input').disabled,
                sendDisabled: document.getElementById('iv-send').disabled,
                processing: ivIsProcessing,
                statusHidden: document.getElementById('dna-status').hidden,
                progress: document.getElementById('dna-pct').textContent
              };

              // The retry re-POSTs /complete, which rejoins the same task.
              document.querySelector('.iv-msg.ai .ca-next').click();
              await new Promise(resolve => setTimeout(resolve, 80));
              return {
                failed,
                completeCalls,
                progress: document.getElementById('dna-pct').textContent,
                retries: document.querySelectorAll('.iv-msg.ai .ca-next').length
              };
            }
            """
        )
        browser.close()

    assert result["failed"]["completeCalls"] == 1
    assert result["failed"]["messages"] == (
        "Building your Career DNA took longer than expected."
        " Retry picks up the same interview — nothing you said is lost.Retry"
    )
    # A dead composer after a failed completion left nothing to do at all.
    assert result["failed"]["inputDisabled"] is False
    assert result["failed"]["sendDisabled"] is False
    assert result["failed"]["processing"] is False
    assert result["failed"]["statusHidden"] is True
    assert result["failed"]["progress"] == "70%"
    assert result["completeCalls"] == 2
    assert result["progress"] == "100%"
    assert result["retries"] == 0


def test_signup_does_not_restart_an_interview_whose_dna_is_already_built():
    """/active answers false for a COMPLETED session. That is not a reset."""
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async (completionState) => {
              const paths = [];
              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), location.origin).pathname;
                paths.push((options.method || 'GET') + ' ' + path);
                if (path.includes('/discovery/active/')) {
                  return {ok: true, status: 200, json: async () => ({active: false})};
                }
                if (path.endsWith('/status')) {
                  return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                      session_id: 'finished-session',
                      completion_state: completionState,
                      completion_error_reason: null
                    })
                  };
                }
                if (path.endsWith('/complete')) {
                  return {ok: true, status: 200, json: async () => ({status: 'completed'})};
                }
                return {ok: true, status: 200, json: async () => ({})};
              };
              personId = 'finished-person';
              localStorage.setItem('starity_person_id', 'finished-person');
              writeDiscoveryStorage('session', 'finished-session');
              document.getElementById('phase2').style.display = 'block';
              ivRecoveryAttempted = false;
              await startDiscoverySession();
              await new Promise(resolve => setTimeout(resolve, 60));
              return {
                paths,
                sessionId: ivSessionId,
                progress: document.getElementById('dna-pct').textContent,
                messages: document.getElementById('iv-messages').innerText
              };
            }
            """,
            "completed",
        )
        browser.close()

    assert "GET /career-dna/discovery/finished-session/status" in result["paths"]
    # The interview is not begun again, so nothing is destroyed.
    assert not any(path.endswith("/discovery/start") for path in result["paths"])
    assert result["sessionId"] == "finished-session"
    assert result["progress"] == "100%"
    assert "Great work!" in result["messages"]


def test_signup_starts_a_new_interview_only_when_the_session_is_unknown():
    """A 404 is the one answer that justifies asking everything again."""
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              const paths = [];
              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), location.origin).pathname;
                paths.push((options.method || 'GET') + ' ' + path);
                if (path.includes('/discovery/active/')) {
                  return {ok: true, status: 200, json: async () => ({active: false})};
                }
                if (path.endsWith('/status')) {
                  return {ok: false, status: 404, json: async () => ({detail: 'unknown'})};
                }
                if (path.endsWith('/discovery/start')) {
                  return {
                    ok: true,
                    status: 200,
                    json: async () => ({
                      session_id: 'fresh-session',
                      message: 'Tell me about the work you are proudest of.',
                      planned_questions: 10
                    })
                  };
                }
                return {ok: true, status: 200, json: async () => ({})};
              };
              personId = 'fresh-person';
              localStorage.setItem('starity_person_id', 'fresh-person');
              writeDiscoveryStorage('session', 'stale-session');
              document.getElementById('phase2').style.display = 'block';
              ivRecoveryAttempted = false;
              await startDiscoverySession();
              return {
                paths,
                sessionId: ivSessionId,
                storedSession: readDiscoveryStorage('session'),
                messages: document.getElementById('iv-messages').innerText
              };
            }
            """
        )
        browser.close()

    assert "GET /career-dna/discovery/stale-session/status" in result["paths"]
    assert any(path.endswith("/discovery/start") for path in result["paths"])
    assert result["sessionId"] == "fresh-session"
    assert result["storedSession"] == "fresh-session"
    assert "proudest of" in result["messages"]


def test_signup_recovery_does_not_reset_when_the_session_state_cannot_be_read():
    """Silence is not a 404, so it must not cost somebody their interview."""
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              const paths = [];
              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url), location.origin).pathname;
                paths.push((options.method || 'GET') + ' ' + path);
                if (path.includes('/discovery/active/')) {
                  return {ok: true, status: 200, json: async () => ({active: false})};
                }
                if (path.endsWith('/status')) {
                  return {ok: false, status: 503, json: async () => ({detail: 'busy'})};
                }
                return {ok: true, status: 200, json: async () => ({})};
              };
              personId = 'held-person';
              localStorage.setItem('starity_person_id', 'held-person');
              writeDiscoveryStorage('session', 'held-session');
              document.getElementById('phase2').style.display = 'block';
              ivRecoveryAttempted = false;
              await startDiscoverySession();
              return {
                startedAnyway: paths.some(path => path.endsWith('/discovery/start')),
                storedSession: readDiscoveryStorage('session'),
                retries: Array.from(
                  document.querySelectorAll('.iv-msg.ai .ca-next'),
                  button => button.textContent
                )
              };
            }
            """
        )
        browser.close()

    assert result["startedAnyway"] is False
    assert result["storedSession"] == "held-session"
    assert result["retries"] == ["Retry"]


@pytest.mark.parametrize("width,height", [(390, 844), (360, 640)])
def test_signup_onboarding_fits_a_phone(width: int, height: int):
    """Every step of the wizard, including the two-column interview."""
    sync_api = _require_browser_tests()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": width, "height": height})
        page.goto(
            f"{base_url}/product/signup.html",
            wait_until="domcontentloaded",
        )
        result = page.evaluate(
            """
            async () => {
              window.fetch = async () => ({
                ok: true,
                status: 200,
                json: async () => ({person_id: 'p', has_resume: false, resume_text: ''})
              });
              const overflow = () => Math.max(
                0,
                document.documentElement.scrollWidth - window.innerWidth
              );
              const widest = () => {
                let worst = '';
                let by = 0;
                document.querySelectorAll('#page-analysis *, .page.active *')
                  .forEach(el => {
                    const right = el.getBoundingClientRect().right;
                    if (right - window.innerWidth > by) {
                      by = right - window.innerWidth;
                      worst = el.id || el.className || el.tagName;
                    }
                  });
                return {worst, by: Math.round(by)};
              };
              const steps = {};
              steps.signup = {overflow: overflow(), widest: widest()};

              showPage('page-resume');
              steps.resume = {
                overflow: overflow(),
                widest: widest(),
                dropzone: document.querySelector('.dropzone').getBoundingClientRect().width
              };

              showPage('page-analysis');
              caStep = 0;
              renderCard(caQuestions[caStep], caStep);
              steps.question = {overflow: overflow(), widest: widest()};

              caStep = caQuestions.length - 1;
              renderCard(caQuestions[caStep], caStep);
              document.getElementById('ca-city-toggle').click();
              steps.cities = {overflow: overflow(), widest: widest()};

              document.getElementById('phase1').style.display = 'none';
              const interview = document.getElementById('phase2');
              interview.classList.add('interview-active');
              interview.style.display = 'block';
              loadResumePreview();
              addAiMessage('Tell me about a project you are proud of.');
              await new Promise(resolve => setTimeout(resolve, 150));
              const chat = document.querySelector('.iv-chat').getBoundingClientRect();
              const preview = document.getElementById('iv-resume-preview')
                .getBoundingClientRect();
              steps.interview = {
                overflow: overflow(),
                widest: widest(),
                stacked: preview.bottom <= chat.top + 1,
                chatWidth: Math.round(chat.width),
                inputVisible: document.getElementById('iv-input')
                  .getBoundingClientRect().width > 100
              };

              const zoomers = [];
              document.querySelectorAll('input, textarea, select').forEach(el => {
                if (el.type === 'range' || el.type === 'file' || el.hidden) return;
                const size = parseFloat(getComputedStyle(el).fontSize);
                if (size < 16) zoomers.push((el.id || el.className) + ':' + size);
              });
              return {steps, zoomers};
            }
            """
        )
        browser.close()

    for name, step in result["steps"].items():
        assert step["overflow"] == 0, f"{name} overflows by {step['widest']}"
        assert step["widest"]["by"] <= 1, f"{name}: {step['widest']}"
    # iOS zooms in on any focused control under 16px and never zooms back out.
    assert result["zoomers"] == []
    assert result["steps"]["interview"]["stacked"] is True
    assert result["steps"]["interview"]["inputVisible"] is True
    assert result["steps"]["resume"]["dropzone"] > 200
