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


def _complete_roadmap_action(title: str = "Complete the first step") -> dict[str, str]:
    return {
        "title": title,
        "why": "This follows from the coaching goal.",
        "how": "Spend one focused hour completing the documented step.",
        "done_when": "The result is written down and reviewed.",
        "due_date": "2026-10-01",
        "status": "pending",
    }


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
    # /complete answers 202 while extraction continues; that is a wait, not an
    # error, and the page reaches 100% only once /status settles.
    assert 'result.status==="in_progress"' in source
    assert "await awaitDiscoveryCompletion()" in source
    assert 'status.completion_state==="completed"' in source
    assert 'status.completion_state==="failed"' in source
    assert 'retry.id="discoveryCompleteRetry"' in source
    # The 95% cap is correct for an in-flight interview -- the bug was that
    # 100% never arrived, not the cap itself.
    assert "Math.min(95" in source
    # /discovery/active answers active:false for a COMPLETED session. Only a
    # 404 from /status justifies starting a new interview.
    assert "async function readStoredDiscoveryStatus(sessionId)" in source
    assert "if(response.status===404) return null;" in source
    assert "await adoptDiscoveryStatus(stored)" in source
    # interaction_stored is tri-state: absent means unknown, never false.
    assert "function firstBoolean(" in source
    assert "function mergeInteractionStored(" in source
    assert "error.retryable===false" in source
    assert 'upgrade.id="sendQuotaUpgrade"' in source
    # A terminal failure locks the composer instead of freeing it to re-post
    # the same doomed message under a fresh request_id.
    assert "let pendingSendTerminal=false" in source
    assert "if(sendInFlight||pendingSendTerminal||pendingSend!==attempt) return" in source
    # The raw entitlement key from limits.py never reaches a customer.
    assert "const QUOTA_METRIC_LABELS=" in source
    assert 'chat_daily:"daily coaching messages"' in source
    assert 'roadmaps_total:"roadmaps"' in source
    assert 'voice_minutes_monthly:"monthly voice minutes"' in source
    assert '||"credits"' in source
    # markDiscoveryComplete removes the failure turn; .turn is display:flex,
    # so [hidden] never hid it.
    assert '(retry.closest(".turn")||retry).remove()' in source
    assert '.hidden=true' not in source
    # The bottom tab bar is the one shared asset, never pasted in.
    assert (
        '<script src="starity-mobile-nav.js" data-starity-mobile-nav '
        'data-breakpoint="820"></script>'
    ) in source
    assert '<link rel="stylesheet" href="starity-mobile-nav.css"/>' in source
    assert 'class="mobile-nav"' not in source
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
    assert "const VOICE_PROVIDER_END_TIMEOUT_MS=" in source
    assert "const VOICE_PROVIDER_START_TIMEOUT_MS=30000" in source
    assert "await Promise.race([" in source
    assert "cancelVoiceProviderStart(generation)" in source
    assert "if(abandoned) cleanupLateConversation(conversation)" in source
    assert "voiceFinalizationPromises.has(token)" in source
    assert "if(voiceStartPromise) return voiceStartPromise" in source
    assert "if(pendingStart) await pendingStart" in source
    assert "{keepalive:true}" in source
    assert 'window.addEventListener("pagehide"' in source
    assert "if(sendInFlight||voiceOn||voiceTransitioning||sessionSwitching||logoutInFlight) return" in source
    assert "if(sendInFlight||voiceOn||voiceTransitioning||logoutInFlight) return" in source
    assert "const conversationBlocked=voiceOn||voiceTransitioning||sessionSwitching||logoutInFlight" in source
    assert 'item.setAttribute("aria-disabled",voiceBlocksSessionChange()?"true":"false")' in source
    assert "starity_plan_context:coach:" in source
    assert "let planGenerationInFlight=false" in source
    assert "if(planGenerationInFlight) return" in source
    assert "const body=await preparePlanGenerationBody()" in source
    assert "const sessionId=currentSessionId" in source
    assert 'await jpost("brain","/brain/plan/generate",body)' in source
    assert "await renderPlan(result.plan" in source
    assert "clearPlanGenerationBody();" in source
    assert "Roadmap was not confirmed. Retry safely." in source
    assert "finally{" in source

    logout = source[source.index('$("#logout").onclick') :]
    assert logout.index("await settleVoiceForExit()") < logout.index(
        "await window.StarityAPI.logout()"
    )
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


SESSION_ID = "session /?1"
ENCODED_SESSION_ID = "session%20%2F%3F1"

# POST /complete answers 202 once its own wait passes 25s. The extraction is
# still running; the body is exactly these three keys.
COMPLETE_IN_PROGRESS = {
    "status": "in_progress",
    "session_id": SESSION_ID,
    "poll": f"/career-dna/discovery/{ENCODED_SESSION_ID}/status",
}


def _discovery_status(completion_state: str, reason: str | None = None) -> dict:
    return {
        "session_id": SESSION_ID,
        "person_id": "owner /1",
        "turn_count": 2,
        "phase": "wrap_up",
        "min_turns": 2,
        "max_turns": 2,
        "planned_questions": 2,
        "status": "ready_to_complete",
        "extraction_ready": True,
        "can_complete": True,
        "completion_state": completion_state,
        "completion_error_reason": reason,
    }


