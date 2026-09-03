from __future__ import annotations

import json

import pytest

from brain_api.agents.alternate_path import _build_prompt as alternate_prompt
from brain_api.agents.mentor import MentorAgent
from brain_api.agents.salary_intelligence import (
    SALARY_ESTIMATE_DISCLAIMER,
    SalaryIntelligenceAgent,
    _build_prompt as salary_prompt,
)
from brain_api.career_context import render_ai_context
from brain_api.models.agent import AgentBudget, AgentInput, MemoryHandle, TokenUsage


LATE_EVIDENCE = "LATE-MISC-EVIDENCE-7f3c"


def _input(parameters: dict) -> AgentInput:
    return AgentInput(
        goal="Provide evidence-based coaching",
        parameters=parameters,
        memory_handle=MemoryHandle(person_id="context-person"),
        tools=[],
        budget=AgentBudget(
            max_cost_usd=0.05,
            max_latency_ms=10_000,
            model_tier="reasoning",
        ),
    )


def _large_profile() -> dict:
    return {
        "roles": [
            {"title": f"Role {index}", "details": "x" * 180}
            for index in range(35)
        ],
        "additional_evidence": [
            {"category": "miscellaneous", "text": LATE_EVIDENCE},
        ],
    }


def test_context_renderer_preserves_late_miscellaneous_evidence():
    rendered = render_ai_context(_large_profile())

    assert LATE_EVIDENCE in rendered
    assert json.loads(rendered)["additional_evidence"][0]["text"] == LATE_EVIDENCE


def test_alternate_and_salary_prompts_do_not_prefix_truncate_career_dna():
    profile = _large_profile()
    parameters = {
        "current_role": "Senior Engineer",
        "target_role": "Staff Engineer",
        "career_dna_profile": profile,
        "additional": {"late_signal": LATE_EVIDENCE},
    }

    assert LATE_EVIDENCE in alternate_prompt(parameters, "")
    assert LATE_EVIDENCE in salary_prompt(parameters)


def test_alternate_and_salary_prompts_do_not_duplicate_rendered_profile_fields():
    parameters = {
        "current_role": "Senior Engineer",
        "target_role": "Staff Engineer",
        "career_dna_summary": "UNIQUE-SUMMARY-EVIDENCE",
        "career_dna_profile": {"additional_evidence": ["UNIQUE-PROFILE-EVIDENCE"]},
        "unmapped_resume_section": {"proof": "UNIQUE-MISC-EVIDENCE"},
    }

    for prompt in (alternate_prompt(parameters, ""), salary_prompt(parameters)):
        assert prompt.count("UNIQUE-SUMMARY-EVIDENCE") == 1
        assert prompt.count("UNIQUE-PROFILE-EVIDENCE") == 1
        assert prompt.count("UNIQUE-MISC-EVIDENCE") == 1


@pytest.mark.asyncio
async def test_mentor_prompt_keeps_late_profile_and_unknown_context(monkeypatch):
    captured: dict[str, str] = {}

    async def fake_llm(self, system: str, user: str, max_tokens: int):
        captured["user"] = user
        return json.dumps({
            "response": "Use the additional portfolio evidence.",
            "follow_up_questions": [],
            "insights_discovered": [],
            "confidence": 0.9,
        }), TokenUsage(input=20, output=10)

    monkeypatch.setattr(MentorAgent, "_llm", fake_llm)
    await MentorAgent().execute(
        _input({
            "message": "What should I emphasize?",
            "career_dna_profile": _large_profile(),
            "unmapped_resume_section": {"proof": LATE_EVIDENCE},
        }),
        {},
    )

    assert LATE_EVIDENCE in captured["user"]
    assert "unmapped_resume_section" in captured["user"]


@pytest.mark.asyncio
async def test_salary_output_cannot_claim_live_market_verification(monkeypatch):
    async def fake_llm(self, system: str, user: str, max_tokens: int):
        return json.dumps({
            "target_role": "Staff Engineer",
            "location": "Pune",
            "seniority": "staff",
            "market_data": {
                "p25": "INR 45L",
                "p50_median": "INR 55L",
                "p75": "INR 65L",
                "p90_top": "INR 80L",
                "data_source": "Claimed current salary sites",
                "data_year": "2026",
                "confidence": 0.7,
            },
            "candidate_position": {},
            "peer_company_bands": [],
            "negotiation_strategy": {},
            "equity_analysis": {},
        }), TokenUsage(input=20, output=10)

    monkeypatch.setattr(SalaryIntelligenceAgent, "_llm", fake_llm)
    output = await SalaryIntelligenceAgent().execute(
        _input({"target_role": "Staff Engineer", "location": "Pune"}),
        {},
    )

    assert output.result["market_data"]["data_source"] == (
        "AI model estimate; no live compensation source queried"
    )
    assert output.result["data_quality"]["live_market_data_used"] is False
    assert output.result["data_quality"]["verification_required"] is True
    assert output.result["data_quality"]["model_reported_reference_basis"] == (
        "Claimed current salary sites"
    )
    assert SALARY_ESTIMATE_DISCLAIMER in output.warnings
