from __future__ import annotations

import http.server
import os
import socketserver
import threading
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path

import pytest

from brain_api.entitlements.limits import PLAN_LIMITS

ROOT = Path(__file__).resolve().parents[1]
PRICING_PAGES = (
    "ui/pricing.html",
    "ui/product/pricing.html",
    "ui/landing/pricing.html",
)


class _TableRows(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.text: list[str] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell = []

    def handle_data(self, data: str) -> None:
        value = " ".join(data.split())
        if value:
            self.text.append(value)
            if self._cell is not None:
                self._cell.append(value)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"td", "th"} and self._row is not None and self._cell is not None:
            self._row.append(" ".join(self._cell))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None


def _parsed_page(relative_path: str) -> _TableRows:
    parser = _TableRows()
    parser.feed((ROOT / relative_path).read_text(encoding="utf-8"))
    return parser


@pytest.mark.parametrize("page", PRICING_PAGES)
def test_pricing_pages_advertise_the_enforced_roadmap_totals(page: str) -> None:
    parsed = _parsed_page(page)
    roadmap_limits = [
        PLAN_LIMITS[plan]["roadmaps_total"]
        for plan in ("free", "starter", "premium", "pro")
    ]

    assert roadmap_limits == [1, 1, None, None]
    assert parsed.text.count("1 roadmap with dated steps") == 2
    roadmap_rows = [row for row in parsed.rows if row[:1] == ["Roadmap & timeline"]]
    assert roadmap_rows == [
        [
            "Roadmap & timeline",
            *("Unlimited" if limit is None else str(limit) for limit in roadmap_limits),
        ]
    ]
    assert "1 active" not in parsed.text
    assert "1 active roadmap with dated steps" not in parsed.text


def test_legacy_roadmap_source_keeps_a_full_surface_scoped_retry_context() -> None:
    source = (ROOT / "ui/roadmap.html").read_text(encoding="utf-8")

    assert "let planGenerationInFlight = false;" in source
    assert "if (planGenerationInFlight) return;" in source
    assert "planGenerationInFlight = true;" in source
    assert "planGenerationInFlight = false;" in source
    assert "finally" in source
    assert "starity_plan_context:legacy-roadmap:${ownerId}" in source
    assert (
        "sessionStorage.setItem(planContextKey(context.user_id), "
        "JSON.stringify(context))"
    ) in source
    assert "could not save the roadmap retry details" in source
    assert "could not read your saved roadmap retry details" in source
    assert "const ownerId = uid();" in source
    assert "const stored = readStoredPlanContext(ownerId);" in source
    assert "if (uid() !== ownerId)" in source
    assert "request_id: crypto.randomUUID()" in source
    assert "await loadPlans({ throwOnError: true });" in source
    assert "let roadmapSaved = false;" in source
    assert 'roadmapSaved\n        ? "Roadmap saved. Refresh to see it."' in source
    assert 'throw new Error("Roadmap response was incomplete")' in source
    assert "structured.message" in source
    assert "error.upgrade" in source
    assert "actions.length < 1" in source
    assert "starity_plan_request:${uid()}" not in source


def _browser_api():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run Starity browser tests")
    return pytest.importorskip("playwright.sync_api")