def _discovery_routes(on_complete, on_status):
    """The start/message legs are identical across the completion tests."""
    urls: list[str] = []

    def handle(route):
        urls.append(route.request.url)
        path = urlparse(route.request.url).path
        if path.endswith("/career-dna/discovery/start"):
            route.fulfill(
                json={
                    "session_id": SESSION_ID,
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
            on_complete(route)
        elif path.endswith("/status"):
            on_status(route)
        else:
            route.fulfill(json={})

    return handle, urls


def _handle_brain_signed_in(route):
    path = urlparse(route.request.url).path
    if path.endswith("/auth/me"):
        route.fulfill(status=401, json={"detail": "local demo"})
    elif "/brain/sessions/" in path:
        route.fulfill(json={"sessions": []})
    else:
        route.fulfill(json={})


@contextmanager
def _coach_page(sync_api, base_url, query, brain=None, career_dna=None, seed=None):
    with sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 900})
            if seed:
                # Before the page's own scripts, so the state under test is
                # already there on the very first load.
                page.add_init_script(seed)
            page.route("https://**/*", lambda route: route.abort())
            page.route("http://localhost:8000/**", brain or _handle_brain_signed_in)
            page.route(
                "http://localhost:8001/**",
                career_dna or (lambda route: route.fulfill(json={})),
            )
            page.goto(
                f"{base_url}/product/coach.html{query}",
                wait_until="domcontentloaded",
            )
            yield page
        finally:
            browser.close()


def _answer_final_discovery_turn(page):
    page.get_by_text("Opening discovery question", exact=True).wait_for()
    page.locator("#input").fill("My final answer")
    page.locator("#send").click()


# The progress label while the server-side extraction runs. The page used to
# freeze at its 95% cap here with no explanation, which is why the old version
# of this test asserted "95%" and so pinned the stall as correct behaviour.
BUILDING_LABEL = "Building\u2026"
BUILDING_SHOWN = (
    "() => document.getElementById('disc-pct').textContent === 'Building\u2026'"
)


def test_product_coach_completion_polls_the_202_wait_through_to_completed():
    sync_api = _browser_api()
    completion_calls = 0
    status_calls = 0

    def on_complete(route):
        nonlocal completion_calls
        completion_calls += 1
        route.fulfill(status=202, json=COMPLETE_IN_PROGRESS)

    def on_status(route):
        nonlocal status_calls
        status_calls += 1
        route.fulfill(
            json=_discovery_status(
                "completed" if status_calls > 1 else "in_progress"
            )
        )

    handle_career_dna, career_urls = _discovery_routes(on_complete, on_status)

    with _serve_ui() as base_url, _coach_page(
        sync_api,
        base_url,
        "?mode=discovery&user=owner%20%2F1",
        career_dna=handle_career_dna,
    ) as page:
        _answer_final_discovery_turn(page)

        # A 202 is a wait, not a failure: no error surface, and the bar says so.
        page.wait_for_function(BUILDING_SHOWN)
        assert page.locator("#disc-bar").get_attribute("class") == "building"
        assert page.get_by_role("button", name="Retry finishing Career DNA").count() == 0

        page.get_by_text("Your Career DNA has been built!", exact=False).wait_for()

        assert page.locator("#disc-pct").text_content() == "100%"
        assert page.locator("#disc-bar").get_attribute("class") == ""
        # The client polled rather than re-POSTing /complete for every check.
        assert completion_calls == 1
        assert status_calls >= 2
        assert any(f"{ENCODED_SESSION_ID}/status" in url for url in career_urls)


def test_product_coach_completion_failure_stays_retryable_until_completed():
    sync_api = _browser_api()
    completion_calls = 0
    status_calls = 0

    def on_complete(route):
        nonlocal completion_calls
        completion_calls += 1
        route.fulfill(status=202, json=COMPLETE_IN_PROGRESS)

    def on_status(route):
        nonlocal status_calls
        status_calls += 1
        if status_calls == 1:
            route.fulfill(json=_discovery_status("in_progress"))
        elif status_calls == 2:
            route.fulfill(
                json=_discovery_status("failed", "extraction_parse_failed")
            )
        else:
            route.fulfill(json=_discovery_status("completed"))

    handle_career_dna, career_urls = _discovery_routes(on_complete, on_status)

    with _serve_ui() as base_url, _coach_page(
        sync_api,
        base_url,
        "?mode=discovery&user=owner%20%2F1",
        career_dna=handle_career_dna,
    ) as page:
        _answer_final_discovery_turn(page)

        page.wait_for_function(BUILDING_SHOWN)

        retry = page.get_by_role("button", name="Retry finishing Career DNA")
        retry.wait_for()

        # The reason the server gave, not a bare apology.
        assert page.get_by_text("extraction_parse_failed", exact=False).count() >= 1
        assert page.get_by_text("Your Career DNA has been built!", exact=False).count() == 0
        assert page.locator("#disc-pct").text_content() != "100%"
        # The pulse stops with the wait -- an animating bar beside a failure
        # message says two different things at once.
        assert page.locator("#disc-pct").text_content() != BUILDING_LABEL
        assert page.locator("#disc-bar").get_attribute("class") == ""

        retry.click()
        page.get_by_text("Your Career DNA has been built!", exact=False).wait_for()

        assert page.locator("#disc-pct").text_content() == "100%"
        # The failure turn is removed, not hidden: .turn is display:flex, which
        # beats the UA [hidden] rule, so the apology and its dead button sat on
        # screen directly above the success message.
        assert page.get_by_text(
            "I couldn't finish building your Career DNA", exact=False
        ).count() == 0
        assert page.get_by_text("extraction_parse_failed", exact=False).count() == 0
        assert page.locator("#discoveryCompleteRetry").count() == 0
        # The retry re-POSTed /complete against the same encoded session id.
        assert completion_calls == 2
        assert any(f"{ENCODED_SESSION_ID}/complete" in url for url in career_urls)


