from __future__ import annotations

import sys

import pytest

from ai_gateway import AIResponse


if sys.version_info < (3, 10):
    pytest.skip("Brain model imports require Python 3.10+", allow_module_level=True)

import brain_api.auditor.auditor as auditor_module
from brain_api.auditor.auditor import Auditor


@pytest.mark.asyncio
async def test_auditor_blocks_high_stakes_output_when_ai_checks_are_unavailable(monkeypatch):
    async def unavailable(**kwargs):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(auditor_module.gateway, "generate_json", unavailable)
    report = await Auditor().check(
        agent_output={
            "confidence": 0.88,
            "citations": [{"source": "resume", "excerpt": "Supported evidence"}],
            "reasoning_trace": [{"description": "Compared Career DNA to job evidence"}],
            "result": (
                "The candidate is a strong fit based on five years of platform work, "
                "measured delivery outcomes, and the supplied role evidence."
            ),
            "warnings": [],
        },
        request_type="job_match",
        person_id="audit-provider-outage",
    )

    assert report.verdict == "block"
    assert "failed closed" in report.blocked_reason.lower()
    assert report.checks["hallucination"].passed is False
    assert report.checks["bias"].passed is False
    assert report.checks["contradiction"].passed is False
    assert all(check.score == 0.55 for name, check in report.checks.items() if name in {
        "hallucination", "bias", "contradiction"
    })
    assert any("unavailable" in annotation.note.lower() for annotation in report.annotations)


@pytest.mark.asyncio
async def test_auditor_treats_malformed_provider_json_as_unavailable(monkeypatch):
    async def malformed(**kwargs):
        return {}, AIResponse(
            text="{}",
            provider="test",
            model="audit-test-model",
            input_tokens=10,
            output_tokens=5,
            metadata={"estimated_cost_usd": 0.00002},
        )

    monkeypatch.setattr(auditor_module.gateway, "generate_json", malformed)
    report = await Auditor().check(
        agent_output={
            "confidence": 0.88,
            "citations": [{"source": "resume", "excerpt": "Supported evidence"}],
            "reasoning_trace": [{"description": "Compared Career DNA to job evidence"}],
            "result": (
                "The candidate is a strong fit based on five years of platform work, "
                "measured delivery outcomes, and the supplied role evidence."
            ),
            "warnings": [],
        },
        request_type="job_match",
        person_id="audit-malformed-response",
    )

    assert report.verdict == "block"
    assert report.overall_risk_score == 0.55
    assert report.checks["hallucination"].passed is False
    assert report.checks["bias"].passed is False
    assert report.checks["contradiction"].passed is False
    assert report.tokens_used.input == 30
    assert report.tokens_used.output == 15
    assert report.cost_usd == pytest.approx(0.00006)


@pytest.mark.asyncio
async def test_auditor_cannot_pass_contradictory_positive_flags_with_zero_risk(monkeypatch):
    async def contradictory(**kwargs):
        prompt = kwargs.get("user", "")
        if "unsupported_claims" in prompt:
            parsed = {"unsupported_claims": ["unsupported metric"], "risk_score": 0.0}
        elif "bias_detected" in prompt:
            parsed = {"bias_detected": True, "risk_score": 0.0, "reason": "detected"}
        else:
            parsed = {"contradiction": True, "risk_score": 0.0}
        return parsed, AIResponse(
            text="{}",
            provider="test",
            model="audit-test-model",
        )

    monkeypatch.setattr(auditor_module.gateway, "generate_json", contradictory)
    report = await Auditor().check(
        agent_output={
            "confidence": 0.88,
            "citations": [{"source": "resume", "excerpt": "Supported evidence"}],
            "reasoning_trace": [{"description": "Compared evidence"}],
            "result": (
                "The candidate is a strong fit based on five years of platform work, "
                "measured delivery outcomes, and the supplied role evidence."
            ),
            "warnings": [],
        },
        request_type="job_match",
        person_id="audit-contradictory-flags",
    )

    assert report.verdict == "block"
    assert report.checks["hallucination"].passed is False
    assert report.checks["hallucination"].score == 0.55
    assert report.checks["bias"].score == 0.55
    assert report.checks["contradiction"].score == 0.55


