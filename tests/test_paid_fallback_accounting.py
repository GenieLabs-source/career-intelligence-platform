from __future__ import annotations

import sys

import pytest

from ai_gateway import AIResponse, ProviderResponseError
import career_dna_service.job_scraper.scraper as scraper_module

if sys.version_info >= (3, 10):
    import brain_api.agents.research as research_module
    from brain_api.agents.research import ResearchAgent
    from brain_api.models.agent import AgentBudget, AgentInput, MemoryHandle


requires_brain_runtime = pytest.mark.skipif(
    sys.version_info < (3, 10),
    reason="Brain agent imports require Python 3.10+",
)


def _response(*, cost_usd: float = 0.0042) -> AIResponse:
    return AIResponse(
        text="billed provider response",
        provider="test-provider",
        model="test-model",
        input_tokens=31,
        output_tokens=17,
        metadata={"estimated_cost_usd": cost_usd, "usage_source": "provider"},
    )


def _research_input() -> AgentInput:
    return AgentInput(
        goal="Research a move into staff engineering",
        parameters={"target_role": "Staff Engineer"},
        memory_handle=MemoryHandle(person_id="fallback-accounting-person"),
        tools=[],
        budget=AgentBudget(
            max_cost_usd=1.0,
            max_latency_ms=5000,
            model_tier="reasoning",
        ),
    )


async def _career_dna_tool(self, name, tool_input, person_id):
    if name == "get_career_dna":
        return {
            "roles": [
                {
                    "title": "Senior Backend Engineer",
                    "seniority": "senior",
                    "is_current": True,
                }
            ]
        }
    return {"status": "ok"}


@pytest.mark.asyncio
@requires_brain_runtime
async def test_research_parse_fallback_retains_billed_usage(monkeypatch):
    billed_response = _response()

    async def malformed_json(**kwargs):
        raise ProviderResponseError(
            "AI provider returned invalid JSON",
            response=billed_response,
        )

    monkeypatch.setattr(ResearchAgent, "_call_tool", _career_dna_tool)
    monkeypatch.setattr(research_module.gateway, "generate_json", malformed_json)

    result = await ResearchAgent().execute(_research_input(), {})

    assert result.result["data_quality"] == "low"
    assert result.result["caveats"] == [
        "Provider JSON synthesis failed; deterministic fallback used"
    ]
    assert result.tokens.input == 31
    assert result.tokens.output == 17
    assert result.cost_usd == pytest.approx(0.0042)


@pytest.mark.asyncio
@requires_brain_runtime
async def test_research_postprocessing_fallback_counts_response_once(monkeypatch):
    billed_response = _response(cost_usd=0.0025)

    async def wrong_shape(**kwargs):
        return ["not", "an", "object"], billed_response

    monkeypatch.setattr(ResearchAgent, "_call_tool", _career_dna_tool)
    monkeypatch.setattr(research_module.gateway, "generate_json", wrong_shape)

    result = await ResearchAgent().execute(_research_input(), {})

    assert result.result["data_quality"] == "low"
    assert result.tokens.total == 48
    assert result.cost_usd == pytest.approx(0.0025)


@pytest.mark.asyncio
@requires_brain_runtime
async def test_research_success_preserves_result_and_billed_usage(monkeypatch):
    billed_response = _response(cost_usd=0.0019)
    provider_result = {
        "findings": "The evidence supports a plausible transition.",
        "key_insights": ["Backend scope is relevant"],
        "data_points": [{"label": "Evidence sources", "value": "3"}],
        "confidence": 0.8,
        "data_quality": "high",
        "caveats": [],
    }

    async def valid_json(**kwargs):
        return provider_result, billed_response

    monkeypatch.setattr(ResearchAgent, "_call_tool", _career_dna_tool)
    monkeypatch.setattr(research_module.gateway, "generate_json", valid_json)

    result = await ResearchAgent().execute(_research_input(), {})

    assert result.result == provider_result
    assert result.confidence == pytest.approx(0.8)
    assert result.tokens.total == 48
    assert result.cost_usd == pytest.approx(0.0019)


@pytest.mark.asyncio
async def test_job_generation_parse_fallback_retains_billed_usage(monkeypatch):
    billed_response = _response()

    async def malformed_json(**kwargs):
        raise ProviderResponseError(
            "AI provider returned invalid JSON",
            response=billed_response,
        )

    monkeypatch.setattr(scraper_module.gateway, "is_configured", lambda: True)
    monkeypatch.setattr(scraper_module.gateway, "generate_json", malformed_json)

    jobs = await scraper_module.ai_generate_jobs(
        ["backend engineer remote"],
        {"person_id": "fallback-accounting-person"},
        count=2,
    )

    assert jobs == []
    assert jobs.tokens_used == 48
    assert jobs.cost_usd == pytest.approx(0.0042)
    assert jobs.model == "test-model"


@pytest.mark.asyncio
async def test_job_generation_conversion_fallback_retains_billed_usage(monkeypatch):
    billed_response = _response(cost_usd=0.0033)

    async def invalid_job(**kwargs):
        return [{"title": "Valid first item"}, "invalid second item"], billed_response

    monkeypatch.setattr(scraper_module.gateway, "is_configured", lambda: True)
    monkeypatch.setattr(scraper_module.gateway, "generate_json", invalid_job)

    jobs = await scraper_module.ai_generate_jobs(
        ["backend engineer remote"],
        {"person_id": "fallback-accounting-person"},
        count=2,
    )

    assert jobs == []
    assert jobs.tokens_used == 48
    assert jobs.cost_usd == pytest.approx(0.0033)
    assert jobs.model == "test-model"


@pytest.mark.asyncio
async def test_job_generation_success_preserves_jobs_and_billed_usage(monkeypatch):
    billed_response = _response(cost_usd=0.0017)

    async def valid_job(**kwargs):
        return [
            {
                "title": "Senior Backend Engineer",
                "company": "Example Corp",
                "apply_url": "https://example.test/apply",
                "description": "Build reliable Python services.",
                "date_posted": "2 hours ago",
                "location": "Remote",
                "source": "linkedin",
            }
        ], billed_response

    monkeypatch.setattr(scraper_module.gateway, "is_configured", lambda: True)
    monkeypatch.setattr(scraper_module.gateway, "generate_json", valid_job)

    jobs = await scraper_module.ai_generate_jobs(
        ["backend engineer remote"],
        {"person_id": "fallback-accounting-person"},
        count=1,
    )

    assert len(jobs) == 1
    assert jobs[0].title == "Senior Backend Engineer"
    assert jobs[0].source == "ai:linkedin"
    assert jobs.tokens_used == 48
    assert jobs.cost_usd == pytest.approx(0.0017)
    assert jobs.model == "test-model"
