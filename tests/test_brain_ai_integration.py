from __future__ import annotations

import os
import sys
import threading
from contextlib import contextmanager

import pytest


if sys.version_info < (3, 10):
    pytest.skip("Brain integration imports require Python 3.10+", allow_module_level=True)

from ai_gateway import AIGateway
from settings import Settings
from test_support.fake_ai_server import create_server

import brain_api.agents.base as base_module
import brain_api.agents.job_match_11d as match_module
import brain_api.agents.research as research_module
import brain_api.auditor.auditor as auditor_module
import brain_api.orchestrator.decision_engine as decision_module
import brain_api.synthesis.engine as synthesis_module
from brain_api.agents.job_match_11d import JobMatch11DAgent
from brain_api.agents.interview_prep import InterviewPrepAgent
from brain_api.agents.mentor import MentorAgent
from brain_api.agents.research import ResearchAgent
from brain_api.auditor.auditor import Auditor
from brain_api.models.agent import AgentBudget, AgentInput, MemoryHandle
from brain_api.orchestrator.decision_engine import DecisionEngine
from brain_api.synthesis.engine import SynthesisEngine


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_AI_SERVICE_INTEGRATION") != "1",
    reason="Set RUN_AI_SERVICE_INTEGRATION=1 for local fake-provider service tests",
)


@contextmanager
def _fake_gateway():
    server = create_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        config = Settings.from_env({
            "AI_PROVIDER": "openai_compatible",
            "AI_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
            "AI_MODEL_DEFAULT": "fake-default-model",
            "AI_MODEL_TRIAGE": "fake-triage-model",
            "AI_MODEL_REASONING": "fake-reasoning-model",
            "AI_MODEL_FRONTIER": "fake-frontier-model",
            "AI_MODEL_MATCHING": "fake-matching-model",
            "AI_MODEL_AUDIT": "fake-audit-model",
            "AI_MODEL_SYNTHESIS": "fake-synthesis-model",
            "AI_INPUT_COST_PER_MILLION": "1",
            "AI_OUTPUT_COST_PER_MILLION": "2",
        })
        yield config, AIGateway(config), server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _agent_input(parameters: dict) -> AgentInput:
    return AgentInput(
        goal="Evaluate the career opportunity",
        parameters=parameters,
        memory_handle=MemoryHandle(person_id="brain-integration-person"),
        tools=[],
        budget=AgentBudget(max_cost_usd=1.0, max_latency_ms=5000, model_tier="reasoning"),
    )


