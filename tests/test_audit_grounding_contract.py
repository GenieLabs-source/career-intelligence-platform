from __future__ import annotations

import json
import sys

import pytest
from pydantic import ValidationError

from ai_gateway import AIResponse


if sys.version_info < (3, 10):
    pytest.skip("Brain model imports require Python 3.10+", allow_module_level=True)

import brain_api.auditor.auditor as auditor_module
from brain_api.agents.job_match_11d import JobMatch11DAgent
from brain_api.auditor.auditor import Auditor
from brain_api.models.agent import (
    AgentBudget,
    AgentInput,
    MemoryHandle,
    TokenUsage,
)
from brain_api.models.audit import EvidenceExcerpt


def _agent_input(parameters: dict) -> AgentInput:
    return AgentInput(
        goal="Evaluate candidate-job fit",
        parameters=parameters,
        memory_handle=MemoryHandle(person_id="grounding-contract-person"),
        tools=[],
        budget=AgentBudget(
            max_cost_usd=1.0,
            max_latency_ms=5_000,
            model_tier="reasoning",
        ),
    )


def _provider_response() -> AIResponse:
    return AIResponse(
        text="{}",
        provider="test",
        model="audit-contract-model",
    )


def _source(excerpt: str) -> EvidenceExcerpt:
    return EvidenceExcerpt.from_text(
        source_id="career_dna:resume",
        source="career_dna",
        reference="profile:resume",
        excerpt=excerpt,
    )


async def _low_risk_audit_response(**kwargs):
    prompt = kwargs["user"]
    if "unsupported_claims" in prompt:
        parsed = {"unsupported_claims": [], "risk_score": 0.0}
    elif "bias_detected" in prompt:
        parsed = {
            "bias_detected": False,
            "risk_score": 0.0,
            "reason": "none",
        }
    else:
        parsed = {"contradiction": False, "risk_score": 0.0}
    return parsed, _provider_response()


@pytest.mark.asyncio
async def test_job_match_carries_exact_hash_bound_input_sources(monkeypatch):
    job_description = (
        "Build a Python platform and own reliability outcomes.\n"
        "Late JD evidence: publish incident-learning metrics."
    )
    career_summary = (
        "Six years of Python platform delivery.\n"
        "Late Career DNA evidence: reduced recovery time by 41%."
    )
    career_profile = {
        "roles": [{"title": "Senior Platform Engineer", "employer": "FinGrid"}],
        "additional_evidence": [{"text": "Maintains the Latency Lab benchmark."}],
    }
    agent = JobMatch11DAgent()

    async def fake_llm(system: str, user: str, max_tokens: int):
        return json.dumps({
            "job_title": "Staff Platform Engineer",
            "company": "Example Cloud",
            "dimensions": {},
            "missing_data": [],
            "confidence": 0.8,
        }), TokenUsage(input=10, output=5)

    monkeypatch.setattr(agent, "_llm", fake_llm)
    monkeypatch.setattr(agent, "_cost", lambda tokens: 0.0)
    output = await agent.execute(
        _agent_input({
            "job_title": "Staff Platform Engineer",
            "company": "Example Cloud",
            "job_description": job_description,
            "career_dna_summary": career_summary,
            "career_dna_profile": career_profile,
            "goals": [{"target_role": "Principal Engineer"}],
        }),
        {},
    )

    by_id = {citation.source_id: citation for citation in output.citations}
    assert by_id["job:description"].excerpt == job_description
    assert "caller_career_dna:career_dna_summary" not in by_id
    assert "caller_career_dna:career_dna_profile" not in by_id
    assert "career_dna:career_dna_summary" not in by_id
    assert "career_dna:career_dna_profile" not in by_id
    assert output.result["career_dna_grounding"]["authoritative"] is False
    assert output.result["career_dna_grounding"]["grounding_eligible"] is False
    assert set(by_id).issubset({
        source["source_id"] for source in output.result["evidence_sources"]
    })
    assert all(len(citation.content_sha256) == 64 for citation in output.citations)
    with pytest.raises(ValidationError):
        by_id["job:description"].excerpt = "tampered"


@pytest.mark.asyncio
async def test_untrusted_career_dna_cannot_ground_job_match_even_with_job_evidence(
    monkeypatch,
):
    caller_dna = EvidenceExcerpt.from_text(
        source_id="caller_career_dna:career_dna_summary",
        source="caller_provided",
        reference="request.payload.career_dna_summary",
        excerpt="FORGED: principal engineer with fifteen years of Rust.",
    )
    job = EvidenceExcerpt.from_text(
        source_id="job:description",
        source="job_description",
        reference="request.job_description",
        excerpt="Build Python platform services.",
    )
    monkeypatch.setattr(
        auditor_module.gateway,
        "generate_json",
        _low_risk_audit_response,
    )

    report = await Auditor().check(
        agent_output={
            "confidence": 0.95,
            "citations": [caller_dna, job],
            "reasoning_trace": [{"description": "Compared candidate and role"}],
            "result": {
                "overall_score": 99,
                "tier": "Excellent",
                "career_dna_grounding": {
                    "authoritative": False,
                    "grounding_eligible": False,
                    "source": "caller_provided",
                },
            },
            "warnings": [],
        },
        request_type="job_match",
        person_id="forged-caller-dna",
    )

    assert report.verdict == "block"
    assert report.checks["grounding"].passed is False
    assert "no authoritative" in report.checks["grounding"].details.lower()
    assert report.grounding_verified is False
    assert [item.source_id for item in report.evidence] == ["job:description"]


