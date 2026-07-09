from __future__ import annotations

import pytest

from career_dna_service.graph.queries import profile as profile_queries


@pytest.fixture
def resume_schema_graph(monkeypatch):
    queries: list[str] = []

    async def fake_run_query(query: str, params: dict):
        queries.append(query)

        if "HELD_ROLE" in query and "HAS_ACHIEVEMENT" in query:
            return [
                {
                    "id": "achievement-1",
                    "description": "Improved API latency by 38%.",
                    "metric_type": "percentage",
                    "metric_value": 38,
                    "metric_unit": "%",
                    "metric": "38 %",
                    "context": "LedgerWorks latency section",
                    "impact": "Improved API latency",
                    "confidence": None,
                    "status": None,
                    "role_id": "role-1",
                    "role_title": "Senior Backend Engineer",
                }
            ]

        if "HAS_ACHIEVEMENT" in query:
            return [
                {
                    "description": "Improved API latency by 38%.",
                    "metric_type": None,
                    "metric_value": None,
                    "metric_unit": None,
                    "metric": "38%",
                    "impact": "Improved API latency",
                    "confidence": 0.95,
                    "status": "verified",
                    "role_id": None,
                    "role_title": None,
                }
            ]

        if "HELD_ROLE" in query and "Role" in query:
            return [
                {
                    "id": "role-1",
                    "sequence": 1,
                    "title": "Senior Backend Engineer",
                    "title_canonical": "Senior Backend Engineer",
                    "title_raw": "Sr Backend Eng",
                    "canonical": "Senior Backend Engineer",
                    "company": "FinGrid",
                    "employer": "FinGrid",
                    "seniority": "senior",
                    "function": "engineering",
                    "start_date": "2021-01-01",
                    "end_date": None,
                    "is_current": True,
                    "description": "Built FastAPI services and platform systems.",
                }
            ]

        if "HAS_SKILL" in query:
            return [
                {
                    "id": "skill-fastapi",
                    "name": "FastAPI",
                    "display_name": "FastAPI",
                    "category": None,
                    "confidence": 0.91,
                    "source": "resume",
                    "proficiency": 0.82,
                    "years": 4,
                    "is_primary": True,
                    "context_snippets_json": '["Built FastAPI services.", "Owned PostgreSQL APIs."]',
                }
            ]

        if "EARNED_DEGREE" in query:
            return [
                {
                    "institution": "National Institute of Technology",
                    "degree": "bachelor",
                    "degree_type": "bachelor",
                    "field": "Computer Science",
                    "start_year": 2013,
                    "end_year": 2017,
                    "year": "2017",
                    "gpa": None,
                    "honors": "Distinction",
                }
            ]

        if "HAS_EDUCATION" in query:
            return [
                {
                    "institution": "National Institute of Technology",
                    "degree": "B.Tech",
                    "degree_type": "bachelor",
                    "field": "Computer Science",
                    "start_year": 2013,
                    "end_year": 2017,
                    "year": "2017",
                    "gpa": 8.4,
                    "honors": None,
                }
            ]

        if "HAS_CERTIFICATION" in query:
            return [
                {
                    "id": "cert-aws",
                    "name": "AWS Certified Solutions Architect",
                    "issuer": "Amazon Web Services",
                    "year": 2022,
                }
            ]

        return []

    monkeypatch.setattr(profile_queries, "run_query", fake_run_query)
    return queries