@contextmanager
def _serve_ui():
    ui_dir = ROOT / "ui"

    class ReusableTCPServer(socketserver.TCPServer):
        allow_reuse_address = True

    handler = lambda *args, **kwargs: http.server.SimpleHTTPRequestHandler(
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


def test_legacy_roadmap_generation_is_single_flight_and_retry_stable() -> None:
    sync_api = _browser_api()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script(
            """
            localStorage.setItem('starity_person_id', 'legacy-roadmap-person');
            localStorage.setItem('gc_api', 'http://localhost:8000');
            window.fetch = async () => ({
              ok: true,
              status: 200,
              json: async () => ({plans: []})
            });
            """
        )
        page.goto(f"{base_url}/roadmap.html", wait_until="domcontentloaded")
        page.wait_for_selector("#plans .empty-state")

        result = page.evaluate(
            """
            async () => {
              const bodies = [];
              let sessionCalls = 0;
              let historyCalls = 0;
              let generationCalls = 0;
              let refreshCalls = 0;
              let releaseFirst;
              const firstResponse = new Promise(resolve => { releaseFirst = resolve; });
              const reply = (body, status = 200) => ({
                ok: status >= 200 && status < 300,
                status,
                json: async () => body
              });
              const quota = responseError({
                error: 'quota_exceeded',
                metric: 'roadmaps_total',
                plan: 'free',
                upgrade: true
              }, 'Roadmap generation', 402);

              window.fetch = async (url, options = {}) => {
                const path = new URL(String(url)).pathname;
                if (path === '/brain/sessions/legacy-roadmap-person') {
                  sessionCalls += 1;
                  return reply({sessions: [{session_id: `session-${sessionCalls}`}]});
                }
                if (path === '/brain/history/legacy-roadmap-person') {
                  historyCalls += 1;
                  return reply({
                    turns: [
                      {role: 'user', text: `goal-${historyCalls}`},
                      {role: 'assistant', text: `answer-${historyCalls}`}
                    ]
                  });
                }
                if (path === '/brain/plan/generate') {
                  generationCalls += 1;
                  bodies.push(JSON.parse(options.body));
                  if (generationCalls === 1) {
                    await firstResponse;
                    return reply({
                      detail: {
                        error: 'plan_generation_unavailable',
                        message: 'Your roadmap could not be generated. Please retry.',
                        retryable: true
                      }
                    }, 402);
                  }
                  return reply({
                    plan: {
                      title: 'Persisted roadmap',
                      horizon: '30 days',
                      summary: 'A focused first month.',
                      action_points: [{
                        title: 'Document the target role',
                        why: 'The coaching goal needs a clear target.',
                        how: 'Write a one-page target-role brief in one hour.',
                        done_when: 'The brief names responsibilities and evidence.',
                        due_date: '2026-10-01',
                        status: 'pending'
                      }]
                    }
                  });
                }
                if (path === '/brain/plans/legacy-roadmap-person') {
                  refreshCalls += 1;
                  return reply({
                    plans: [{
                      id: 'plan-1',
                      title: 'Persisted roadmap',
                      horizon: '30 days',
                      status: 'active',
                      action_points: []
                    }]
                  });
                }
                throw new Error(`Unexpected request: ${path}`);
              };

              const button = document.getElementById('newPlan');
              const first = button.onclick();
              const duplicate = button.onclick();
              while (generationCalls === 0) {
                await new Promise(resolve => setTimeout(resolve, 0));
              }
              const pending = {
                generationCalls,
                disabled: button.disabled,
                label: button.textContent
              };
              releaseFirst();
              await Promise.all([first, duplicate]);

              const contextKey = 'starity_plan_context:legacy-roadmap:legacy-roadmap-person';
              const failed = {
                disabled: button.disabled,
                label: button.textContent,
                toast: document.getElementById('toast').textContent,
                stored: JSON.parse(sessionStorage.getItem(contextKey))
              };

              planGenerationContext = null;
              await button.onclick();
              return {
                pending,
                failed,
                bodies,
                sessionCalls,
                historyCalls,
                generationCalls,
                refreshCalls,
                quotaError: {
                  message: quota.message,
                  code: quota.code,
                  plan: quota.plan,
                  metric: quota.metric,
                  upgrade: quota.upgrade
                },
                storedAfterSuccess: sessionStorage.getItem(contextKey),
                success: {
                  disabled: button.disabled,
                  label: button.textContent,
                  toast: document.getElementById('toast').textContent,
                  plans: document.getElementById('plans').innerText
                }
              };
            }
            """
        )
        browser.close()

    assert result["pending"] == {
        "generationCalls": 1,
        "disabled": True,
        "label": "Building…",
    }
    assert result["failed"]["disabled"] is False
    assert result["failed"]["label"] == "✦ Build from conversation"
    assert result["failed"]["toast"] == (
        "Your roadmap could not be generated. Please retry."
    )
    assert result["failed"]["stored"] == result["bodies"][0]
    assert len(result["bodies"]) == 2
    assert result["bodies"][0] == result["bodies"][1]
    assert len(result["bodies"][0]["request_id"]) >= 8
    assert result["bodies"][0]["session_id"] == "session-1"
    assert result["bodies"][0]["conversation_history"] == [
        {"role": "user", "content": "goal-1"},
        {"role": "assistant", "content": "answer-1"},
    ]
    assert result["sessionCalls"] == 1
    assert result["historyCalls"] == 1
    assert result["generationCalls"] == 2
    assert result["refreshCalls"] == 1
    assert result["quotaError"] == {
        "message": "The roadmaps_total limit has been reached for your free plan.",
        "code": "quota_exceeded",
        "plan": "free",
        "metric": "roadmaps_total",
        "upgrade": True,
    }
    assert result["storedAfterSuccess"] is None
    assert result["success"]["disabled"] is False
    assert result["success"]["label"] == "✦ Build from conversation"
    assert result["success"]["toast"] == "Roadmap created!"
    assert "Persisted roadmap" in result["success"]["plans"]
    assert "ACTIVE" in result["success"]["plans"]


def test_legacy_roadmap_fails_before_post_when_retry_context_cannot_be_saved() -> None:
    sync_api = _browser_api()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script(
            """
            localStorage.setItem('starity_person_id', 'storage-person');
            localStorage.setItem('gc_api', 'http://localhost:8000');
            window.fetch = async () => ({
              ok: true,
              status: 200,
              json: async () => ({plans: []})
            });
            """
        )
        page.goto(f"{base_url}/roadmap.html", wait_until="domcontentloaded")
        page.wait_for_selector("#plans .empty-state")

        result = page.evaluate(
            """
            async () => {
              let generationCalls = 0;
              const reply = body => ({ok: true, status: 200, json: async () => body});
              window.fetch = async (url) => {
                const path = new URL(String(url)).pathname;
                if (path === '/brain/sessions/storage-person') {
                  return reply({sessions: [{session_id: 'session-1'}]});
                }
                if (path === '/brain/history/storage-person') {
                  return reply({turns: [{role: 'user', text: 'My goal'}]});
                }
                if (path === '/brain/plan/generate') {
                  generationCalls += 1;
                  return reply({});
                }
                throw new Error(`Unexpected request: ${path}`);
              };
              const originalSetItem = sessionStorage.setItem.bind(sessionStorage);
              Object.defineProperty(sessionStorage, 'setItem', {
                configurable: true,
                value: function (key, value) {
                  if (key === 'starity_plan_context:legacy-roadmap:storage-person') {
                    throw new DOMException('storage unavailable', 'SecurityError');
                  }
                  return originalSetItem(key, value);
                }
              });
              const button = document.getElementById('newPlan');
              await button.onclick();
              return {
                generationCalls,
                context: planGenerationContext,
                toast: document.getElementById('toast').textContent,
                disabled: button.disabled,
                label: button.textContent
              };
            }
            """
        )
        browser.close()

    assert result == {
        "generationCalls": 0,
        "context": None,
        "toast": (
            "This browser could not save the roadmap retry details. "
            "Enable session storage and try again."
        ),
        "disabled": False,
        "label": "✦ Build from conversation",
    }


def test_legacy_roadmap_reports_saved_when_list_refresh_fails() -> None:
    sync_api = _browser_api()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script(
            """
            localStorage.setItem('starity_person_id', 'refresh-person');
            localStorage.setItem('gc_api', 'http://localhost:8000');
            window.fetch = async () => ({
              ok: true,
              status: 200,
              json: async () => ({plans: []})
            });
            """
        )
        page.goto(f"{base_url}/roadmap.html", wait_until="domcontentloaded")
        page.wait_for_selector("#plans .empty-state")

        result = page.evaluate(
            """
            async () => {
              let generationCalls = 0;
              let listCalls = 0;
              const reply = body => ({ok: true, status: 200, json: async () => body});
              window.fetch = async (url) => {
                const path = new URL(String(url)).pathname;
                if (path === '/brain/sessions/refresh-person') return reply({sessions: []});
                if (path === '/brain/plan/generate') {
                  generationCalls += 1;
                  return reply({plan: {
                    title: 'Saved roadmap',
                    horizon: '30 days',
                    summary: 'Saved before the list refresh failed.',
                    action_points: [{
                      title: 'Document the target role',
                      why: 'The coaching goal needs a target.',
                      how: 'Write a one-page brief in one hour.',
                      done_when: 'The brief is reviewed.',
                      due_date: '2026-10-01',
                      status: 'pending'
                    }]
                  }});
                }
                if (path === '/brain/plans/refresh-person') {
                  listCalls += 1;
                  return reply({});
                }
                throw new Error(`Unexpected request: ${path}`);
              };
              const button = document.getElementById('newPlan');
              await button.onclick();
              return {
                generationCalls,
                listCalls,
                toast: document.getElementById('toast').textContent,
                stored: sessionStorage.getItem(
                  'starity_plan_context:legacy-roadmap:refresh-person'
                ) !== null,
                disabled: button.disabled,
                label: button.textContent
              };
            }
            """
        )
        browser.close()

    assert result == {
        "generationCalls": 1,
        "listCalls": 1,
        "toast": "Roadmap saved. Refresh to see it.",
        "stored": True,
        "disabled": False,
        "label": "✦ Build from conversation",
    }


def test_legacy_roadmap_aborts_if_identity_changes_while_loading_history() -> None:
    sync_api = _browser_api()

    with _serve_ui() as base_url, sync_api.sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        page = browser.new_page()
        page.add_init_script(
            """
            localStorage.setItem('starity_person_id', 'owner-a');
            localStorage.setItem('gc_api', 'http://localhost:8000');
            window.fetch = async () => ({
              ok: true,
              status: 200,
              json: async () => ({plans: []})
            });
            """
        )
        page.goto(f"{base_url}/roadmap.html", wait_until="domcontentloaded")
        page.wait_for_selector("#plans .empty-state")

        result = page.evaluate(
            """
            async () => {
              let generationCalls = 0;
              const reply = body => ({ok: true, status: 200, json: async () => body});
              window.fetch = async (url) => {
                const path = new URL(String(url)).pathname;
                if (path === '/brain/sessions/owner-a') {
                  return reply({sessions: [{session_id: 'session-a'}]});
                }
                if (path === '/brain/history/owner-a') {
                  localStorage.setItem('starity_person_id', 'owner-b');
                  return reply({turns: [{role: 'user', text: 'Owner A goal'}]});
                }
                if (path === '/brain/plan/generate') {
                  generationCalls += 1;
                  return reply({});
                }
                throw new Error(`Unexpected request: ${path}`);
              };
              const button = document.getElementById('newPlan');
              await button.onclick();
              return {
                generationCalls,
                toast: document.getElementById('toast').textContent,
                disabled: button.disabled,
                label: button.textContent
              };
            }
            """
        )
        browser.close()

    assert result == {
        "generationCalls": 0,
        "toast": (
            "Your account changed while the roadmap was being prepared. "
            "Reload and try again."
        ),
        "disabled": False,
        "label": "✦ Build from conversation",
    }
