from __future__ import annotations

import json
from pathlib import Path
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from test_support.fake_ai_server import (
    _job_match,
    _resume_extraction,
    completion_for,
    create_server,
)
from career_dna_service.ingestion.file_parser import extract_text_from_bytes
from career_dna_service.validation.cv_correlation import correlate_extraction_to_cv


def _matching_prompt(candidate_evidence: str) -> str:
    return f"""
    You are the Job Match Intelligence Engine.
    Job title: Senior Backend Platform Engineer
    Job description: Build Python, FastAPI, and distributed platform services.
    Career DNA evidence:
    {candidate_evidence}
    Score all 11 dimensions and return JSON now.
    """


def test_fake_matcher_changes_result_with_candidate_evidence_only():
    aligned = _job_match(_matching_prompt(
        "Senior Backend Engineer with Python, FastAPI, and platform reliability evidence."
    ))
    unrelated = _job_match(_matching_prompt(
        "Principal Product Manager with user research, experimentation, and growth evidence."
    ))

    assert aligned["overall_score"] == 50
    assert aligned["tier"] == "Weak"
    assert aligned["evidence_coverage"]["percentage"] == 57
    assert unrelated["overall_score"] == 13
    assert unrelated["tier"] == "Weak"
    assert unrelated["overall_score"] < aligned["overall_score"]
    assert aligned["dimensions"]["financial_alignment"]["signal"] == "unknown"
    assert aligned["dimensions"]["financial_alignment"]["score"] == 0
    assert aligned["dimensions"]["retention_probability"]["signal"] == "unknown"


def test_fake_matcher_does_not_award_points_without_candidate_evidence():
    result = _job_match(
        "Job title: Senior Backend Platform Engineer\n"
        "Job description: Build Python and FastAPI platform services."
    )

    assert result["overall_score"] == 0
    assert result["tier"] == "Weak"
    assert result["evidence_coverage"]["percentage"] == 0
    assert result["evidence_coverage"]["supported_dimensions"] == []
    assert set(result["evidence_coverage"]["unknown_dimensions"]) == set(
        result["dimensions"]
    )
    assert all(
        dimension["signal"] == "unknown" and dimension["score"] == 0
        for dimension in result["dimensions"].values()
    )


def test_fake_matcher_does_not_treat_target_role_as_candidate_experience():
    result = _job_match(_matching_prompt(
        "Principal Product Manager with user research and growth experiments.\n"
        "Candidate goals: Senior Backend Platform Engineer"
    ))

    assert result["overall_score"] == 13
    assert result["dimensions"]["skill_alignment"]["signal"] == "weak"


def test_fake_matcher_only_scores_optional_dimensions_when_evidence_exists():
    result = _job_match(_matching_prompt(
        "Senior Backend Engineer with Python, FastAPI, and platform reliability evidence.\n"
        "Motivators: mission impact\n"
        "Work style: collaborative small team\n"
        "Constraints: remote-only\n"
        "Hidden strengths: translates reliability risks for executives"
    ))

    assert result["dimensions"]["motivational_alignment"]["signal"] == "strong"
    assert result["dimensions"]["behavioral_fit"]["signal"] == "strong"
    assert result["dimensions"]["hidden_strengths"]["signal"] == "strong"
    assert result["dimensions"]["retention_probability"]["signal"] == "strong"
    assert result["dimensions"]["financial_alignment"]["signal"] == "unknown"
    assert result["evidence_coverage"]["percentage"] == 84


def test_fake_matcher_signals_follow_production_score_bands():
    result = _job_match(_matching_prompt(
        "Senior Backend Engineer with Python, FastAPI, and platform reliability evidence.\n"
        "Motivators: mission impact\n"
        "Work style: collaborative small team\n"
        "Constraints: remote-only\n"
        "Hidden strengths: translates reliability risks for executives"
    ))

    for dimension in result["dimensions"].values():
        score = dimension["score"]
        signal = dimension["signal"]
        if signal == "unknown":
            assert score == 0
        elif score >= 70:
            assert signal == "strong"
        elif score >= 40:
            assert signal == "moderate"
        else:
            assert signal == "weak"


def test_fake_resume_extraction_keeps_product_manager_metrics_domain_specific():
    source = (
        "Currently Principal Product Manager at HealthLoop, full-time in Remote. "
        "Improved activation by 24%. Patient onboarding experiment."
    )
    extracted = _resume_extraction(source)

    assert extracted["work_history"][0]["title_canonical"] == "Principal Product Manager"
    assert "Improved activation by 24%" in extracted["achievements"][0]["description"]
    assert "API latency" not in extracted["achievements"][0]["description"]
    assert correlate_extraction_to_cv(source, extracted)["status"] == "passed"


def test_fake_resume_extraction_uses_exact_source_provenance():
    source = (
        "Currently Senior Backend Engineer at FinGrid, full-time in Remote. "
        "Python and FastAPI. Reduced API latency by 38%. Platform performance."
    )

    extracted = _resume_extraction(f"Résumé text:\n\n{source}")
    correlation = correlate_extraction_to_cv(source, extracted)

    assert extracted["contract_version"] == "resume_extraction.v2"
    assert correlation["status"] == "passed"
    assert correlation["claims_supported"] >= 4
    assert correlation["claims_unsupported"] == 0