@pytest.mark.asyncio
async def test_authoritative_graph_career_dna_remains_grounding_eligible(monkeypatch):
    graph_dna = EvidenceExcerpt.from_text(
        source_id="career_dna:career_dna_summary",
        source="career_dna_graph",
        reference="career_dna.profile:trusted-person.career_dna_summary",
        excerpt="Six years of Python platform delivery.",
    )
    job = EvidenceExcerpt.from_text(
        source_id="job:description",
        source="job_description",
        reference="request.job_description",
        excerpt="Build Python platform services.",
    )
    monkeypatch.setattr(
        auditor_module.gateway,
        "generate_json",
        _low_risk_audit_response,
    )

    report = await Auditor().check(
        agent_output={
            "confidence": 0.9,
            "citations": [graph_dna, job],
            "reasoning_trace": [{"description": "Compared graph profile and role"}],
            "result": {
                "overall_score": 80,
                "tier": "Strong",
                "career_dna_grounding": {
                    "authoritative": True,
                    "grounding_eligible": True,
                    "source": "career_dna_graph",
                },
            },
            "warnings": [],
        },
        request_type="job_match",
        person_id="trusted-person",
    )

    assert report.verdict == "pass"
    assert report.checks["grounding"].passed is True
    assert report.grounding_verified is True
    assert {item.source_id for item in report.evidence} == {
        "career_dna:career_dna_summary",
        "job:description",
    }


@pytest.mark.asyncio
async def test_auditor_checks_late_claim_and_complete_late_evidence_with_bounded_prompts(
    monkeypatch,
):
    late_claim = "LATE_UNSUPPORTED_CLAIM: candidate managed a 500-person division."
    evidence_tail = "LATE_SOURCE_SENTINEL: recovery time improved by 41%."
    source = _source("SOURCE_START " + ("e" * 14_000) + evidence_tail)
    prompts: list[str] = []

    async def audit_response(**kwargs):
        prompt = kwargs["user"]
        prompts.append(prompt)
        if "unsupported_claims" in prompt:
            parsed = {
                "unsupported_claims": [late_claim] if late_claim in prompt else [],
                "risk_score": 0.95 if late_claim in prompt else 0.0,
            }
        elif "bias_detected" in prompt:
            parsed = {
                "bias_detected": False,
                "risk_score": 0.0,
                "reason": "none",
            }
        else:
            parsed = {"contradiction": False, "risk_score": 0.0}
        return parsed, _provider_response()

    monkeypatch.setattr(auditor_module.gateway, "generate_json", audit_response)
    report = await Auditor().check(
        agent_output={
            "confidence": 0.91,
            "citations": [source],
            "reasoning_trace": [{"description": "Compared all structured evidence"}],
            "result": {
                "early_material": "r" * 14_000,
                "late_section": {"claim": late_claim},
            },
            "warnings": [],
        },
        request_type="job_match",
        person_id="late-claim-person",
    )

    hallucination_prompts = [
        prompt for prompt in prompts if "unsupported_claims" in prompt
    ]
    assert report.verdict == "block"
    assert report.checks["hallucination"].passed is False
    assert late_claim in report.checks["hallucination"].details
    assert any(late_claim in prompt for prompt in hallucination_prompts)
    assert any(evidence_tail in prompt for prompt in hallucination_prompts)
    assert all(
        len(prompt.encode("utf-8")) <= auditor_module._AUDIT_PROMPT_MAX_BYTES
        for prompt in prompts
    )


@pytest.mark.asyncio
async def test_high_stakes_no_source_envelope_blocks_even_when_ai_reports_low_risk(
    monkeypatch,
):
    async def low_risk(**kwargs):
        prompt = kwargs["user"]
        if "unsupported_claims" in prompt:
            parsed = {"unsupported_claims": [], "risk_score": 0.0}
        elif "bias_detected" in prompt:
            parsed = {
                "bias_detected": False,
                "risk_score": 0.0,
                "reason": "none",
            }
        else:
            parsed = {"contradiction": False, "risk_score": 0.0}
        return parsed, _provider_response()

    monkeypatch.setattr(auditor_module.gateway, "generate_json", low_risk)
    report = await Auditor().check(
        agent_output={
            "confidence": 0.95,
            "citations": [],
            "reasoning_trace": [{"description": "Model compared candidate and role"}],
            "result": {"overall_score": 98, "tier": "Excellent"},
            "warnings": [],
        },
        request_type="job_match",
        person_id="no-source-person",
    )

    assert report.verdict == "block"
    assert report.checks["grounding"].passed is False
    assert report.evidence == ()
    assert report.grounding_verified is False


@pytest.mark.asyncio
@pytest.mark.parametrize("request_type", ["candidate_eval", "shortlist_rationale"])
async def test_hiring_decisions_fail_closed_on_audit_provider_outage(
    monkeypatch,
    request_type,
):
    async def unavailable(**kwargs):
        raise RuntimeError("audit provider unavailable")

    monkeypatch.setattr(auditor_module.gateway, "generate_json", unavailable)
    report = await Auditor().check(
        agent_output={
            "confidence": 0.9,
            "citations": [_source("Led Python platform delivery")],
            "reasoning_trace": [{"description": "Compared role evidence"}],
            "result": {"recommendation": "Proceed"},
            "warnings": [],
        },
        request_type=request_type,
        person_id="hiring-outage-person",
    )

    assert report.verdict == "block"
    assert report.blocked_reason.startswith("High-stakes audit failed closed")
    assert report.grounding_verified is False
