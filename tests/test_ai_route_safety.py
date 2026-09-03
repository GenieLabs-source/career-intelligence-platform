from __future__ import annotations

import ast
import asyncio
from contextlib import contextmanager
import http.server
import os
from pathlib import Path
import socketserver
import sys
import threading
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


if sys.version_info < (3, 10):
    pytest.skip("Brain runtime imports require Python 3.10+", allow_module_level=True)

from ai_gateway import AIResponse
import brain_api.main as main
from brain_api.job_matching import REQUIRED_JOB_MATCH_DIMENSIONS
from brain_api.models import AuditReport, Explanation, OrchestratorRequest
from brain_api.models.agent import TokenUsage


ROOT = Path(__file__).resolve().parents[1]
MAIN_PATH = ROOT / "brain_api" / "main.py"
UI_PATH = ROOT / "ui" / "index.html"


def _dotted_name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""


def _is_public_route(node: ast.AsyncFunctionDef) -> bool:
    return any(
        isinstance(decorator, ast.Call)
        and _dotted_name(decorator.func).startswith("app.")
        for decorator in node.decorator_list
    )


def test_public_routes_do_not_bypass_bounded_audited_helpers():
    tree = ast.parse(MAIN_PATH.read_text())
    forbidden = {
        "gateway.generate",
        "gateway.generate_json",
        "decision_engine.classify",
        "agent_coordinator.run",
    }
    violations = []
    for node in tree.body:
        if not isinstance(node, ast.AsyncFunctionDef) or not _is_public_route(node):
            continue
        if node.name == "invoke":
            continue
        for child in ast.walk(node):
            if isinstance(child, ast.Call) and _dotted_name(child.func) in forbidden:
                violations.append((node.name, _dotted_name(child.func), child.lineno))

    assert violations == []

    functions = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    expected_paths = {
        "_run_recruiter_brain": "_audited_gateway_generate",
        "discovery_message": "_audited_gateway_generate",
        "ai_rewrite_jd": "_audited_gateway_generate",
        "match_jobs_batch": "invoke",
        "get_archetype": "invoke",
        "peer_benchmark": "invoke",
        "find_similar_roles": "invoke",
    }
    for function_name, required_call in expected_paths.items():
        calls = {
            _dotted_name(child.func)
            for child in ast.walk(functions[function_name])
            if isinstance(child, ast.Call)
        }
        assert required_call in calls, f"{function_name} must call {required_call}"


def _match_result() -> dict:
    dimensions = {
        name: {
            "score": 82,
            "rationale": f"Evidence-backed {name}",
            "signal": "strong",
        }
        for name in REQUIRED_JOB_MATCH_DIMENSIONS
    }
    return {
        "overall_score": 82,
        "tier": "Strong",
        "dimensions": dimensions,
        "top_3_reasons_to_apply": ["Strong evidence"],
        "top_3_risks": ["Validate scope"],
        "evidence_coverage": {"ratio": 0.8},
    }


@pytest.mark.asyncio
async def test_candidate_ai_routes_use_invoke_with_request_type_slas(monkeypatch):
    observed: list[OrchestratorRequest] = []

    async def fake_invoke(request: OrchestratorRequest):
        observed.append(request)
        results = {
            "job_match": _match_result(),
            "behavioral_profile": {
                "archetype": "Systems Pathfinder",
                "archetype_description": "Builds reliable paths through ambiguity.",
                "dominant_traits": ["systems thinking"],
            },
            "salary_intelligence": {
                "market_data": {"median": "45 LPA"},
                "peer_comparison": {"position": "upper quartile"},
                "market_position": "upper quartile",
            },
            "alternate_path": {
                "alternate_paths": [{"title": "Platform Architect"}],
                "target_companies": ["Acme Cloud"],
            },
        }
        return SimpleNamespace(
            result=results[request.request_type],
            warnings=[],
            trace_id=request.trace_id or "audited-trace",
        )

    monkeypatch.setattr(main, "invoke", fake_invoke)

    archetype = await main.get_archetype("route-person")
    benchmark = await main.peer_benchmark(main.PeerBenchmarkRequest(
        person_id="route-person",
        job_title="Staff Engineer",
    ))
    similar = await main.find_similar_roles(main.SimilarRolesRequest(
        person_id="route-person",
        current_role="Senior Engineer",
    ))
    matches = await main.match_jobs_batch(main.JobMatchBatchRequest(
        person_id="route-person",
        career_dna_summary="Python platform leader",
        jobs=[{
            "job_title": "Staff Engineer",
            "company": "Acme Cloud",
            "job_description": "Own platform reliability",
            "url": "https://example.test/jobs/staff",
        }],
    ))

    assert archetype["archetype"] == "Systems Pathfinder"
    assert benchmark["market_position"] == "upper quartile"
    assert similar["similar_roles"] == ["Platform Architect"]
    assert matches["errors"] == 0
    assert {request.request_type for request in observed} == {
        "job_match",
        "behavioral_profile",
        "salary_intelligence",
        "alternate_path",
    }
    assert next(r for r in observed if r.request_type == "job_match").max_latency_ms == 20_000
    assert next(r for r in observed if r.request_type == "behavioral_profile").max_latency_ms == 30_000
    assert next(r for r in observed if r.request_type == "salary_intelligence").max_latency_ms == 30_000
    assert next(r for r in observed if r.request_type == "alternate_path").max_latency_ms == 45_000