def test_fake_resume_extraction_passes_runtime_gate_for_browser_resumes():
    root = Path(__file__).resolve().parents[1]

    for filename in (
        "01-senior-backend-engineer.docx",
        "02-growth-product-manager.docx",
    ):
        path = root / "test-resumes" / filename
        source = extract_text_from_bytes(path.read_bytes(), "docx")
        extracted = _resume_extraction(f"Résumé text:\n\n{source}")
        correlation = correlate_extraction_to_cv(
            source,
            extracted,
            allow_legacy_import=False,
        )

        assert correlation["status"] == "passed", correlation
        assert correlation["claims_unsupported"] == 0


def test_fake_provider_prioritizes_audit_contract_over_embedded_agent_text():
    embedded_output = {
        "reasoning_trace": {
            "system_instruction": "You are the Job Match Intelligence Engine."
        }
    }
    audit_requests = (
        (
            'Return JSON: {"unsupported_claims": [], "risk_score": 0.0}.',
            {"unsupported_claims": [], "risk_score": 0.05},
        ),
        (
            'Return JSON: {"bias_detected": false, "risk_score": 0.0}.',
            {"bias_detected": False, "risk_score": 0.02, "reason": "none"},
        ),
        (
            'Return JSON: {"contradiction": false, "risk_score": 0.0}.',
            {"contradiction": False, "risk_score": 0.03},
        ),
    )

    for instruction, expected in audit_requests:
        result = completion_for({
            "messages": [{
                "role": "user",
                "content": f"{instruction}\nOutput packet: {json.dumps(embedded_output)}",
            }]
        })

        assert json.loads(result) == expected


def test_fake_mentor_uses_conversation_context_for_follow_up_answer():
    first = json.loads(completion_for({
        "messages": [{
            "role": "user",
            "content": (
                "You are Job Genie's mentor.\n"
                "Context: {'current_role': 'Senior Backend Engineer', "
                "'target_role': 'Staff Engineer'}\n"
                "How should I use my latency evidence?"
            ),
        }]
    }))
    second = json.loads(completion_for({
        "messages": [
            {
                "role": "user",
                "content": (
                    "You are Job Genie's mentor.\n"
                    "Context: {'current_role': 'Senior Backend Engineer', "
                    "'target_role': 'Staff Engineer'}\n"
                    "How should I use my latency evidence?"
                ),
            },
            {"role": "assistant", "content": first["response"]},
            {"role": "user", "content": "Which cross-team evidence should I add next?"},
        ]
    }))

    assert second["response"] != first["response"]
    assert "cross-team platform initiative" in second["response"]
    assert "38% latency evidence" in second["response"]


def test_fake_provider_grounds_imported_text_coach_in_career_dna():
    reply = completion_for({
        "system": (
            "You are a career strategist. Your core principle is DEPTH OVER "
            "BREADTH."
        ),
        "messages": [{
            "role": "user",
            "content": (
                "Career DNA: Senior Backend Engineer who improved API latency "
                "by 38%. What should I emphasize?"
            ),
        }],
    })

    assert "38% API-latency improvement" in reply
    assert "partner team" in reply


def test_fake_provider_returns_executable_coaching_plan():
    plan = json.loads(completion_for({
        "system": (
            "You are a career strategist with 20 years of experience turning "
            "coaching conversations into battle-tested execution plans."
        ),
        "messages": [{
            "role": "user",
            "content": (
                "Career DNA: Senior Backend Engineer with measured platform impact. "
                "Produce the action plan now."
            ),
        }],
    }))

    assert plan["title"] == "Staff Engineer evidence plan"
    assert plan["horizon"] == "30 days"
    assert len(plan["action_points"]) == 1
    assert plan["action_points"][0]["status"] == "pending"
    assert "Career DNA" in plan["action_points"][0]["why"]


def test_fake_provider_protects_provider_and_prompt_inspection_endpoints(monkeypatch):
    monkeypatch.setenv("FAKE_AI_API_KEY", "provider-secret")
    monkeypatch.setenv("FAKE_AI_INSPECTION_TOKEN", "inspection-secret")
    server = create_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"

    try:
        with pytest.raises(HTTPError) as inspection_error:
            urlopen(f"{base_url}/requests", timeout=5)
        assert inspection_error.value.code == 403

        unauthorized_post = Request(
            f"{base_url}/v1/chat/completions",
            data=json.dumps({"messages": []}).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(HTTPError) as provider_error:
            urlopen(unauthorized_post, timeout=5)
        assert provider_error.value.code == 401

        authorized_post = Request(
            f"{base_url}/v1/chat/completions",
            data=json.dumps({"messages": []}).encode(),
            headers={
                "Authorization": "Bearer provider-secret",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urlopen(authorized_post, timeout=5) as response:
            assert response.status == 200

        inspection_request = Request(
            f"{base_url}/requests",
            headers={"Authorization": "Bearer inspection-secret"},
        )
        with urlopen(inspection_request, timeout=5) as response:
            requests = json.load(response)["requests"]
        assert len(requests) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