def test_product_coach_discovery_consults_status_before_a_new_interview():
    """A completed session reports active:false. That is not permission to
    start over -- doing so is what destroyed a finished Career DNA."""
    sync_api = _browser_api()
    starts = 0
    status_calls = 0

    def handle_career_dna(route):
        nonlocal starts, status_calls
        path = urlparse(route.request.url).path
        if path.endswith("/career-dna/discovery/start"):
            starts += 1
            route.fulfill(
                json={
                    "session_id": "a brand new session",
                    "message": "Opening discovery question",
                    "turn": 1,
                    "max_turns": 2,
                }
            )
        elif "/discovery/active/" in path:
            route.fulfill(json={"active": False})
        elif path.endswith("/status"):
            status_calls += 1
            route.fulfill(json=_discovery_status("completed"))
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, _coach_page(
        sync_api,
        base_url,
        "?mode=discovery&user=owner%20%2F1",
        career_dna=handle_career_dna,
        # A session id left behind by the interview that already finished.
        seed=(
            "sessionStorage.setItem("
            "'starity_discovery_session:owner /1', 'session /?1')"
        ),
    ) as page:
        page.get_by_text("Your Career DNA has been built!", exact=False).wait_for()

        assert status_calls >= 1
        assert starts == 0
        assert page.locator("#disc-pct").text_content() == "100%"


@contextmanager
def _chat_coach_page(sync_api, base_url, on_chat):
    bodies: list[dict[str, object]] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/brain/chat"):
            bodies.append(json.loads(route.request.post_data or "{}"))
            on_chat(route, len(bodies))
        else:
            _handle_brain_signed_in(route)

    with _coach_page(sync_api, base_url, "?user=owner-1", brain=handle_brain) as page:
        yield page, bodies


def _send_chat_message(page, text="Please review my plan"):
    page.locator("#input").fill(text)
    page.locator("#send").click()


def test_product_coach_quota_failure_offers_an_upgrade_not_a_dead_retry():
    """402 quota is flat-bodied and retryable:false -- the server re-evaluates
    the same request_id identically, so a retry button cannot succeed."""
    sync_api = _browser_api()

    def on_chat(route, call):
        route.fulfill(
            status=402,
            json={
                "error": "quota_exceeded",
                # The value brain_api/main.py actually sends: the raw
                # entitlement key from limits.py METERED, not a prose label.
                "metric": "chat_daily",
                "limit": 20,
                "plan": "free",
                "upgrade": True,
                "interaction_stored": True,
                "retryable": False,
            },
        )

    with _serve_ui() as base_url, _chat_coach_page(
        sync_api, base_url, on_chat
    ) as (page, bodies):
        _send_chat_message(page)

        upgrade = page.locator("#sendQuotaUpgrade")
        upgrade.wait_for()

        assert upgrade.get_attribute("href") == "pricing.html"
        assert page.get_by_role("button", name="Retry message").count() == 0
        # The server stored the turn before doing any model work, and said so.
        assert page.get_by_text(
            "Your message is saved, but I couldn't reply.", exact=False
        ).count() == 1
        assert page.get_by_text("wasn't saved", exact=False).count() == 0
        assert page.get_by_text("all 20", exact=False).count() == 1
        assert page.get_by_text("free", exact=False).count() >= 1
        # A machine token is never rendered to a customer.
        assert page.get_by_text("chat_daily", exact=False).count() == 0
        assert page.get_by_text(
            "You have used all 20 of your daily coaching messages "
            "on the free plan for now.",
            exact=False,
        ).count() == 1
        # The composer is locked, not freed: Send cannot re-post a message the
        # server has already refused. The text stays put so it can be copied.
        assert page.locator("#input").get_attribute("readonly") is not None
        assert page.locator("#send").is_disabled()
        assert page.locator("#input").input_value() == "Please review my plan"
        assert len(bodies) == 1


def test_product_coach_terminal_quota_cannot_be_re_sent_from_the_composer():
    """The point of removing the Retry button is that the send provably cannot
    succeed. Leaving Send live defeated that: it re-posted the same text under
    a FRESH request_id -- so not even idempotent -- and appended a second
    element with id="sendQuotaUpgrade"."""
    sync_api = _browser_api()

    def on_chat(route, call):
        route.fulfill(
            status=402,
            json={
                "error": "quota_exceeded",
                "metric": "chat_daily",
                "limit": 20,
                "plan": "free",
                "upgrade": True,
                "interaction_stored": True,
                "retryable": False,
            },
        )

    with _serve_ui() as base_url, _chat_coach_page(
        sync_api, base_url, on_chat
    ) as (page, bodies):
        _send_chat_message(page)
        page.locator("#sendQuotaUpgrade").wait_for()

        # force=True: a disabled button ignores a real click, and the defect
        # was that it was not disabled at all.
        page.locator("#send").click(force=True)
        page.locator("#input").press("Enter")
        page.wait_for_timeout(500)

        assert len(bodies) == 1
        assert len({body["request_id"] for body in bodies}) == 1
        # An id is unique or the markup is invalid -- and strict-mode locators
        # in this very file break the moment there are two.
        assert page.locator("#sendQuotaUpgrade").count() == 1
        assert page.get_by_role("button", name="Retry message").count() == 0

        # The lock is not a dead end: starting a new chat releases it.
        page.locator("#newBtn").click()
        assert page.locator("#input").get_attribute("readonly") is None
        assert page.locator("#sendQuotaUpgrade").count() == 0