@pytest.mark.asyncio
async def test_archetype_route_never_fabricates_builder(monkeypatch):
    async def empty_invoke(request):
        return SimpleNamespace(result={}, warnings=[], trace_id="empty-archetype")

    monkeypatch.setattr(main, "invoke", empty_invoke)

    with pytest.raises(HTTPException) as error:
        await main.get_archetype("missing-archetype")

    assert error.value.status_code == 502
    assert "Builder" not in str(error.value.detail)


def _ai_response(text: str = '{"answer":"grounded"}') -> AIResponse:
    return AIResponse(
        text=text,
        provider="route-test",
        model="portable-test-model",
        input_tokens=30,
        output_tokens=20,
        metadata={"estimated_cost_usd": 0.0001},
    )


@pytest.mark.asyncio
async def test_strict_route_helper_is_cost_bounded_and_audited(monkeypatch):
    captured: dict = {}

    async def generate_json(**kwargs):
        captured["generation"] = kwargs
        return {"answer": "grounded"}, _ai_response()

    async def check(**kwargs):
        captured["audit"] = kwargs
        return AuditReport(
            verdict="pass",
            audit_trace_id="strict-route-audit",
            tokens_used=TokenUsage(input=5, output=2),
            cost_usd=0.0002,
        )

    monkeypatch.setattr(main.gateway, "generate_json", generate_json)
    monkeypatch.setattr(main.auditor, "check", check)

    result = await main._audited_gateway_generate(
        task="recruiter",
        request_type="recruiter_jd_analysis",
        person_id="route-person",
        system="Policy boundary",
        user="Untrusted JD evidence",
        max_tokens=256,
        expect_json=True,
        validator=lambda value: value,
    )

    assert result["result"] == {"answer": "grounded"}
    assert result["audit"].audit_trace_id == "strict-route-audit"
    assert result["total_cost_usd"] == pytest.approx(0.0003)
    assert result["total_cost_usd"] <= min(
        0.05,
        main.app_settings.ai_max_invocation_cost_usd,
    )
    assert captured["generation"]["task"] == "recruiter"
    assert captured["audit"]["request_type"] == "recruiter_jd_analysis"
    assert captured["audit"]["max_cost_usd"] <= min(
        0.05,
        main.app_settings.ai_max_invocation_cost_usd,
    )


@pytest.mark.asyncio
async def test_strict_route_helper_blocks_auditor_rejection(monkeypatch):
    async def generate_json(**kwargs):
        return {"answer": "unsafe"}, _ai_response('{"answer":"unsafe"}')

    async def check(**kwargs):
        return AuditReport(
            verdict="block",
            blocked_reason="unsafe output",
            audit_trace_id="blocked-route-audit",
        )

    monkeypatch.setattr(main.gateway, "generate_json", generate_json)
    monkeypatch.setattr(main.auditor, "check", check)

    with pytest.raises(HTTPException) as error:
        await main._audited_gateway_generate(
            task="recruiter",
            request_type="recruiter_candidate_eval",
            person_id="route-person",
            user="Candidate evidence",
            max_tokens=128,
            expect_json=True,
        )

    assert error.value.status_code == 422
    assert error.value.detail["audit_trace_id"] == "blocked-route-audit"


@pytest.mark.asyncio
async def test_strict_route_helper_enforces_one_generation_and_audit_deadline(monkeypatch):
    async def slow_generate(**kwargs):
        await asyncio.sleep(0.05)
        return _ai_response("late")

    monkeypatch.setattr(main.gateway, "generate", slow_generate)

    with pytest.raises(HTTPException) as error:
        await main._audited_gateway_generate(
            task="recruiter",
            request_type="recruiter_jd_discovery",
            person_id="latency-person",
            user="Delayed request",
            max_tokens=64,
            max_latency_ms=5,
        )

    assert error.value.status_code == 504
    assert error.value.detail["stage"] == "generation"


