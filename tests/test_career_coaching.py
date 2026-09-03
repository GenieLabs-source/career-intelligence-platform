from __future__ import annotations

import importlib
import json
import sys
from types import SimpleNamespace

import pytest


if sys.version_info < (3, 10):
    pytest.skip(
        "Career coaching runtime imports require Python 3.10+",
        allow_module_level=True,
    )

from brain_api.agents.interview_prep import InterviewPrepAgent
from brain_api.agents.alternate_path import AlternatePathAgent
from brain_api.agents.career_forecasting import CareerForecastingAgent
from brain_api.agents.mentor import MentorAgent
from brain_api.agents.salary_intelligence import SalaryIntelligenceAgent
from brain_api.models.agent import (
    AgentBudget,
    AgentInput,
    MemoryHandle,
    TokenUsage,
)


def _agent_input(parameters: dict, *, goal: str = "Provide career coaching") -> AgentInput:
    return AgentInput(
        goal=goal,
        parameters=parameters,
        memory_handle=MemoryHandle(person_id="coaching-person"),
        tools=[],
        budget=AgentBudget(
            max_cost_usd=0.05,
            max_latency_ms=5000,
            model_tier="reasoning",
        ),
    )


@pytest.mark.asyncio
async def test_mentor_prompt_preserves_explicit_user_context(monkeypatch):
    captured: dict[str, str] = {}

    async def fake_llm(self, system: str, user: str, max_tokens: int):
        captured.update(system=system, user=user)
        return json.dumps({
            "response": "Use the measured platform evidence, then clarify cross-team scope.",
            "follow_up_questions": ["Which teams used the platform?"],
            "insights_discovered": [],
            "confidence": 0.9,
        }), TokenUsage(input=20, output=10)

    monkeypatch.setattr(MentorAgent, "_llm", fake_llm)
    output = await MentorAgent().execute(
        _agent_input({
            "message": "How should I prepare for a Staff Engineer move?",
            "current_role": "Senior Backend Engineer",
            "target_role": "Staff Platform Engineer",
            "skills": ["Python", "FastAPI", "PostgreSQL"],
            "salary_expectation": "45 LPA",
            "career_dna_summary": "Reduced API latency by 38% at FinGrid.",
            "goals": [{"target_role": "Staff Platform Engineer"}],
            "motivators": [{"primary": ["technical depth"]}],
            "work_style": [{"collaboration": "small_team"}],
            "constraints": [{"locations": ["Pune", "Remote"]}],
            "hidden_strengths": ["Systems thinking"],
            "career_dna_profile": '{"additional_evidence":[{"text":"Maintains Latency Lab"}]}',
        }),
        {},
    )

    assert "Senior Backend Engineer" in captured["user"]
    assert "Staff Platform Engineer" in captured["user"]
    assert "Python" in captured["user"]
    assert "45 LPA" in captured["user"]
    assert "Reduced API latency by 38%" in captured["user"]
    assert "technical depth" in captured["user"]
    assert "Systems thinking" in captured["user"]
    assert "Maintains Latency Lab" in captured["user"]
    assert output.result["response"].startswith("Use the measured platform evidence")


@pytest.mark.asyncio
async def test_interview_answer_feedback_is_ai_generated_from_exact_evidence(monkeypatch):
    captured: dict[str, str | int] = {}

    async def fake_llm(self, system: str, user: str, max_tokens: int):
        captured.update(system=system, user=user, max_tokens=max_tokens)
        return json.dumps({
            "feedback": "The outcome is measurable; explain the baseline and trade-off.",
            "strengths": ["Measured result"],
            "improvements": ["State the initial latency baseline"],
            "suggested_answer_structure": "Situation, decision, trade-off, measured result.",
            "score": 84,
            "confidence": 0.91,
        }), TokenUsage(input=30, output=18)

    monkeypatch.setattr(InterviewPrepAgent, "_llm", fake_llm)
    output = await InterviewPrepAgent().execute(
        _agent_input({
            "mode": "mock_feedback",
            "job_title": "Staff Platform Engineer",
            "company": "Acme Cloud",
            "interview_type": "Technical",
            "question": "How did you improve API performance?",
            "answer": "I profiled the hot path and reduced p95 latency by 38%.",
            "career_dna_summary": "FinGrid platform role with Python and FastAPI.",
        }),
        {},
    )

    assert "interview answer evaluator" in str(captured["system"]).lower()
    assert "How did you improve API performance?" in str(captured["user"])
    assert "reduced p95 latency by 38%" in str(captured["user"])
    assert "FinGrid platform role" in str(captured["user"])
    assert "Interview type: Technical" in str(captured["user"])
    assert captured["max_tokens"] == 1200
    assert output.result["feedback"].startswith("The outcome is measurable")
    assert output.result["score"] == 84
    assert output.tokens.total == 48


