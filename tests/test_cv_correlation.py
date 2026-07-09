from __future__ import annotations

import json
from pathlib import Path

from career_dna_service.validation.cv_correlation import correlate_cv_to_career_dna


FIXTURE_DIR = Path(__file__).parent / "fixtures"


def _load_backend_expected() -> dict:
    return json.loads((FIXTURE_DIR / "career_dna" / "backend_engineer_expected.json").read_text())


def _backend_profile() -> dict:
    return {
        "person_id": "golden-backend",
        "roles": [
            {
                "title": "Senior Backend Engineer",
                "title_canonical": "Senior Backend Engineer",
                "company": "FinGrid",
                "employer": "FinGrid",
                "is_current": True,
            }
        ],
        "skills": [
            {"name": "Python"},
            {"name": "FastAPI"},
            {"name": "SQL"},
            {"name": "Redis"},
            {"name": "Docker"},
            {"name": "Neo4j"},
        ],
        "achievements": [
            {
                "description": "Improved API latency by 38%.",
                "metric": "38%",
                "metric_type": "percentage",
                "metric_value": 38,
                "metric_unit": "%",
            }
        ],
        "education": [
            {
                "institution": "National Institute of Technology",
                "degree": "bachelor",
                "degree_aliases": ["B.Tech"],
                "field": "Computer Science",
                "year": "2017",
            }
        ],
        "certifications": [
            {
                "name": "AWS Certified Solutions Architect",
                "issuer": "Amazon Web Services",
                "year": 2022,
            }
        ],
        "additional_evidence": [],
    }


def test_cv_correlation_passes_for_golden_backend_resume_and_profile():
    resume = (FIXTURE_DIR / "resumes" / "backend_engineer.txt").read_text()
    report = (
        "Current: Senior Backend Engineer at FinGrid | "
        "Skills: Python, FastAPI, SQL, Redis, Docker, Neo4j | "
        "Achievements: Improved API latency by 38% | "
        "Certifications: AWS Certified Solutions Architect by Amazon Web Services (2022)"
    )

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=_backend_profile(),
        expected_facts=_load_backend_expected(),
        report_text=report,
    )

    assert result["passed"] is True
    assert result["coverage"] == 100
    assert result["metric_preservation"] == "passed"
    assert result["unsupported_claims"] == []
    assert result["missing_critical_facts"] == []


def test_cv_correlation_fails_when_report_invents_unsupported_claim():
    resume = (FIXTURE_DIR / "resumes" / "backend_engineer.txt").read_text()
    report = "Strong backend profile with Kubernetes and people management experience."

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=_backend_profile(),
        expected_facts=_load_backend_expected(),
        report_text=report,
    )

    assert result["passed"] is False
    assert set(result["unsupported_claims"]) == {"Kubernetes", "people management"}


def test_cv_correlation_fails_when_metric_is_lost_from_profile_and_report():
    resume = (FIXTURE_DIR / "resumes" / "backend_engineer.txt").read_text()
    profile = _backend_profile()
    profile["achievements"][0]["description"] = "Improved API latency."
    profile["achievements"][0].pop("metric")
    profile["achievements"][0].pop("metric_value")
    profile["achievements"][0].pop("metric_unit")

    result = correlate_cv_to_career_dna(
        resume_text=resume,
        profile=profile,
        expected_facts=_load_backend_expected(),
        report_text="Current: Senior Backend Engineer at FinGrid.",
    )

    assert result["passed"] is False
    assert result["metric_preservation"] == "failed"
    assert any(item["label"] == "38%" for item in result["missing_critical_facts"])