@pytest.mark.asyncio
async def test_mentor_default_allows_latency_beyond_the_legacy_two_seconds(monkeypatch):
    async def classify(**kwargs):
        await asyncio.sleep(2.05)
        return {
            "agents": ["mentor"],
            "strategy": "shallow",
            "cost_usd": 0.0,
            "tokens_used": {},
        }

    async def coordinate(**kwargs):
        return {
            "result": {"response": "Use the strongest Career DNA evidence."},
            "confidence": 0.9,
            "reasoning_trace": [{"description": "Reviewed Career DNA"}],
            "citations": [],
            "agents_invoked": ["mentor"],
            "cost_usd": 0.0,
            "tokens": TokenUsage(),
            "warnings": [],
        }

    async def check(**kwargs):
        return AuditReport(verdict="pass", audit_trace_id="mentor-latency-audit")

    async def synthesize(**kwargs):
        return (
            kwargs["result"],
            Explanation(
                summary="Use the strongest Career DNA evidence.",
                reasoning="Reviewed Career DNA",
            ),
            TokenUsage(),
            0.0,
        )

    monkeypatch.setattr(main.decision_engine, "classify", classify)
    monkeypatch.setattr(main.agent_coordinator, "run", coordinate)
    monkeypatch.setattr(main.auditor, "check", check)
    monkeypatch.setattr(main.synthesis_engine, "synthesize", synthesize)
    monkeypatch.setattr(main, "_write_episodic_turn_bg", lambda **kwargs: None)

    request = OrchestratorRequest(
        user_id="mentor-latency-person",
        surface="web_app",
        brain="candidate",
        request_type="mentor_session",
        payload={"message": "How should I prepare?"},
    )
    response = await main.invoke(request)

    assert request.max_latency_ms == 60_000
    assert response.result["response"] == "Use the strongest Career DNA evidence."
    assert response.latency_ms >= 2_000


def test_ui_ai_requests_declare_route_appropriate_latency_budgets():
    html = UI_PATH.read_text()

    assert html.count("request_type: 'mentor_session',\n        max_latency_ms: 60000") == 2
    assert html.count("request_type: 'job_match',\n        max_latency_ms: 20000") == 2
    assert "request_type: 'interview_prep',\n        max_latency_ms: 45000" in html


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
    with ReusableTCPServer(("127.0.0.1", 0), handler) as httpd:
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{httpd.server_address[1]}"
        finally:
            httpd.shutdown()
            thread.join(timeout=5)


def test_browser_coaching_requests_send_explicit_latency_contracts():
    if os.environ.get("RUN_BROWSER_TESTS") != "1":
        pytest.skip("Set RUN_BROWSER_TESTS=1 to run browser AI route tests")
    sync_api = pytest.importorskip("playwright.sync_api")

    with _serve_ui() as base_url:
        with sync_api.sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except sync_api.Error as exc:
                if "Executable doesn't exist" not in str(exc):
                    raise
                cached_binaries = sorted(
                    (Path.home() / "Library" / "Caches" / "ms-playwright").glob(
                        "chromium_headless_shell-*/chrome-headless-shell-mac-arm64/"
                        "chrome-headless-shell"
                    )
                )
                if not cached_binaries:
                    pytest.skip("No local Playwright Chromium binary is installed")
                browser = playwright.chromium.launch(
                    executable_path=str(cached_binaries[-1]),
                )
            page = browser.new_page(viewport={"width": 390, "height": 844})
            page.goto(f"{base_url}/index.html", wait_until="domcontentloaded")
            calls = page.evaluate(
                """
                async () => {
                  const calls = [];
                  window.fetch = async (url, options = {}) => {
                    const body = options.body ? JSON.parse(options.body) : null;
                    calls.push({url: String(url), body});
                    if (body?.request_type === 'mentor_session') {
                      await new Promise(resolve => setTimeout(resolve, 2100));
                      return {ok: true, json: async () => ({result: {response: 'Mentor response'}})};
                    }
                    if (body?.request_type === 'interview_prep') {
                      return {ok: true, json: async () => ({result: {feedback: 'Interview feedback'}})};
                    }
                    throw new Error(`Unexpected fetch ${url}`);
                  };

                  _user = {name: 'Latency User', email: 'latency@example.test', role: 'seeker'};
                  _prefs = {currentTitle: 'Senior Engineer', targetRole: 'Staff Engineer'};
                  showPage('page-app');
                  navTo('coach');
                  subNavTo('coach', 'brain');
                  document.getElementById('brain-input').value = 'Help me prepare.';
                  await sendBrain();

                  subNavTo('coach', 'interview');
                  _ipRole = 'Software Engineer';
                  _ipQuestions = ['How did you improve reliability?'];
                  _ipQIdx = 0;
                  document.getElementById('ip-input').value = 'I reduced incident volume by 30%.';
                  await sendIPAnswer();
                  return {
                    calls,
                    brainText: document.getElementById('brain-chat').innerText
                  };
                }
                """
            )
            browser.close()

    mentor = next(
        call["body"]
        for call in calls["calls"]
        if call["body"]["request_type"] == "mentor_session"
    )
    interview = next(
        call["body"]
        for call in calls["calls"]
        if call["body"]["request_type"] == "interview_prep"
    )
    assert mentor["max_latency_ms"] == 60_000
    assert interview["max_latency_ms"] == 45_000
    assert "Mentor response" in calls["brainText"]