def test_product_coach_bodyless_gateway_error_never_claims_the_message_was_lost():
    """A 504 from the CDN carries no body, so interaction_stored is unknown.
    Boolean() used to collapse that to false and accuse the server of losing a
    turn it had in fact written."""
    sync_api = _browser_api()

    def on_chat(route, call):
        route.fulfill(
            status=504,
            body="<html><body>gateway timeout</body></html>",
            headers={"content-type": "text/html"},
        )

    with _serve_ui() as base_url, _chat_coach_page(
        sync_api, base_url, on_chat
    ) as (page, bodies):
        _send_chat_message(page)

        retry = page.get_by_role("button", name="Retry message")
        retry.wait_for()

        assert page.get_by_text(
            "I couldn't confirm whether your message was saved.", exact=False
        ).count() == 1
        assert page.get_by_text("wasn't saved", exact=False).count() == 0
        assert page.get_by_text("is saved", exact=False).count() == 0
        # Unknown is retryable: the button stays.
        assert page.locator("#sendQuotaUpgrade").count() == 0
        assert len(bodies) == 1


def test_product_coach_stored_turn_wording_survives_a_later_silent_failure():
    """Sticky: once a body has told us the turn is stored, a later failure that
    says nothing must not regress the wording to "wasn't saved"."""
    sync_api = _browser_api()

    def on_chat(route, call):
        if call == 1:
            route.fulfill(
                status=503,
                json={
                    "detail": {
                        "error": "chat_timed_out",
                        "message": "The coach took too long to reply.",
                        "interaction_stored": True,
                        "retryable": True,
                    }
                },
                headers={"retry-after": "5"},
            )
        else:
            route.fulfill(
                status=504,
                body="<html><body>gateway timeout</body></html>",
                headers={"content-type": "text/html"},
            )

    with _serve_ui() as base_url, _chat_coach_page(
        sync_api, base_url, on_chat
    ) as (page, bodies):
        _send_chat_message(page)

        retry = page.get_by_role("button", name="Retry message")
        retry.wait_for()

        assert page.get_by_text(
            "Your message is saved, but I couldn't reply.", exact=False
        ).count() == 1
        # The server's own reason is surfaced, not swallowed.
        assert page.get_by_text(
            "The coach took too long to reply.", exact=False
        ).count() == 1
        assert page.get_by_text("wasn't saved", exact=False).count() == 0

        retry.click()
        page.get_by_role("button", name="Retry message").wait_for()
        page.wait_for_function("() => document.querySelectorAll('.turn').length >= 2")

        assert len(bodies) == 2
        assert bodies[0]["request_id"] == bodies[1]["request_id"]
        # The bodyless second failure knows nothing; the earlier "stored" wins.
        assert page.get_by_text("wasn't saved", exact=False).count() == 0
        assert page.get_by_text(
            "Your message is saved, but I couldn't reply.", exact=False
        ).count() == 1