@pytest.mark.asyncio
async def test_full_profile_reads_resume_pipeline_schema_losslessly(resume_schema_graph):
    result = await profile_queries.get_full_profile("person-1")

    assert result["person_id"] == "person-1"
    assert result["roles"][0]["title"] == "Senior Backend Engineer"
    assert result["roles"][0]["title_canonical"] == "Senior Backend Engineer"
    assert result["roles"][0]["title_raw"] == "Sr Backend Eng"
    assert result["roles"][0]["company"] == "FinGrid"
    assert result["roles"][0]["employer"] == "FinGrid"

    assert result["skills"][0]["name"] == "FastAPI"
    assert result["skills"][0]["display_name"] == "FastAPI"
    assert result["skills"][0]["proficiency"] == 0.82
    assert result["skills"][0]["years"] == 4
    assert result["skills"][0]["context_snippets"] == [
        "Built FastAPI services.",
        "Owned PostgreSQL APIs.",
    ]

    assert result["education"][0]["institution"] == "National Institute of Technology"
    assert result["education"][0]["degree_type"] == "bachelor"
    assert result["education"][0]["field"] == "Computer Science"
    assert result["education"][0]["year"] == "2017"
    assert result["education"][0]["gpa"] == 8.4
    assert result["education"][0]["honors"] == "Distinction"
    assert result["education"][0]["degree_aliases"] == ["B.Tech"]
    assert len(result["education"]) == 1

    achievement = result["achievements"][0]
    assert achievement["description"] == "Improved API latency by 38%."
    assert achievement["metric_type"] == "percentage"
    assert achievement["metric_value"] == 38
    assert achievement["metric_unit"] == "%"
    assert achievement["metric"] == "38%"
    assert achievement["role_title"] == "Senior Backend Engineer"
    assert achievement["status"] == "verified"
    assert achievement["confidence"] == 0.95
    assert achievement["context"] == "LedgerWorks latency section"
    assert len(result["achievements"]) == 1

    assert result["certifications"][0]["name"] == "AWS Certified Solutions Architect"
    assert result["certifications"][0]["issuer"] == "Amazon Web Services"
    assert result["additional_evidence"] == []

    assert result["summary"]["current_role"]["title"] == "Senior Backend Engineer"
    assert result["summary"]["top_skills"] == ["FastAPI"]

    joined_queries = "\n".join(resume_schema_graph)
    assert "AT_EMPLOYER" in joined_queries
    assert "EARNED_DEGREE" in joined_queries
    assert "HAS_ACHIEVEMENT" in joined_queries


@pytest.mark.asyncio
async def test_career_narrative_uses_recovered_resume_metrics(resume_schema_graph):
    narrative = await profile_queries.get_career_narrative("person-1")

    assert "Senior Backend Engineer at FinGrid" in narrative
    assert "Skills: FastAPI" in narrative
    assert "Improved API latency by 38%" in narrative
    assert "AWS Certified Solutions Architect by Amazon Web Services" in narrative


@pytest.mark.asyncio
async def test_full_profile_preserves_legacy_graph_shape(monkeypatch):
    queries: list[str] = []

    async def fake_run_query(query: str, params: dict):
        queries.append(query)

        if "HELD_ROLE" in query and "HAS_ACHIEVEMENT" in query:
            return []

        if "HAS_ACHIEVEMENT" in query:
            return [
                {
                    "description": "Improved activation",
                    "metric_type": None,
                    "metric_value": None,
                    "metric_unit": None,
                    "metric": "24 %",
                    "impact": "User growth",
                    "confidence": 0.77,
                    "status": "verified",
                    "role_id": None,
                    "role_title": None,
                }
            ]

        if "HELD_ROLE" in query and "Role" in query:
            return [
                {
                    "id": "legacy-role-1",
                    "sequence": None,
                    "title": "Product Manager",
                    "title_canonical": "Product Manager",
                    "title_raw": "Product Manager",
                    "canonical": "Product Manager",
                    "company": "HealthLoop",
                    "employer": "HealthLoop",
                    "seniority": "principal",
                    "function": "product",
                    "start_date": "2020-01-01",
                    "end_date": None,
                    "is_current": True,
                    "description": "Owned product strategy.",
                }
            ]

        if "HAS_SKILL" in query:
            return [
                {
                    "id": "legacy-skill-1",
                    "name": "Roadmap Planning",
                    "display_name": "Roadmap Planning",
                    "category": "product",
                    "confidence": 0.88,
                    "source": "profile",
                    "proficiency": None,
                    "years": None,
                    "is_primary": None,
                }
            ]

        if "EARNED_DEGREE" in query:
            return []

        if "HAS_EDUCATION" in query:
            return [
                {
                    "institution": "Delhi University",
                    "degree": "MBA",
                    "degree_type": None,
                    "field": "Marketing",
                    "start_year": None,
                    "end_year": "2016",
                    "year": "2016",
                    "gpa": None,
                    "honors": None,
                }
            ]

        return []

    monkeypatch.setattr(profile_queries, "run_query", fake_run_query)

    result = await profile_queries.get_full_profile("legacy-person")

    assert result["roles"][0]["title"] == "Product Manager"
    assert result["roles"][0]["company"] == "HealthLoop"
    assert result["skills"][0]["name"] == "Roadmap Planning"
    assert result["education"][0]["institution"] == "Delhi University"
    assert result["achievements"][0]["metric"] == "24%"
    assert result["additional_evidence"] == []

    joined_queries = "\n".join(queries)
    assert "rp['title']" in joined_queries
    assert "rp['company']" in joined_queries
    assert "sp['display_name']" in joined_queries
    assert "HAS_EDUCATION" in joined_queries
    assert "HAS_ACHIEVEMENT" in joined_queries