@pytest.mark.asyncio
async def test_auditor_skips_provider_calls_that_cannot_fit_cost_budget(monkeypatch):
    calls = 0

    async def must_not_run(**kwargs):
        nonlocal calls
        calls += 1
        raise AssertionError("audit provider must not be called")

    monkeypatch.setattr(auditor_module.gateway, "generate_json", must_not_run)
    report = await Auditor().check(
        agent_output={
            "confidence": 0.88,
            "citations": [{"source": "resume", "excerpt": "Supported evidence"}],
            "reasoning_trace": [{"description": "Compared evidence"}],
            "result": (
                "The candidate is a strong fit based on five years of platform work, "
                "measured outcomes, and supplied evidence."
            ),
            "warnings": [],
        },
        request_type="job_match",
        person_id="audit-budget-test",
        max_cost_usd=0.000000001,
    )

    assert calls == 0
    assert report.cost_usd == 0.0
    assert report.tokens_used.total == 0
    assert report.verdict == "block"
    assert report.checks["hallucination"].passed is False
    assert report.checks["bias"].passed is False
    assert report.checks["contradiction"].passed is False
    assert all(
        "cost budget" in report.checks[name].details.lower()
        for name in ("hallucination", "bias", "contradiction")
    )


@pytest.mark.asyncio
async def test_auditor_only_annotates_low_stakes_coaching_provider_outage(monkeypatch):
    async def unavailable(**kwargs):
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(auditor_module.gateway, "generate_json", unavailable)
    report = await Auditor().check(
        agent_output={
            "confidence": 0.88,
            "citations": [{
                "source": "career_dna",
                "reference": "profile:skills",
                "excerpt": "Led Python platform delivery",
            }],
            "reasoning_trace": [{"description": "Prepared coaching advice"}],
            "result": {"response": "Practice explaining the platform trade-off."},
            "warnings": [],
        },
        request_type="mentor_session",
        person_id="coaching-provider-outage",
    )

    assert report.verdict == "annotate"
    assert report.checks["hallucination"].passed is False
    assert report.checks["contradiction"].passed is False
    assert report.checks["bias"].passed is True


@pytest.mark.asyncio
async def test_auditor_checks_short_unsupported_claims_and_contradictions(monkeypatch):
    prompts = []

    async def audit_response(**kwargs):
        prompt = kwargs["user"]
        prompts.append(prompt)
        if "unsupported_claims" in prompt:
            parsed = {
                "unsupported_claims": ["Candidate committed fraud"],
                "risk_score": 0.9,
            }
        elif "bias_detected" in prompt:
            parsed = {
                "bias_detected": False,
                "risk_score": 0.0,
                "reason": "none",
            }
        else:
            parsed = {"contradiction": True, "risk_score": 0.8}
        return parsed, AIResponse(
            text="{}",
            provider="test",
            model="audit-test-model",
        )

    monkeypatch.setattr(auditor_module.gateway, "generate_json", audit_response)
    report = await Auditor().check(
        agent_output={
            "confidence": 0.95,
            "citations": [],
            "reasoning_trace": [{"description": "No misconduct evidence found"}],
            "result": "Candidate committed fraud.",
            "warnings": [],
        },
        request_type="job_match",
        person_id="audit-short-claim",
    )

    assert len("Candidate committed fraud.") < 50
    assert len(prompts) == 3
    assert report.verdict == "block"
    assert report.checks["hallucination"].passed is False
    assert report.checks["hallucination"].score == 0.9
    assert report.checks["contradiction"].passed is False
    assert report.checks["contradiction"].score == 0.8