def test_product_coach_uses_the_shared_bottom_bar_and_clears_the_composer():
    """coach.html carried its own inline top-strip nav. It now includes the one
    shared asset, and the composer -- absolutely positioned, so the shared
    host padding does not move it -- has to clear the bar."""
    sync_api = _browser_api()

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if "/brain/sessions/" in path:
            route.fulfill(
                json={
                    "sessions": [
                        {
                            "session_id": "session-1",
                            "title": "Coaching conversation",
                            "started_at": "2026-09-16T08:00:00Z",
                        }
                    ]
                }
            )
        elif "/brain/history/" in path:
            route.fulfill(
                json={
                    "turns": [
                        {"role": "user", "text": f"Message {index}"}
                        if index % 2
                        else {"role": "assistant", "text": f"Reply {index}"}
                        for index in range(1, 25)
                    ]
                }
            )
        else:
            _handle_brain_signed_in(route)

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            for width, phone in ((390, True), (821, False)):
                page = browser.new_page(viewport={"width": width, "height": 844})
                page.route("https://**/*", lambda route: route.abort())
                page.route("http://localhost:8000/**", handle_brain)
                page.route("http://localhost:8001/**", lambda route: route.fulfill(json={}))
                # "load", not "domcontentloaded": the aborted Google Fonts
                # sheet is render-blocking, and Chromium hands back stale
                # computed styles while one is in flight.
                page.goto(f"{base_url}/product/coach.html?user=owner-1", wait_until="load")
                page.get_by_text("Message 1", exact=True).wait_for()

                measured = page.evaluate(
                    """
                    () => {
                      const nav = document.querySelector('nav.mobile-nav');
                      const thread = document.querySelector('.thread');
                      thread.scrollTop = thread.scrollHeight;
                      const turns = document.querySelectorAll('#inner .turn');
                      const last = turns[turns.length - 1];
                      const composer = document.querySelector('.composer');
                      const cwrap = document.querySelector('.cwrap');
                      return {
                        viewportWidth: window.innerWidth,
                        documentWidth: document.documentElement.scrollWidth,
                        railDisplay: getComputedStyle(
                          document.querySelector('.rail')
                        ).display,
                        navDisplay: nav ? getComputedStyle(nav).display : 'missing',
                        navTop: nav ? Math.round(nav.getBoundingClientRect().top) : -1,
                        navBottom: nav
                          ? Math.round(nav.getBoundingClientRect().bottom) : -1,
                        navLinks: nav ? nav.querySelectorAll('a').length : 0,
                        linkHeight: nav ? Math.round(
                          nav.querySelector('a').getBoundingClientRect().height
                        ) : -1,
                        activeLabel: nav ? (
                          nav.querySelector('a[aria-current="page"]') || {}
                        ).textContent : '',
                        composerBottom: Math.round(
                          composer.getBoundingClientRect().bottom
                        ),
                        cwrapTop: Math.round(cwrap.getBoundingClientRect().top),
                        lastTurnBottom: Math.round(
                          last.getBoundingClientRect().bottom
                        ),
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
                )

                if not phone:
                    # Just above this page's 820px sidebar breakpoint the rail
                    # is back and the bar is gone. Never both, never neither.
                    assert measured["railDisplay"] != "none"
                    assert measured["navDisplay"] == "none"
                    page.close()
                    continue

                assert measured["railDisplay"] == "none"
                assert measured["navDisplay"] == "grid"
                # Six destinations plus Sign out, which otherwise only exists
                # inside the hidden rail.
                assert measured["navLinks"] == 7
                assert measured["activeLabel"] == "Coach"
                assert measured["navBottom"] == 844
                assert measured["linkHeight"] >= 44
                # The composer is not hidden behind the bar...
                assert measured["composerBottom"] <= measured["navTop"]
                # ...and the last message is reachable above the composer.
                assert measured["lastTurnBottom"] <= measured["cwrapTop"]
                # iOS Safari zooms the page when a focused control is under 16px.
                assert measured["smallControls"] == 0
                assert measured["documentWidth"] <= measured["viewportWidth"]
                page.close()
        finally:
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


def test_product_coach_roadmap_retry_reuses_the_complete_persisted_body():
    sync_api = _browser_api()
    generated_bodies: list[dict[str, object]] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/sessions/" in path:
            session_id = "session-2" if generated_bodies else "session-1"
            route.fulfill(
                json={
                    "sessions": [
                        {
                            "session_id": session_id,
                            "title": "Roadmap conversation",
                            "started_at": "2026-09-16T08:00:00Z",
                        }
                    ]
                }
            )
        elif "/brain/history/" in path:
            session_id = route.request.url.split("session_id=", 1)[-1]
            route.fulfill(
                json={
                    "turns": [
                        {"role": "user", "text": f"Goal from {session_id}"},
                        {"role": "assistant", "text": "Coach response"},
                    ]
                }
            )
        elif path.endswith("/brain/plan/generate"):
            generated_bodies.append(json.loads(route.request.post_data or "{}"))
            if len(generated_bodies) == 1:
                route.fulfill(
                    status=503,
                    json={
                        "detail": {
                            "error": "plan_persistence_unavailable",
                            "message": "Your roadmap could not be saved. Please retry.",
                            "retryable": True,
                        }
                    },
                )
            else:
                route.fulfill(
                    json={
                        "plan": {
                            "title": "Recovered coach roadmap",
                            "horizon": "30 days",
                            "summary": "Recovered safely",
                            "action_points": [_complete_roadmap_action()],
                        }
                    }
                )
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.route("http://localhost:8001/**", lambda route: route.fulfill(json={}))
        page.goto(
            f"{base_url}/product/coach.html?panel=roadmap&user=owner-1",
            wait_until="domcontentloaded",
        )
        page.wait_for_function("currentSessionId === 'session-1'")
        page.evaluate(
            """
            window.__roadmapOriginalJget = jget;
            jget = async function (path) {
              const result = await window.__roadmapOriginalJget(path);
              if (typeof path === 'string' && path.includes('/brain/history/')) {
                currentSessionId = 'session-2';
              }
              return result;
            };
            """
        )

        page.evaluate(
            "document.getElementById('buildPlan').onclick(); "
            "document.getElementById('buildPlan').onclick();"
        )
        page.get_by_text(
            "Your roadmap could not be saved. Please retry.", exact=True
        ).wait_for()

        assert len(generated_bodies) == 1
        first_body = generated_bodies[0]
        assert first_body["session_id"] == "session-1"
        assert first_body["conversation_history"][0]["content"].startswith(
            "Goal from session-1"
        )
        assert page.evaluate(
            "JSON.parse(sessionStorage.getItem("
            "'starity_plan_context:coach:owner-1'))"
        ) == first_body
        assert page.locator("#buildPlan").is_enabled()

        page.reload(wait_until="domcontentloaded")
        page.wait_for_function("currentSessionId === 'session-2'")
        page.locator("#buildPlan").click()
        page.get_by_text("Recovered coach roadmap", exact=True).wait_for()

        assert len(generated_bodies) == 2
        assert generated_bodies[1] == first_body
        assert page.evaluate(
            "sessionStorage.getItem('starity_plan_context:coach:owner-1')"
        ) is None
        assert page.locator("#buildPlan").is_enabled()
        assert page.locator("#buildPlan").text_content() == (
            "✦ Build my roadmap & timeline"
        )
        browser.close()


def test_product_roadmap_saved_result_survives_list_refresh_failure():
    sync_api = _browser_api()
    generated_bodies: list[dict[str, object]] = []
    plan_list_calls = 0

    def handle_brain(route):
        nonlocal plan_list_calls
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/plans/" in path:
            plan_list_calls += 1
            route.fulfill(json={"plans": []} if plan_list_calls == 1 else {})
        elif "/brain/sessions/" in path:
            route.fulfill(json={"sessions": []})
        elif path.endswith("/brain/plan/generate"):
            generated_bodies.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                json={
                    "plan": {
                        "title": "Durably saved roadmap",
                        "horizon": "30 days",
                        "summary": "The save succeeded before refresh failed.",
                        "action_points": [_complete_roadmap_action()],
                    }
                }
            )
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.add_init_script("localStorage.setItem('gc_uid', 'refresh-owner');")
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.goto(f"{base_url}/product/roadmap.html", wait_until="domcontentloaded")
        page.get_by_text("No active roadmaps yet", exact=True).wait_for()

        page.locator("#newPlan").click()
        page.get_by_text(
            "Your roadmap was saved, but the list could not be refreshed. "
            "Refresh this page to see it.",
            exact=True,
        ).wait_for()

        assert len(generated_bodies) == 1
        assert plan_list_calls == 2
        assert page.locator("#toast").text_content() == (
            "Roadmap saved. Refresh to see it."
        )
        assert page.evaluate(
            "sessionStorage.getItem("
            "'starity_plan_context:roadmap:refresh-owner') !== null"
        )
        assert page.locator("#newPlan").is_enabled()
        browser.close()


def test_product_roadmap_ambiguous_transport_failure_keeps_safe_retry():
    sync_api = _browser_api()
    generated_bodies: list[dict[str, object]] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/plans/" in path:
            route.fulfill(json={"plans": []})
        elif "/brain/sessions/" in path:
            route.fulfill(json={"sessions": []})
        elif path.endswith("/brain/plan/generate"):
            generated_bodies.append(json.loads(route.request.post_data or "{}"))
            route.abort("connectionfailed")
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.add_init_script("localStorage.setItem('gc_uid', 'ambiguous-owner');")
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.goto(f"{base_url}/product/roadmap.html", wait_until="domcontentloaded")
        page.get_by_text("No active roadmaps yet", exact=True).wait_for()

        page.locator("#newPlan").click()
        page.get_by_text(
            "Roadmap was not confirmed. Retry safely.", exact=True
        ).wait_for()

        assert len(generated_bodies) == 1
        assert page.evaluate(
            "JSON.parse(sessionStorage.getItem("
            "'starity_plan_context:roadmap:ambiguous-owner'))"
        ) == generated_bodies[0]
        assert page.locator("#newPlan").is_enabled()
        browser.close()


def test_product_roadmap_retry_skips_profile_and_reuses_persisted_body():
    sync_api = _browser_api()
    generated_bodies: list[dict[str, object]] = []
    requested_paths: list[str] = []
    sessions_calls = 0
    history_calls = 0

    def handle_brain(route):
        nonlocal sessions_calls, history_calls
        path = urlparse(route.request.url).path
        requested_paths.append(path)
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/plans/" in path:
            plans = []
            if len(generated_bodies) > 1:
                plans = [
                    {
                        "id": "11111111-1111-4111-8111-111111111111",
                        "status": "active",
                        "title": "Recovered standalone roadmap",
                        "summary": "Loaded after the idempotent retry",
                        "action_points": [],
                    }
                ]
            route.fulfill(json={"plans": plans})
        elif "/brain/sessions/" in path:
            sessions_calls += 1
            route.fulfill(
                json={
                    "sessions": [
                        {
                            "session_id": "latest-session",
                            "title": "Latest coaching conversation",
                        }
                    ]
                }
            )
        elif "/brain/history/" in path:
            history_calls += 1
            route.fulfill(
                json={
                    "turns": [
                        {"role": "user", "text": "Move into product leadership"},
                        {"role": "assistant", "text": "Build evidence first"},
                    ]
                }
            )
        elif path.endswith("/brain/plan/generate"):
            generated_bodies.append(json.loads(route.request.post_data or "{}"))
            if len(generated_bodies) == 1:
                route.fulfill(
                    status=503,
                    json={
                        "detail": {
                            "error": "plan_generation_unavailable",
                            "message": "Your roadmap could not be generated. Please retry.",
                            "retryable": True,
                        }
                    },
                )
            else:
                route.fulfill(
                    json={
                        "plan": {
                            "title": "Recovered standalone roadmap",
                            "horizon": "90 days",
                            "summary": "Recovered safely",
                            "action_points": [_complete_roadmap_action()],
                        }
                    }
                )
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.add_init_script("localStorage.setItem('gc_uid', 'roadmap-owner');")
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.goto(
            f"{base_url}/product/roadmap.html",
            wait_until="domcontentloaded",
        )
        page.get_by_text("No active roadmaps yet", exact=True).wait_for()

        page.evaluate(
            "document.getElementById('newPlan').onclick(); "
            "document.getElementById('newPlan').onclick();"
        )
        page.get_by_text(
            "Your roadmap could not be generated. Please retry.", exact=True
        ).wait_for()

        assert len(generated_bodies) == 1
        first_body = generated_bodies[0]
        assert first_body == page.evaluate(
            "JSON.parse(sessionStorage.getItem("
            "'starity_plan_context:roadmap:roadmap-owner'))"
        )
        assert first_body["conversation_history"] == [
            {"role": "user", "content": "Move into product leadership"},
            {"role": "assistant", "content": "Build evidence first"},
        ]
        assert "career_dna_summary" not in first_body
        assert not any("/brain/profile/" in path for path in requested_paths)
        assert page.locator("#newPlan").is_enabled()

        page.reload(wait_until="domcontentloaded")
        page.get_by_text("No active roadmaps yet", exact=True).wait_for()
        page.locator("#newPlan").click()
        page.get_by_text("Recovered standalone roadmap", exact=True).wait_for()
        page.get_by_text("Your roadmap was created and saved.", exact=True).wait_for()

        assert len(generated_bodies) == 2
        assert generated_bodies[1] == first_body
        assert sessions_calls == 1
        assert history_calls == 1
        assert page.evaluate(
            "sessionStorage.getItem("
            "'starity_plan_context:roadmap:roadmap-owner')"
        ) is None
        assert page.locator("#newPlan").is_enabled()
        assert page.locator("#newPlan").text_content() == (
            "✦ Build from conversation"
        )
        browser.close()


def test_product_roadmap_cleanup_failure_does_not_turn_save_into_failure():
    sync_api = _browser_api()
    generated_bodies: list[dict[str, object]] = []

    def handle_brain(route):
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif "/brain/plans/" in path:
            plans = []
            if generated_bodies:
                plans = [
                    {
                        "id": "22222222-2222-4222-8222-222222222222",
                        "status": "active",
                        "title": "Saved despite cleanup failure",
                        "action_points": [],
                    }
                ]
            route.fulfill(json={"plans": plans})
        elif "/brain/sessions/" in path:
            route.fulfill(json={"sessions": []})
        elif path.endswith("/brain/plan/generate"):
            generated_bodies.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(
                json={
                    "plan": {
                        "title": "Saved despite cleanup failure",
                        "horizon": "30 days",
                        "summary": "The save completed before cleanup",
                        "action_points": [_complete_roadmap_action()],
                    }
                }
            )
        else:
            route.fulfill(json={})

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        page.add_init_script("localStorage.setItem('gc_uid', 'cleanup-owner');")
        page.route("https://**/*", lambda route: route.abort())
        page.route("http://localhost:8000/**", handle_brain)
        page.goto(
            f"{base_url}/product/roadmap.html",
            wait_until="domcontentloaded",
        )
        page.get_by_text("No active roadmaps yet", exact=True).wait_for()
        page.evaluate(
            """
            window.__originalSessionRemoveItem =
              sessionStorage.removeItem.bind(sessionStorage);
            Object.defineProperty(sessionStorage, 'removeItem', {
              configurable: true,
              value: function (key) {
                if (key === 'starity_plan_context:roadmap:cleanup-owner') {
                  throw new DOMException('storage unavailable', 'SecurityError');
                }
                return window.__originalSessionRemoveItem(key);
              }
            });
            """
        )

        page.locator("#newPlan").click()
        page.get_by_text("Saved despite cleanup failure", exact=True).wait_for()
        page.get_by_text(
            "Your roadmap was created and saved. Refresh before building another roadmap.",
            exact=True,
        ).wait_for()

        assert len(generated_bodies) == 1
        assert page.evaluate(
            "sessionStorage.getItem("
            "'starity_plan_context:roadmap:cleanup-owner') !== null"
        )
        assert page.locator("#newPlan").is_enabled()
        assert "not created" not in page.locator("#toast").text_content().lower()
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
    request_order: list[str] = []
    chat_requests: list[dict[str, object]] = []
    history_requests: list[str] = []
    voice_start_count = 0

    def handle_brain(route):
        nonlocal voice_start_count
        path = urlparse(route.request.url).path
        if path.endswith("/auth/me"):
            route.fulfill(status=401, json={"detail": "local demo"})
        elif path.endswith("/auth/logout"):
            request_order.append("logout")
            route.fulfill(json={"ok": True})
        elif "/brain/sessions/" in path:
            route.fulfill(json={"sessions": []})
        elif "/brain/history/" in path:
            history_requests.append(path)
            route.fulfill(json={"turns": []})
        elif path.endswith("/brain/chat"):
            chat_requests.append(json.loads(route.request.post_data or "{}"))
            route.fulfill(json={})
        elif path.endswith("/voice/session/start"):
            voice_start_count += 1
            route.fulfill(
                json={
                    "session_token": f"voice-token-{voice_start_count}",
                    "session_id": f"voice-session-{voice_start_count}",
                    "connection_url": "wss://voice.example/session",
                    "conversation_context": "Existing context",
                }
            )
        elif path.endswith("/voice/session/end"):
            body = json.loads(route.request.post_data or "{}")
            finalization_bodies.append(body)
            request_order.append(f"end:{body.get('session_token')}")
            route.fulfill(json={"ok": True, "usage_pending": False})
        else:
            route.fulfill(json={})

    module_source = """
        export const Conversation = {
          startSession: async (options) => {
            window.__voiceOptions = options;
            window.__voiceOptionsHistory = window.__voiceOptionsHistory || [];
            window.__voiceOptionsHistory.push(options);
            window.__providerSessionCount = (window.__providerSessionCount || 0) + 1;
            const providerSession = window.__providerSessionCount;
            if (providerSession === 3) return new Promise(() => {});
            return {
              endSession: () => {
                window.__providerEndCount = (window.__providerEndCount || 0) + 1;
                window.localStorage.setItem('__testProviderEndCount', String(window.__providerEndCount));
                if (providerSession === 1) return new Promise(() => {});
                return Promise.resolve();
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
        page.wait_for_function("!document.getElementById('mic').disabled")
        assert mic.get_attribute("aria-disabled") == "false"
        assert mic.get_attribute("aria-pressed") == "false"
        assert "coming soon" not in mic.inner_text().lower()

        # A failed text attempt owns the composer until it is retried or
        # abandoned. Voice must not start in parallel with that pending turn.
        page.locator("#input").fill("Please retry this message")
        page.locator("#send").click()
        page.get_by_role("button", name="Retry message").wait_for()
        assert mic.is_disabled()
        assert mic.get_attribute("aria-disabled") == "true"
        page.locator("#newBtnTop").click()
        page.wait_for_function("!document.getElementById('mic').disabled")

        mic.click()
        page.wait_for_function("Boolean(window.__voiceOptions)")
        page.wait_for_function("document.getElementById('mic').classList.contains('live')")
        assert mic.is_enabled()
        assert mic.get_attribute("aria-disabled") == "false"
        assert mic.get_attribute("aria-pressed") == "true"
        assert page.locator("#input").is_disabled()
        assert page.locator("#send").is_disabled()
        assert page.locator("#newBtn").is_disabled()
        assert page.locator("#newBtnTop").is_disabled()

        # The DOM guards are authoritative too: programmatic calls cannot
        # switch sessions or send text while provider callbacks target the
        # active voice conversation.
        page.evaluate(
            """
            document.getElementById('input').value = 'must not send';
            sendText();
            startNewChat();
            loadSession('other-session');
            """
        )
        page.wait_for_timeout(50)
        assert page.evaluate("currentSessionId") == "voice-session-1"
        assert len(chat_requests) == 1  # the deliberate failed text turn above
        assert history_requests == []

        with page.expect_response(lambda response: response.url.endswith("/voice/session/end")):
            page.evaluate("window.__voiceOptions.onError(new Error('provider failed'))")

        assert finalization_bodies == [
            {"user_id": "owner-1", "session_token": "voice-token-1"}
        ]
        assert page.evaluate("window.__providerEndCount") == 1
        assert page.locator("#stage").is_hidden()
        assert not page.locator("#mic").evaluate("element => element.classList.contains('live')")
        assert page.locator("#mic").is_disabled()
        assert page.locator("#mic").get_attribute("aria-pressed") == "false"

        # The provider never resolves its first endSession call. The bounded
        # wait must still restore the controls once backend finalization ends.
        page.wait_for_function("!document.getElementById('mic').disabled", timeout=3000)
        assert page.locator("#input").is_enabled()

        page.evaluate(
            """
            window.__voiceOptions.onError(new Error('duplicate provider error'));
            window.__voiceOptions.onDisconnect();
            """
        )
        page.wait_for_timeout(100)
        assert len(finalization_bodies) == 1
        assert page.evaluate("window.__providerEndCount") == 1

        # Page navigation gets the same finalize-once path. A duplicate
        # disconnect from the provider cannot post the session token again.
        mic.click()
        page.wait_for_function("window.__voiceOptionsHistory.length === 2")
        page.wait_for_function("document.getElementById('mic').classList.contains('live')")
        with page.expect_response(lambda response: response.url.endswith("/voice/session/end")):
            page.evaluate("window.dispatchEvent(new Event('pagehide'))")
        page.wait_for_function("!document.getElementById('mic').disabled")
        page.evaluate("window.__voiceOptionsHistory[1].onDisconnect()")
        page.wait_for_timeout(50)
        assert finalization_bodies[-1] == {
            "user_id": "owner-1",
            "session_token": "voice-token-2",
        }
        assert len(finalization_bodies) == 2

        # A provider start that never settles must not trap logout forever.
        # Teardown cancels the local wait, finalizes the backend token, and
        # only then clears the authenticated session.
        mic.click()
        page.wait_for_function("window.__providerSessionCount === 3")
        assert mic.is_disabled()
        with page.expect_response(lambda response: response.url.endswith("/voice/session/end")):
            page.locator("#logout").click()
        page.wait_for_url("**/product/signup.html**")
        assert request_order[-2:] == ["end:voice-token-3", "logout"]
        assert len(finalization_bodies) == 3
        # The third provider never produced a conversation to end; its backend
        # token was still finalized directly.
        assert page.evaluate("localStorage.getItem('__testProviderEndCount')") == "2"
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