@pytest.mark.asyncio
async def test_interview_answer_feedback_rejects_missing_evidence_without_ai_call(monkeypatch):
    async def unexpected_llm(*args, **kwargs):
        raise AssertionError("AI must not be called without both question and answer")

    monkeypatch.setattr(InterviewPrepAgent, "_llm", unexpected_llm)
    output = await InterviewPrepAgent().execute(
        _agent_input({"mode": "mock_feedback", "question": "", "answer": ""}),
        {},
    )

    assert output.result["error"] == "missing_interview_evidence"
    assert output.cost_usd == 0.0
    assert output.tokens.total == 0


@pytest.mark.asyncio
async def test_coaching_agents_reject_generic_json_as_non_advice(monkeypatch):
    async def generic_llm(self, system: str, user: str, max_tokens: int):
        return '{"status":"ok"}', TokenUsage(input=4, output=3)

    for agent_class in (
        MentorAgent,
        InterviewPrepAgent,
        CareerForecastingAgent,
        SalaryIntelligenceAgent,
        AlternatePathAgent,
    ):
        monkeypatch.setattr(agent_class, "_llm", generic_llm)

    cases = [
        (MentorAgent(), {"message": "Help me plan"}),
        (InterviewPrepAgent(), {"job_title": "Staff Engineer"}),
        (CareerForecastingAgent(), {"current_role": "Senior Engineer"}),
        (SalaryIntelligenceAgent(), {"target_role": "Staff Engineer"}),
        (AlternatePathAgent(), {"current_role": "Senior Engineer"}),
    ]

    for agent, parameters in cases:
        output = await agent.execute(_agent_input(parameters), {})
        assert output.result["error"] == "invalid_ai_response", agent.name
        assert output.confidence == 0.0


@pytest.mark.asyncio
async def test_interview_focus_normalizes_nested_ai_question_schema(monkeypatch):
    main = importlib.import_module("brain_api.main")
    calls: list[dict] = []

    async def fake_invoke(request):
        calls.append(request)
        return SimpleNamespace(result={
            "predicted_questions": {
                "technical": [{"question": "How did you reduce p95 latency?"}],
                "system_design": [{"question": "Design a resilient API platform."}],
                "behavioral": [{"question": "Describe a changed technical decision."}],
                "role_specific": [{"question": "How do you influence multiple teams?"}],
            },
            "candidate_hot_spots": [{"area": "Quantified platform impact"}],
            "prep_plan": {
                "day_minus_2": ["Rehearse the latency evidence"],
                "day_of": ["Review architecture trade-offs"],
            },
            "interview_style": {
                "red_flags_they_look_for": ["Unsupported impact claims"],
            },
        })

    monkeypatch.setattr(main, "invoke", fake_invoke)
    response = await main.interview_focus(main.InterviewFocusRequest(
        person_id="candidate-42",
        job_title="Staff Platform Engineer",
        company="Acme Cloud",
        job_description="Own platform reliability across teams.",
        interview_type="Technical",
    ))

    assert response["likely_questions"] == [
        "How did you reduce p95 latency?",
        "Design a resilient API platform.",
        "Describe a changed technical decision.",
        "How do you influence multiple teams?",
    ]
    assert response["predicted_focus_areas"] == ["Quantified platform impact"]
    assert response["preparation_tips"] == [
        "Rehearse the latency evidence",
        "Review architecture trade-offs",
    ]
    assert response["red_flags_to_address"] == ["Unsupported impact claims"]
    assert calls[0].user_id == "candidate-42"
    assert calls[0].payload["job_description"].startswith("Own platform")
    assert calls[0].payload["interview_type"] == "Technical"


@pytest.mark.asyncio
async def test_career_intelligence_keeps_dynamic_candidate_context_in_every_ai_call(
    monkeypatch,
):
    main = importlib.import_module("brain_api.main")
    calls: list[dict] = []

    async def fake_invoke(request):
        calls.append(request)
        return SimpleNamespace(
            result={"summary": f"{request.request_type} result"},
        )

    monkeypatch.setattr(main, "invoke", fake_invoke)
    response = await main.career_intelligence(main.CareerIntelRequest(
        person_id="candidate-77",
        current_role="Senior Backend Engineer",
        target_role="Staff Platform Engineer",
        location="Pune, India",
        career_dna_summary="Python, FastAPI, 38% latency reduction",
    ))

    assert len(calls) == 3
    assert {call.request_type for call in calls} == {
        "career_map",
        "salary_intelligence",
        "alternate_path",
    }
    for call in calls:
        assert call.user_id == "candidate-77"
        assert call.max_cost_usd == main.app_settings.ai_max_invocation_cost_usd
        assert call.payload["current_role"] == "Senior Backend Engineer"
        assert call.payload["location"] == "Pune, India"
        assert "38% latency reduction" in call.payload["career_dna_summary"]
    assert response["career_map"]["summary"] == "career_map result"
    assert response["salary_intelligence"]["summary"] == "salary_intelligence result"
    assert response["alternate_paths"]["summary"] == "alternate_path result"
