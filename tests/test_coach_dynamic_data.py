from __future__ import annotations

import http.server
import json
import os
import socketserver
import threading
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

import pytest


ROOT = Path(__file__).resolve().parents[1]
COACH = ROOT / "ui" / "product" / "coach.html"
API_HELPER = ROOT / "ui" / "starity-api.js"


def _source() -> str:
    return COACH.read_text(encoding="utf-8")


def _browser_api():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Starity browser tests")
    return pytest.importorskip("playwright.sync_api")


@contextmanager
def _serve_ui():
    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    handler = lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(  # noqa: E731
        *args,
        directory=str(ROOT / "ui"),
        **kwargs,
    )
    with ReusableTCPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_address[1]}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


def test_coach_loads_accountability_data_for_the_authenticated_owner():
    source = _source()

    assert '"/brain/followup/"+encodeURIComponent(uid())' in source
    assert '"/brain/followup/outbox/"+encodeURIComponent(uid())' in source
    assert '"/brain/followup/options"' in source
    assert '"/billing/status/"+encodeURIComponent(uid())' in source
    assert '"/career-dna/profile/"+encodeURIComponent(uid())' in source
    assert "applyFollowupPreference(response.preference)" in source
    assert "renderRecentCheckins(response.outbox)" in source
    assert "loadRoadmapAccountability()" in source
    assert '"/brain/history/"+encodeURIComponent(uid())' in source
    assert "conversation_history:history" in source
    assert "const sessionId=currentSessionId" in source
    assert "session_id:sessionId" in source
    assert "starity_plan_context:coach:" in source
    assert 'await jpost("brain","/brain/plan/generate",body)' in source
    assert "conversation_history:[]" not in source
    assert 'career_dna_summary:$("#dna")' not in source
    assert 'p.title||"Your plan"' not in source
    assert 'a.due_date||"?"' not in source
    assert 'preview.body||"No preview available."' not in source
    assert 'd.message || "Let\'s start your career discovery."' not in source
    assert 'd.message || "Could you say that again?"' not in source
    assert "Everything is transcribed and saved" not in source
    assert "based on your resume" not in source
    assert "Your roadmap is temporarily unavailable" in source
    assert "Recent check-ins are temporarily unavailable" in source

    init = source[source.index("(async function init()") :]
    assert init.index("await _bootstrapIdentity()") < init.index(
        'requestedPanel==="roadmap"'
    )
    assert init.index('requestedPanel==="roadmap"') < init.index(
        "loadRoadmapAccountability()"
    )


def test_logout_clears_coach_retry_and_transcript_snapshots():
    source = API_HELPER.read_text(encoding="utf-8")

    assert "'starity_discovery_'" in source
    assert "'starity_plan_context:'" in source
    assert "'starity_plan_request:'" in source
    assert "identityPrefixes.some" in source


def test_coach_roadmap_drawer_renders_saved_dynamic_data_after_identity():
    sync_api = _browser_api()
    requested_paths: list[str] = []
    plan_generation_bodies: list[dict[str, object]] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        requested_paths.append(path)
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/sessions/" in path:
            route.fulfill(json={"sessions": []})
        elif "/billing/status/" in path:
            route.fulfill(json={"plan": "premium", "status": "active"})
        elif path.endswith("/brain/plan/generate"):
            plan_generation_bodies.append(
                json.loads(route.request.post_data or "{}")
            )
            route.fulfill(
                json={
                        "plan": {
                            "title": "Fresh server roadmap",
                            "horizon": "30 days",
                            "summary": "Generated from current history",
                            "action_points": [
                                {
                                    "title": "Document the target role",
                                    "why": "The current goal needs a clear target.",
                                    "how": "Write a one-page brief in one hour.",
                                    "done_when": "The brief is reviewed.",
                                    "due_date": "2026-10-01",
                                    "status": "pending",
                                }
                            ],
                    }
                }
            )
        elif "/brain/history/" in path:
            route.fulfill(
                json={
                    "turns": [
                        {"role": "user", "text": "Current user goal"},
                        {"role": "assistant", "text": "Current coach reply"},
                    ]
                }
            )
        elif "/brain/plan/" in path:
            route.fulfill(
                json={
                    "plan": {
                        "title": "Server roadmap",
                        "horizon": "45 days",
                        "summary": "Loaded from the saved plan",
                        "action_points": [],
                    }
                }
            )
        elif "/brain/followup/outbox/" in path:
            route.fulfill(
                json={
                    "outbox": [
                        {
                            "channel": "whatsapp",
                            "body": "Server-generated accountability check-in",
                            "status": "sent",
                            "at": "2026-09-03T08:30:00+00:00",
                        }
                    ]
                }
            )
        elif path.endswith("/brain/followup/options"):
            route.fulfill(
                json={
                    "channels": ["webapp", "whatsapp"],
                    "frequencies": [
                        "daily", "every_2_days", "weekly", "biweekly"
                    ],
                    "defaults": {
                        "channel": "webapp",
                        "frequency": "weekly",
                    },
                }
            )
        elif "/brain/followup/" in path:
            route.fulfill(
                json={
                    "preference": {
                        "consent": True,
                        "channel": "whatsapp",
                        "frequency": "every_2_days",
                        "whatsapp_number": "+919876543210",
                    }
                }
            )
        else:
            route.fulfill(json={})

    def handle_career_dna(route):
        requested_paths.append(urlparse(route.request.url).path)
        route.fulfill(json={"person_id": "owner /1", "skills": []})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        executable = os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE", "")
        browser = playwright.chromium.launch(executable_path=executable or None)
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8001/**", handle_career_dna)
        page.route("http://localhost:8000/**", handle_brain)
        page.goto(
            f"{base_url}/product/coach.html?panel=roadmap&user=owner%20%2F1",
            wait_until="domcontentloaded",
        )

        page.get_by_text("Server roadmap", exact=True).wait_for()
        page.locator("#checkOut .check").wait_for()
        assert "Server-generated accountability check-in" in page.locator(
            "#checkOut"
        ).inner_text()

        assert page.locator("#channel").input_value() == "whatsapp"
        assert page.locator("#freq").input_value() == "every_2_days"
        assert page.locator("#consent").is_checked()
        assert page.locator("#wanum").input_value() == "+919876543210"
        assert page.locator("#waWrap").is_visible()
        assert page.locator("#upgradeLink").is_visible()
        assert page.locator("#upgradeLink").get_attribute("data-plan") == "premium"
        assert page.locator("#dnaStatus").inner_text() == "Career DNA profile available"
        assert "/brain/plan/owner%20%2F1" in requested_paths
        assert "/brain/followup/owner%20%2F1" in requested_paths
        assert "/brain/followup/outbox/owner%20%2F1" in requested_paths
        assert "/billing/status/owner%20%2F1" in requested_paths
        assert "/career-dna/profile/owner%20%2F1" in requested_paths
        assert "/brain/plan/" not in requested_paths

        page.locator("#buildPlan").click()
        page.get_by_text("Fresh server roadmap", exact=True).wait_for()
        assert len(plan_generation_bodies) == 1
        generated = plan_generation_bodies[0]
        assert generated["user_id"] == "owner /1"
        assert generated["message"] == "Build my roadmap from our conversation."
        assert generated["conversation_history"] == [
            {"role": "user", "content": "Current user goal"},
            {"role": "assistant", "content": "Current coach reply"},
        ]
        assert generated["session_id"]
        assert len(str(generated["request_id"])) >= 8
        browser.close()
