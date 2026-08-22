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
              await startCareerAnalysis();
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
                      user: {person_id: 'authenticated-person'},
                      csrf_token: sessionCsrf
                    })
                  };
                }
                if (call.url.endsWith('/career-dna/ingest/resume/reserve')) {
                  return {ok: true, json: async () => ({upload_order: 1})};
                }
                if (call.url.endsWith('/career-dna/ingest/resume/upload')) {
                  return {ok: true, json: async () => ({status: 'success'})};
                }
                throw new Error('Unexpected request: ' + call.url);
              };
              _authConfig = {
                google_client_id: 'client.apps.googleusercontent.com',
                csrf_token: loginCsrf
              };
              await _onGoogleCredential({credential: 'google-credential'});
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
                loginCsrfAfterAuth: _authConfig.csrf_token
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
                      user: {person_id: 'returning-person'},
                      csrf_token: sessionCsrf
                    })
                  };
                }
                if (call.url.endsWith('/career-dna/ingest/resume/reserve')) {
                  return {ok: true, json: async () => ({upload_order: 2})};
                }
                if (call.url.endsWith('/career-dna/ingest/resume/upload')) {
                  return {ok: true, json: async () => ({status: 'success'})};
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
              return {calls, personId};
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
    }


@pytest.mark.parametrize(
    ("upload_status", "upload_body", "expected_error"),
    [
        (503, {"detail": "parser unavailable"}, "Resume upload failed"),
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
                  return {ok: true, json: async () => ({upload_order: 1})};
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
        "inputDisabled": True,
        "messages": (
            "Thank you. I have enough context to build your Career DNA."
            "We couldn't finish building your Career DNA.Retry"
        ),
        "retries": ["Retry"],
        "analyzing": False,
    }


@pytest.mark.parametrize(
    ("failure_status", "failure_body"),
    [
        (503, {"detail": "provider unavailable"}),
        (200, {}),
    ],
)
def test_signup_discovery_message_http_failure_restores_answer_for_retry(
    failure_status,
    failure_body,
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
        "messages": "Your answer was not saved.Retry",
    }
    assert result["requestBodies"] == [
        {"message": "I reduced latency by 40%"},
        {"message": "I reduced latency by 40%"},
    ]
    assert result["input"] == ""
    assert result["processing"] is False
    assert result["userMessages"] == 1
    assert result["questionCount"] == 3
    assert result["dnaPct"] == 30
    assert result["displayedPct"] == "30%"
    assert result["retries"] == []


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