@pytest.mark.asyncio
async def test_career_narrative_still_handles_legacy_profile_shape(monkeypatch):
    async def fake_get_full_profile(person_id: str):
        return {
            "person_id": person_id,
            "roles": [
                {
                    "id": "legacy-role-1",
                    "title": "Product Manager",
                    "company": "HealthLoop",
                    "is_current": True,
                }
            ],
            "skills": [
                {
                    "id": "legacy-skill-1",
                    "name": "Roadmap Planning",
                    "display_name": "Roadmap Planning",
                }
            ],
            "education": [],
            "achievements": [
                {
                    "description": "Improved activation",
                    "metric": "24%",
                    "impact": "User growth",
                }
            ],
            "certifications": [],
            "goals": [],
            "motivators": [],
            "work_style": [],
            "constraints": [],
            "hidden_strengths": [],
            "defining_stories": [],
            "platforms": [],
            "proof_of_work": [],
            "summary": {
                "current_role": {
                    "title": "Product Manager",
                    "company": "HealthLoop",
                    "is_current": True,
                },
                "top_skills": ["Roadmap Planning"],
            },
        }

    monkeypatch.setattr(profile_queries, "get_full_profile", fake_get_full_profile)

    narrative = await profile_queries.get_career_narrative("legacy-person")

    assert "Product Manager at HealthLoop" in narrative
    assert "Skills: Roadmap Planning" in narrative
    assert "Improved activation (24%)" in narrative


def test_role_linked_achievements_with_same_claim_remain_role_distinct():
    role_rows = [
        {
            "description": "Improved API latency by 38%.",
            "metric_type": "percentage",
            "metric_value": 38,
            "metric_unit": "%",
            "metric": "38%",
            "role_id": "role-1",
            "role_title": "Senior Backend Engineer",
        },
        {
            "description": "Improved API latency by 38%.",
            "metric_type": "percentage",
            "metric_value": 38,
            "metric_unit": "%",
            "metric": "38%",
            "role_id": "role-2",
            "role_title": "Platform Engineer",
        },
    ]

    merged = profile_queries._merge_achievement_rows(role_rows, [])

    assert len(merged) == 2
    assert {row["role_id"] for row in merged} == {"role-1", "role-2"}


@pytest.mark.asyncio
async def test_full_profile_reads_additional_evidence_without_losing_json(monkeypatch):
    async def fake_run_query(query: str, params: dict):
        if "HAS_ADDITIONAL_EVIDENCE" in query:
            return [
                {
                    "id": "additional-1",
                    "category": "skill",
                    "reason": "low_canonical_confidence",
                    "source": "resume_pipeline",
                    "text": "COBOL++",
                    "data_json": '{"skill_raw": "COBOL++", "canonical_confidence": 0.42}',
                    "created_at": "2026-07-08T12:00:00Z",
                }
            ]
        return []

    monkeypatch.setattr(profile_queries, "run_query", fake_run_query)

    result = await profile_queries.get_full_profile("person-with-additional")

    assert result["additional_evidence"] == [
        {
            "id": "additional-1",
            "category": "skill",
            "reason": "low_canonical_confidence",
            "source": "resume_pipeline",
            "text": "COBOL++",
            "created_at": "2026-07-08T12:00:00Z",
            "data": {"skill_raw": "COBOL++", "canonical_confidence": 0.42},
        }
    ]