@pytest.mark.asyncio
async def test_match_research_audit_and_synthesis_share_provider_contract(monkeypatch):
    with _fake_gateway() as (config, generation_gateway, provider_server):
        monkeypatch.setattr(base_module, "gateway", generation_gateway)
        monkeypatch.setattr(base_module, "app_settings", config)
        monkeypatch.setattr(match_module, "app_settings", config)
        monkeypatch.setattr(research_module, "gateway", generation_gateway)
        monkeypatch.setattr(auditor_module, "gateway", generation_gateway)
        monkeypatch.setattr(decision_module, "gateway", generation_gateway)
        monkeypatch.setattr(synthesis_module, "gateway", generation_gateway)

        classification = await DecisionEngine().classify(
            request_type="custom-match-request",
            payload={"job_title": "Senior Backend Platform Engineer"},
            brain="candidate",
        )

        match = await JobMatch11DAgent().execute(
            _agent_input({
                "job_title": "Senior Backend Platform Engineer",
                "company": "Acme Cloud",
                "job_description": (
                    "Build Python and FastAPI platform services in a collaborative "
                    "company culture. Salary range is published."
                ),
                "career_dna_summary": "Six years of Python backend engineering.",
                "goals": [{"target_role": "Staff Engineer"}],
                "motivators": [{"primary_drivers": ["impact", "technical depth"]}],
                "work_style": [{"collaboration_preference": "cross-functional"}],
                "constraints": [{"location_constraints": ["remote"]}],
                "salary_floor": 150000,
                    "hidden_strengths": ["developer enablement"],
                    "career_dna_provenance": {
                        "source": "career_dna_graph",
                        "trust": "authoritative",
                        "profile_found": True,
                        "field_sources": {
                            "career_dna_summary": {
                                "source": "career_dna_graph",
                                "trust": "authoritative",
                                "reference": (
                                    "career_dna.profile:brain-integration-person."
                                    "career_dna_summary"
                                ),
                            }
                        },
                    },
                }),
            {},
        )

        called_tools: list[str] = []

        async def fake_tool(self, name, tool_input, person_id):
            called_tools.append(name)
            if name == "get_career_dna":
                return {"roles": [{"title": "Senior Backend Engineer", "is_current": True}]}
            return {"matches": 3, "status": "ok"}

        monkeypatch.setattr(ResearchAgent, "_call_tool", fake_tool)
        research = await ResearchAgent().execute(
            _agent_input({"target_role": "Staff Engineer"}),
            {},
        )

        audit = await Auditor().check(
            agent_output={
                "confidence": match.confidence,
                "citations": match.citations,
                "reasoning_trace": match.reasoning_trace,
                "result": match.result,
                "warnings": [],
            },
            request_type="job_match",
            person_id="brain-integration-person",
        )
        final, explanation, synthesis_tokens, synthesis_cost = await SynthesisEngine().synthesize(
            result=match.result,
            reasoning_trace=match.reasoning_trace,
            citations=match.citations,
            audit=audit,
            request_type="job_match",
            surface="web_app",
            confidence=match.confidence,
        )

    assert match.result["overall_score"] == 84, match.result
    assert match.result["evidence_coverage"]["percentage"] == 100
    assert classification["agents"] == ["job_match_11d"]
    assert classification["tokens_used"] == {"input": 120, "output": 80}
    assert classification["cost_usd"] == pytest.approx(0.00028)
    assert len(match.result["dimensions"]) == 11
    assert match.cost_usd == pytest.approx(0.00028)
    assert called_tools == ["get_career_dna", "query_trajectory", "query_skill_gap"]
    assert research.result["data_quality"] == "high"
    assert len(research.citations) == 3
    assert audit.verdict == "pass", audit.model_dump()
    assert audit.tokens_used.input == 360
    assert audit.tokens_used.output == 240
    assert audit.cost_usd == pytest.approx(0.00084)
    assert final["tier"] == "Strong"
    assert "strong match" in explanation.summary.lower()
    assert synthesis_tokens.input == 120
    assert synthesis_tokens.output == 80
    assert synthesis_cost == pytest.approx(0.00028)
    assert match.cost_usd + audit.cost_usd + synthesis_cost == pytest.approx(0.0014)
    requested_models = [request["model"] for request in provider_server.requests]
    assert requested_models.count("fake-triage-model") == 1
    assert requested_models.count("fake-matching-model") == 1
    assert requested_models.count("fake-reasoning-model") == 1
    assert requested_models.count("fake-audit-model") == 3
    assert requested_models.count("fake-synthesis-model") == 1


@pytest.mark.asyncio
async def test_mentor_interview_questions_and_answer_feedback_share_provider_contract(
    monkeypatch,
):
    with _fake_gateway() as (config, generation_gateway, provider_server):
        monkeypatch.setattr(base_module, "gateway", generation_gateway)
        monkeypatch.setattr(base_module, "app_settings", config)

        mentor = await MentorAgent().execute(
            _agent_input({
                "message": "How should I prepare for Staff Engineer?",
                "current_role": "Senior Backend Engineer",
                "target_role": "Staff Platform Engineer",
                "skills": ["Python", "FastAPI"],
                "career_dna_summary": "Reduced API latency by 38% at FinGrid.",
            }),
            {},
        )
        prep = await InterviewPrepAgent().execute(
            _agent_input({
                "job_title": "Staff Platform Engineer",
                "company": "Acme Cloud",
                "career_dna_summary": "Python platform role; reduced latency by 38%.",
                "job_description": "Lead platform reliability across teams.",
            }),
            {},
        )
        feedback = await InterviewPrepAgent().execute(
            _agent_input({
                "mode": "mock_feedback",
                "job_title": "Staff Platform Engineer",
                "company": "Acme Cloud",
                "question": "How did you reduce API latency?",
                "answer": "I profiled the hot path and reduced p95 latency by 38%.",
                "career_dna_summary": "FinGrid Python platform evidence.",
            }),
            {},
        )

    assert "Senior Backend Engineer" in mentor.result["response"]
    assert "Staff Platform Engineer" in mentor.result["response"]
    assert prep.result["role"] == "Staff Platform Engineer"
    assert prep.result["predicted_questions"]["technical"][0]["question"]
    assert "measurable outcome" in feedback.result["feedback"]
    assert feedback.result["score"] == 84
    requested_models = [request["model"] for request in provider_server.requests]
    assert requested_models.count("fake-frontier-model") == 1
    assert requested_models.count("fake-reasoning-model") == 2
