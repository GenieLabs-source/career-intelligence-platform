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
PRODUCT = ROOT / "ui" / "product"


def _page(name: str) -> str:
    return (PRODUCT / name).read_text(encoding="utf-8")


def _browser_api():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Starity browser tests")
    return pytest.importorskip("playwright.sync_api")


@contextmanager
def _serve_ui():
    ui_dir = ROOT / "ui"

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    handler = lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(  # noqa: E731
        *args,
        directory=str(ui_dir),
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


def test_product_coach_uses_owned_session_and_fail_closed_service_contracts():
    source = _page("coach.html")

    assert "await window.StarityAPI.session()" in source
    assert '|| "demo-junior-1"' in source
    assert "window.location.replace(window.StarityAPI.signInURL())" in source
    assert "fetch(" not in source
    assert "window.StarityAPI.brain" in source
    assert "window.StarityAPI.careerDna" in source
    assert "if(!response.ok)" in source
    assert 'encodeURIComponent(discoverySessionId)+"/complete"' in source
    assert 'result.status!=="completed"' in source
    assert 'retry.id="discoveryCompleteRetry"' in source
    assert "Math.min(95" in source
    assert '"/billing/voice-usage"' not in source
    assert '"/voice/session/end"' in source
    assert "session_token:token" in source
    assert '"/brain/followup/preview/"+encodeURIComponent(uid())' in source
    assert "request_id:attempt.requestId" in source
    assert "request_id:requestId" in source
    assert "let sendInFlight=false" in source
    assert 'retry.className="redo-btn message-retry-btn"' in source
    assert 'onError:error=>void handleVoiceError(generation,error)' in source
    error_handler = source[
        source.index("async function handleVoiceError"):
        source.index("async function finalizeVoiceSession")
    ]
    assert "await recoverVoiceTranscript(generation,error)" in error_handler
    assert "await teardownVoice(generation,true)" in error_handler
    assert "voiceTeardownStarted" in source
    assert "await Promise.allSettled(tasks)" in source
    assert "starity_plan_request:" in source
    assert "request_id:planGenerationRequestId" in source

    logout = source[source.index('$("#logout").onclick') :]
    assert logout.index("if(!response.ok)") < logout.index(
        "window.StarityAPI.clearIdentity()"
    )


def test_product_pricing_keeps_checkout_bound_to_authenticated_owner():
    source = _page("pricing.html")

    assert "await window.StarityAPI.session()" in source
    assert "window.location.replace(window.StarityAPI.signInURL())" in source
    assert "fetch(" not in source
    assert "window.StarityAPI.request(url,options)" in source
    assert "if(!response.ok)" in source
    assert "encodeURIComponent(uid())" in source
    assert "const checkoutPersonId=uid()" in source
    assert "user_id:checkoutPersonId,plan" in source
    assert "verifyPayment(checkoutPersonId,plan,resp)" in source
    assert "verification.verified!==true" in source
    assert "for(let attempt=0;attempt<3;attempt++)" in source
    assert '<div class="cfgrow" hidden>' in source

    logout = source[source.index("$('#logout').onclick") :]
    assert logout.index("if(!response.ok)") < logout.index(
        "window.StarityAPI.clearIdentity()"
    )


def test_product_coach_completion_failure_stays_retryable_until_completed():
    sync_api = _browser_api()
    completion_calls = 0
    career_urls: list[str] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/sessions/" in path:
            route.fulfill(json={"sessions": []})
        else:
            route.fulfill(json={})

    def handle_career_dna(route):
        nonlocal completion_calls
        career_urls.append(route.request.url)
        path = urlparse(route.request.url).path
        if path.endswith("/career-dna/discovery/start"):
            route.fulfill(
                json={
                    "session_id": "session /?1",
                    "message": "Opening discovery question",
                    "turn": 1,
                    "max_turns": 2,
                }
            )
        elif path.endswith("/message"):
            route.fulfill(
                json={
                    "message": "Final discovery response",
                    "turn": 2,
                    "max_turns": 2,
                    "status": "ready_to_complete",
                }
            )
        elif path.endswith("/complete"):
            completion_calls += 1
            if completion_calls == 1:
                route.fulfill(
                    status=502,
                    json={
                        "detail": {
                            "reason": "temporary extraction failure",
                            "retryable": True,
                        }
                    },
                )
            else:
                route.fulfill(json={"status": "completed"})
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.route("http://localhost:8001/**", handle_career_dna)
        page.goto(
            f"{base_url}/product/coach.html?mode=discovery&user=owner%20%2F1",
            wait_until="domcontentloaded",
        )

        page.get_by_text("Opening discovery question", exact=True).wait_for()
        page.locator("#input").fill("My final answer")
        page.locator("#send").click()

        retry = page.get_by_role("button", name="Retry finishing Career DNA")
        retry.wait_for()
        assert page.locator("#disc-pct").text_content() == "95%"
        assert page.get_by_text("Your Career DNA has been built!", exact=False).count() == 0

        retry.click()
        page.get_by_text("Your Career DNA has been built!", exact=False).wait_for()

        assert page.locator("#disc-pct").text_content() == "100%"
        assert completion_calls == 2
        assert any("session%20%2F%3F1/complete" in url for url in career_urls)
        browser.close()


def test_product_coach_chat_retry_reuses_request_without_duplicate_bubble():
    sync_api = _browser_api()
    chat_bodies: list[dict[str, object]] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/sessions/" in path:
            route.fulfill(json={"sessions": []})
        elif path.endswith("/brain/chat"):
            chat_bodies.append(json.loads(route.request.post_data or "{}"))
            if len(chat_bodies) == 1:
                route.fulfill(status=503, json={"detail": "temporary chat failure"})
            else:
                route.fulfill(json={"reply": "Recovered coach reply", "session_id": "chat-1"})
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.goto(
            f"{base_url}/product/coach.html?user=owner-1",
            wait_until="domcontentloaded",
        )

        page.locator("#input").fill("Please review my plan")
        page.evaluate("Promise.all([sendText(), sendText()])")

        retry = page.get_by_role("button", name="Retry message")
        retry.wait_for()
        assert len(chat_bodies) == 1
        assert page.locator(".turn.you .bubble").count() == 1
        assert page.locator("#input").input_value() == "Please review my plan"
        assert page.locator("#input").get_attribute("readonly") is not None

        retry.click()
        page.get_by_text("Recovered coach reply", exact=True).wait_for()

        assert len(chat_bodies) == 2
        assert chat_bodies[0]["request_id"] == chat_bodies[1]["request_id"]
        assert chat_bodies[0]["message"] == chat_bodies[1]["message"]
        assert page.locator(".turn.you .bubble").count() == 1
        assert page.locator("#input").input_value() == ""
        assert page.get_by_role("button", name="Retry message").count() == 0
        browser.close()


def test_product_coach_discovery_retry_preserves_answer_and_request_id():
    sync_api = _browser_api()
    message_bodies: list[dict[str, object]] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/sessions/" in path:
            route.fulfill(json={"sessions": []})
        else:
            route.fulfill(json={})

    def handle_career_dna(route):
        path = urlparse(route.request.url).path
        if path.endswith("/career-dna/discovery/start"):
            route.fulfill(
                json={
                    "session_id": "discovery-1",
                    "message": "Opening question",
                    "turn": 1,
                    "max_turns": 5,
                }
            )
        elif path.endswith("/message"):
            message_bodies.append(json.loads(route.request.post_data or "{}"))
            if len(message_bodies) == 1:
                route.fulfill(status=503, json={"detail": "temporary save failure"})
            else:
                route.fulfill(
                    json={
                        "message": "Answer saved",
                        "turn": 2,
                        "max_turns": 5,
                    }
                )
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.route("http://localhost:8001/**", handle_career_dna)
        page.goto(
            f"{base_url}/product/coach.html?mode=discovery&user=owner-1",
            wait_until="domcontentloaded",
        )

        page.get_by_text("Opening question", exact=True).wait_for()
        page.locator("#input").fill("My important answer")
        page.locator("#send").click()

        retry = page.get_by_role("button", name="Retry answer")
        retry.wait_for()
        assert page.locator("#input").input_value() == "My important answer"
        assert page.locator(".turn.you .bubble").count() == 1

        retry.click()
        page.get_by_text("Answer saved", exact=True).wait_for()

        assert len(message_bodies) == 2
        assert message_bodies[0] == message_bodies[1]
        assert message_bodies[0]["message"] == "My important answer"
        assert message_bodies[0]["request_id"]
        assert page.locator(".turn.you .bubble").count() == 1
        assert page.locator("#input").input_value() == ""
        browser.close()


def test_product_coach_voice_error_tears_down_and_finalizes_once():
    sync_api = _browser_api()
    finalization_bodies: list[dict[str, object]] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/sessions/" in path:
            route.fulfill(json={"sessions": []})
        elif path.endswith("/voice/session/start"):
            route.fulfill(
                json={
                    "session_token": "voice-token-1",
                    "session_id": "voice-session-1",
                    "connection_url": "wss://voice.example/session",
                    "conversation_context": "Existing context",
                }
            )
        elif path.endswith("/voice/session/end"):
            finalization_bodies.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(json={"ok": True, "usage_pending": False})
        else:
            route.fulfill(json={})

    module_source = """
        export const Conversation = {
          startSession: async (options) => {
            window.__voiceOptions = options;
            return {
              endSession: () => {
                window.__providerEndCount = (window.__providerEndCount || 0) + 1;
                return new Promise(() => {});
              }
            };
          }
        };
    """

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.route(
            "https://cdn.jsdelivr.net/npm/@elevenlabs/client@1.15.0/+esm",
            lambda route: route.fulfill(
                body=module_source,
                content_type="application/javascript",
            ),
        )
        page.route("http://localhost:8000/**", handle_brain)
        page.goto(
            f"{base_url}/product/coach.html?user=owner-1",
            wait_until="domcontentloaded",
        )

        mic = page.locator("#mic")
        assert mic.is_disabled()
        assert mic.get_attribute("aria-disabled") == "true"
        assert "coming soon" in mic.inner_text().lower()

        # A normal DOM click on a disabled button must not start voice. Invoke
        # the dormant handler directly afterwards so its teardown guarantees
        # remain covered while voice is unavailable in the product UI.
        mic.evaluate("element => element.click()")
        page.wait_for_timeout(50)
        assert not page.evaluate("Boolean(window.__voiceOptions)")
        mic.evaluate("element => element.onclick()")
        page.wait_for_function("Boolean(window.__voiceOptions)")
        with page.expect_response(lambda response: response.url.endswith("/voice/session/end")):
            page.evaluate("window.__voiceOptions.onError(new Error('provider failed'))")

        assert finalization_bodies == [
            {"user_id": "owner-1", "session_token": "voice-token-1"}
        ]
        assert page.evaluate("window.__providerEndCount") == 1
        assert page.locator("#stage").is_hidden()
        assert not page.locator("#mic").evaluate("element => element.classList.contains('live')")

        page.evaluate(
            """
            window.__voiceOptions.onError(new Error('duplicate provider error'));
            window.__voiceOptions.onDisconnect();
            """
        )
        page.wait_for_timeout(100)
        assert len(finalization_bodies) == 1
        assert page.evaluate("window.__providerEndCount") == 1
        browser.close()


def test_product_pricing_retries_verification_for_the_checkout_owner():
    sync_api = _browser_api()
    order_bodies: list[dict[str, object]] = []
    verification_bodies: list[dict[str, object]] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif path.endswith("/billing/plans"):
            route.fulfill(json={"configured": True, "plans": []})
        elif "/billing/status/" in path:
            route.fulfill(json={"plan": "starter", "status": "active"})
        elif path.endswith("/billing/order"):
            order_bodies.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                json={
                    "key_id": "rzp_test_public",
                    "order_id": "order-1",
                    "amount": 29900,
                    "currency": "INR",
                }
            )
        elif path.endswith("/billing/verify"):
            verification_bodies.append(json.loads(route.request.post_data or "{}"))
            if len(verification_bodies) == 1:
                route.fulfill(status=502, json={"detail": "temporary provider error"})
            else:
                route.fulfill(json={"verified": True, "activated": True})
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.add_init_script(
            """
            window.Razorpay = function Razorpay(options) {
              this.on = () => {};
              this.open = () => {
                Promise.resolve(options.handler({
                  razorpay_order_id: 'order-1',
                  razorpay_payment_id: 'payment-1',
                  razorpay_signature: 'signature-1'
                })).finally(() => { window.__checkoutDone = true; });
              };
            };
            """
        )
        dialogs: list[str] = []
        page.on("dialog", lambda dialog: (dialogs.append(dialog.message), dialog.accept()))
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.goto(
            f"{base_url}/product/pricing.html?user=owner%20%2F1",
            wait_until="domcontentloaded",
        )

        page.locator('.buy[data-plan="starter"]').click()
        # Selecting a plan now opens a review step carrying the optional coupon
        # field; checkout starts when that is confirmed, not on the plan click.
        page.locator("#reviewDialog[open]").wait_for()
        page.locator("#reviewGo").click()
        # A verified payment navigates to the Professional Profile, which tears
        # down this page before its own completion flag can be set. The
        # navigation is the completion signal.
        page.wait_for_url("**/profile.html?upgraded=starter")

        # An empty coupon field must not appear in the order at all.
        assert order_bodies == [{"user_id": "owner /1", "plan": "starter"}]
        assert len(verification_bodies) == 2
        assert all(body["user_id"] == "owner /1" for body in verification_bodies)
        assert all(body["plan"] == "starter" for body in verification_bodies)
        assert not any("could not be confirmed" in message for message in dialogs)
        # The plan grid is gone by now - a verified payment navigates away - so
        # the button's busy state is no longer observable here. The failure
        # path, which stays on this page, is covered separately.
        browser.close()
