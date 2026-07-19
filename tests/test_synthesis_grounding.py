from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from ai_gateway import AIResponse


if sys.version_info < (3, 10):
    pytest.skip("Brain model imports require Python 3.10+", allow_module_level=True)

import brain_api.synthesis.engine as synthesis_module
from brain_api.models.audit import AuditReport, EvidenceExcerpt
from brain_api.synthesis.engine import SynthesisEngine


def _response() -> AIResponse:
    return AIResponse(
        text="{}",
        provider="test",
        model="synthesis-test-model",
        input_tokens=15,
        output_tokens=8,
        metadata={"estimated_cost_usd": 0.000031},
    )


def _evidence(source_id: str, excerpt: str) -> EvidenceExcerpt:
    return EvidenceExcerpt.from_text(
        source_id=source_id,
        source="career_dna",
        reference=f"profile:{source_id}",
        excerpt=excerpt,
    )


@pytest.mark.asyncio
async def test_synthesis_accepts_only_extractive_grounded_explanation(monkeypatch):
    recommendation = _evidence(
        "interview_recommendation",
        "Proceed to a structured interview.",
    )
    delivery = _evidence("delivery", "Led Python platform delivery")

    async def grounded(**kwargs):
        return {
            "summary": "Proceed to a structured interview.",
            "reasoning": "Led Python platform delivery",
            "evidence": ["Led Python platform delivery"],
            "confidence_note": "This model-authored note is ignored.",
        }, _response()

    monkeypatch.setattr(synthesis_module.gateway, "generate_json", grounded)
    _, explanation, tokens, cost = await SynthesisEngine().synthesize(
        result={"recommendation": "Proceed to a structured interview."},
        reasoning_trace=[{
            "description": "Platform delivery evidence supports the recommendation."
        }],
        citations=[SimpleNamespace(excerpt="This raw citation must be ignored")],
        audit=AuditReport.passing(
            "grounded-audit",
            evidence=[recommendation, delivery],
        ),
        request_type="candidate_eval",
        surface="recruiter_saas",
        confidence=0.91,
    )

    assert explanation.summary == "Proceed to a structured interview."
    assert explanation.reasoning == "Led Python platform delivery"
    assert explanation.evidence == ["Led Python platform delivery"]
    assert explanation.confidence_note is None
    assert tokens.input == 15
    assert tokens.output == 8
    assert cost == pytest.approx(0.000031)


@pytest.mark.asyncio
async def test_synthesis_discards_post_audit_hallucinations(monkeypatch):
    delivery = _evidence("delivery", "Led Python platform delivery")

    async def hallucinated(**kwargs):
        return {
            "summary": "The candidate committed fraud at Acme in 2024.",
            "reasoning": "A secret background check proves financial misconduct.",
            "evidence": ["Unverified criminal record"],
            "confidence_note": "Certain.",
        }, _response()

    monkeypatch.setattr(synthesis_module.gateway, "generate_json", hallucinated)
    _, explanation, tokens, cost = await SynthesisEngine().synthesize(
        result={
            "recommendation": "Proceed to a structured interview.",
            "overall_score": 78,
            "tier": "Strong",
        },
        reasoning_trace=[{
            "description": "Platform delivery evidence supports the recommendation."
        }],
        citations=[SimpleNamespace(excerpt="Unverified criminal record")],
        audit=AuditReport.passing(
            "hallucination-audit",
            evidence=[delivery],
        ),
        request_type="job_match",
        surface="recruiter_saas",
        confidence=0.91,
    )

    rendered = " ".join([
        explanation.summary,
        explanation.reasoning,
        *explanation.evidence,
        explanation.confidence_note or "",
    ]).lower()
    assert explanation.summary == "Strong match (overall score: 78)."
    assert explanation.reasoning == "Led Python platform delivery"
    assert explanation.evidence == ["Led Python platform delivery"]
    assert "fraud" not in rendered
    assert "misconduct" not in rendered
    assert "criminal" not in rendered
    assert tokens.input == 15
    assert tokens.output == 8
    assert cost == pytest.approx(0.000031)


@pytest.mark.asyncio
async def test_synthesis_never_uses_unaudited_result_or_raw_citation(monkeypatch):
    provider_called = False

    async def must_not_run(**kwargs):
        nonlocal provider_called
        provider_called = True
        raise AssertionError("synthesis provider must not run without audited evidence")

    monkeypatch.setattr(synthesis_module.gateway, "generate_json", must_not_run)
    _, explanation, tokens, cost = await SynthesisEngine().synthesize(
        result={
            "recommendation": "Reject because of an invented background check.",
        },
        reasoning_trace=[{"description": "Model-authored reasoning"}],
        citations=[SimpleNamespace(excerpt="Unverified criminal record")],
        audit=AuditReport.passing("no-grounding-audit"),
        request_type="candidate_eval",
        surface="recruiter_saas",
        confidence=0.91,
    )

    rendered = " ".join([
        explanation.summary,
        explanation.reasoning,
        *explanation.evidence,
    ]).lower()
    assert provider_called is False
    assert "background" not in rendered
    assert "criminal" not in rendered
    assert explanation.evidence == []
    assert tokens.total == 0
    assert cost == 0.0
