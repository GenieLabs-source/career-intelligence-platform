from __future__ import annotations

import json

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
                    "employer_raw": "FinGrid Pvt. Ltd.",
                    "employer_canonical": "FinGrid",
                    "seniority": "senior",
                    "function": "engineering",
                    "start_date": "2021-01-01",
                    "end_date": None,
                    "start_date_raw": "2021",
                    "end_date_raw": "present",
                    "is_current": True,
                    "employment_type": "full_time",
                    "location_raw": "Bengaluru, India",
                    "title_confidence": 0.96,
                    "employer_confidence": 0.93,
                    "source": "resume",
                    "resume_fingerprint": "resume-fingerprint",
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
                    "skill_raw": "Fast API",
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
    assert result["roles"][0]["employer_raw"] == "FinGrid Pvt. Ltd."
    assert result["roles"][0]["employer_canonical"] == "FinGrid"
    assert result["roles"][0]["end_date_raw"] == "present"
    assert result["roles"][0]["location_raw"] == "Bengaluru, India"
    assert result["roles"][0]["title_confidence"] == 0.96
    assert result["roles"][0]["employer_confidence"] == 0.93
    assert result["roles"][0]["source"] == "resume"

    assert result["skills"][0]["name"] == "FastAPI"
    assert result["skills"][0]["display_name"] == "FastAPI"
    assert result["skills"][0]["skill_raw"] == "Fast API"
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
    assert "'HAS_PROOF', 'HAS_PROOF_OF_WORK'" in joined_queries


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
    assert "WITH e, properties(e) AS ep" in joined_queries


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


_GROUNDED_DISCOVERY_PROVENANCE = {
    "assertion_status": "grounded_ai_extracted",
    "source_interaction_ids": ["accepted-interaction-1"],
    "evidence_json": (
        '{"field":{"quote":"direct evidence",'
        '"source_interaction_id":"accepted-interaction-1"}}'
    ),
}


@pytest.fixture
def discovery_schema_graph(monkeypatch):
    queries: list[str] = []

    async def fake_run_query(query: str, params: dict):
        queries.append(query)

        if "HAS_GOAL" in query:
            return [
                {
                    "description": None,
                    "target_role": "Staff Platform Engineer",
                    "timeline_years": None,
                    "target_timeline_months": 18,
                    "target_industries": ["Climate Tech"],
                    "target_companies": ["Climate Works"],
                    "target_locations": ["Pune"],
                    "salary_floor_inr": 5_000_000,
                    "salary_floor_usd": 65_000,
                    "priority": None,
                    "source": "discovery_chat",
                    "session_id": "discovery-session",
                    **_GROUNDED_DISCOVERY_PROVENANCE,
                    "confidence": 0.91,
                }
            ]

        # Discovery writes HAS_MOTIVATOR; retaining this condition makes the
        # fixture fail if the reader supports only the legacy MOTIVATED_BY edge.
        if "HAS_MOTIVATOR" in query:
            return [
                {
                    "type": None,
                    "description": None,
                    "strength": None,
                    "primary_drivers": ["meaningful impact", "technical mastery"],
                    "drains": ["bureaucracy"],
                    "mission_driven": True,
                    "growth_vs_stability": "growth",
                    "source": "discovery_chat",
                    "session_id": "discovery-session",
                    **_GROUNDED_DISCOVERY_PROVENANCE,
                    "confidence": 0.91,
                }
            ]

        if "HAS_WORK_STYLE" in query:
            return [
                {
                    "dimension": None,
                    "value": None,
                    "description": None,
                    "collaboration": "small_team",
                    "structure": "high_structure",
                    "pace": "fast",
                    "leadership_appetite": "manager",
                    "work_setups": ["remote", "hybrid"],
                    "remote_preference": "hybrid",
                    "risk_tolerance": "high",
                    "source": "discovery_chat",
                    "session_id": "discovery-session",
                    **_GROUNDED_DISCOVERY_PROVENANCE,
                    "confidence": 0.91,
                }
            ]

        if "HAS_CONSTRAINT" in query:
            return [
                {
                    "type": None,
                    "description": None,
                    "is_hard": None,
                    "location_locked": True,
                    "locations": ["Pune"],
                    "open_to_relocation": False,
                    "notice_period_days": 60,
                    "industry_exclusions": ["Gambling"],
                    "source": "discovery_chat",
                    "session_id": "discovery-session",
                    **_GROUNDED_DISCOVERY_PROVENANCE,
                    "confidence": 0.91,
                }
            ]

        if "HAS_HIDDEN_STRENGTH" in query:
            return [{
                "description": "Systems thinking",
                "evidence": None,
                "source": "discovery_chat",
                "session_id": "discovery-session",
                **_GROUNDED_DISCOVERY_PROVENANCE,
                "confidence": 0.91,
            }]

        if "HAS_DEFINING_STORY" in query:
            return [{
                "story": "Led a difficult migration.",
                "lesson": None,
                "era": None,
                "source": "discovery_chat",
                "session_id": "discovery-session",
                **_GROUNDED_DISCOVERY_PROVENANCE,
                "confidence": 0.91,
            }]

        if "HAS_PROOF" in query:
            return [
                {
                    "platform": "github",
                    "title": f"Proof {index}",
                    "url": f"https://example.test/proof/{index}",
                    "description": f"Evidence item {index}",
                    "stars": 30 - index,
                    "language": "Python",
                    "confidence": 0.9,
                    "verified": True,
                }
                for index in range(25)
            ]

        return []

    monkeypatch.setattr(profile_queries, "run_query", fake_run_query)
    return queries


@pytest.mark.asyncio
async def test_full_profile_reads_discovery_aggregate_schema(discovery_schema_graph):
    result = await profile_queries.get_full_profile("discovery-person")

    assert result["goals"] == [
        {
            "description": None,
            "target_role": "Staff Platform Engineer",
            "timeline_years": None,
            "target_timeline_months": 18,
            "target_industries": ["Climate Tech"],
            "target_companies": ["Climate Works"],
            "target_locations": ["Pune"],
            "salary_floor_inr": 5_000_000,
            "salary_floor_usd": 65_000,
            "priority": None,
            "source": "discovery_chat",
            "session_id": "discovery-session",
            **_GROUNDED_DISCOVERY_PROVENANCE,
            "confidence": 0.91,
        }
    ]
    assert result["motivators"] == [
        {
            "type": None,
            "description": None,
            "strength": None,
            "primary_drivers": ["meaningful impact", "technical mastery"],
            "drains": ["bureaucracy"],
            "mission_driven": True,
            "growth_vs_stability": "growth",
            "source": "discovery_chat",
            "session_id": "discovery-session",
            **_GROUNDED_DISCOVERY_PROVENANCE,
            "confidence": 0.91,
        }
    ]
    assert result["work_style"] == [
        {
            "dimension": None,
            "value": None,
            "description": None,
            "collaboration": "small_team",
            "structure": "high_structure",
            "pace": "fast",
            "leadership_appetite": "manager",
            "work_setups": ["remote", "hybrid"],
            "remote_preference": "hybrid",
            "risk_tolerance": "high",
            "source": "discovery_chat",
            "session_id": "discovery-session",
            **_GROUNDED_DISCOVERY_PROVENANCE,
            "confidence": 0.91,
        }
    ]
    assert result["constraints"] == [
        {
            "type": None,
            "description": None,
            "is_hard": None,
            "location_locked": True,
            "locations": ["Pune"],
            "open_to_relocation": False,
            "notice_period_days": 60,
            "industry_exclusions": ["Gambling"],
            "source": "discovery_chat",
            "session_id": "discovery-session",
            **_GROUNDED_DISCOVERY_PROVENANCE,
            "confidence": 0.91,
        }
    ]
    assert result["hidden_strengths"] == [{
        "description": "Systems thinking",
        "evidence": None,
        "source": "discovery_chat",
        "session_id": "discovery-session",
        **_GROUNDED_DISCOVERY_PROVENANCE,
        "confidence": 0.91,
    }]
    assert result["defining_stories"] == [{
        "story": "Led a difficult migration.",
        "lesson": None,
        "era": None,
        "source": "discovery_chat",
        "session_id": "discovery-session",
        **_GROUNDED_DISCOVERY_PROVENANCE,
        "confidence": 0.91,
    }]
    assert len(result["proof_of_work"]) == 25

    joined_queries = "\n".join(discovery_schema_graph)
    assert "HAS_MOTIVATOR" in joined_queries
    assert "MOTIVATED_BY" in joined_queries
    assert joined_queries.count(
        "['assertion_status'] = 'grounded_ai_extracted'"
    ) >= 6
    assert joined_queries.count("['source_interaction_ids']") >= 12
    assert joined_queries.count("['evidence_json']") >= 12
    # Cypher has no `NOT IN`; it spells this `NOT <expr> IN [...]`. The earlier
    # form pinned here parsed as SQL and made Neo4j reject the whole profile
    # read with a SyntaxError in production. The exclusion itself is the point:
    # private discovery answers must not reach the profile response.
    assert (
        "NOT coalesce(ap['source'], '') IN "
        "['discovery_chat', 'discovery_onboarding']"
    ) in joined_queries
    assert "LIMIT 20" not in joined_queries


@pytest.mark.asyncio
async def test_career_narrative_represents_discovery_aggregate_schema(
    discovery_schema_graph,
):
    narrative = await profile_queries.get_career_narrative("discovery-person")
    normalized = narrative.lower().replace("_", " ")

    assert "goal: staff platform engineer in 18 months" in normalized
    assert "climate tech" in normalized
    assert "climate works" in normalized
    assert "pune" in normalized
    assert "meaningful impact" in normalized
    assert "technical mastery" in normalized
    assert "bureaucracy" in normalized
    assert "growth" in normalized
    assert "work style:" in normalized
    assert "small team" in normalized
    assert "high structure" in normalized
    assert "fast" in normalized
    assert "manager" in normalized
    assert "hybrid" in normalized
    assert "high" in normalized
    assert "constraints:" in normalized
    assert "60" in normalized
    assert "gambling" in normalized


@pytest.mark.asyncio
async def test_career_narrative_has_no_category_or_top_n_data_loss(monkeypatch):
    roles = [
        {
            "id": f"role-{index}",
            "title_canonical": f"Role {index}",
            "employer": f"Employer {index}",
            "description": f"role-detail-{index}",
            "is_current": index == 0,
        }
        for index in range(7)
    ]
    skills = [
        {"id": f"skill-{index}", "name": f"Skill {index}", "context_snippets": [f"skill-detail-{index}"]}
        for index in range(12)
    ]
    education = [
        {
            "institution": f"Institution {index}",
            "degree_type": "master",
            "field": f"Field {index}",
            "honors": f"education-detail-{index}",
        }
        for index in range(5)
    ]
    achievements = [
        {"description": f"Achievement {index}", "context": f"achievement-detail-{index}"}
        for index in range(6)
    ]
    certifications = [
        {"name": f"Certification {index}", "issuer": f"Issuer {index}"}
        for index in range(5)
    ]
    profile = {
        "person_id": "lossless-narrative-person",
        "roles": roles,
        "skills": skills,
        "education": education,
        "achievements": achievements,
        "certifications": certifications,
        "goals": [
            {"target_role": "Goal One"},
            {"target_role": "Goal Two", "target_companies": ["goal-detail-late"]},
        ],
        "motivators": [
            {"primary_drivers": ["impact"]},
            {"primary_drivers": ["motivator-detail-late"]},
        ],
        "work_style": [{"description": "work-style-detail-late"}],
        "constraints": [{"description": "constraint-detail-late"}],
        "hidden_strengths": [{"description": "hidden-strength-detail-late"}],
        "defining_stories": [{"story": "defining-story-detail-late"}],
        "platforms": [{"platform": "platform-detail-late"}],
        "proof_of_work": [{"title": "proof-detail-late"}],
        "additional_evidence": [{
            "category": "other",
            "reason": "miscellaneous",
            "text": "additional-text-detail-late",
            "data": {"custom": "additional-json-detail-late"},
        }],
        "summary": {
            "current_role": roles[0],
            "top_skills": [skill["name"] for skill in skills[:8]],
        },
    }

    async def fake_get_full_profile(person_id: str):
        assert person_id == "lossless-narrative-person"
        return profile

    monkeypatch.setattr(profile_queries, "get_full_profile", fake_get_full_profile)

    narrative = await profile_queries.get_career_narrative("lossless-narrative-person")

    for marker in (
        "role-detail-6",
        "skill-detail-11",
        "education-detail-4",
        "achievement-detail-5",
        "Certification 4",
        "goal-detail-late",
        "motivator-detail-late",
        "work-style-detail-late",
        "constraint-detail-late",
        "hidden-strength-detail-late",
        "defining-story-detail-late",
        "additional-text-detail-late",
        "additional-json-detail-late",
    ):
        assert marker in narrative

    structured = json.loads(narrative.split("Structured Career DNA: ", 1)[1])
    assert structured["roles"] == roles
    assert structured["skills"] == skills
    assert structured["education"] == education
    assert structured["achievements"] == achievements
    assert structured["certifications"] == certifications
    assert structured["additional_evidence"] == profile["additional_evidence"]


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


@pytest.mark.asyncio
async def test_full_profile_filters_historical_resume_fingerprints(monkeypatch):
    current_fingerprint = "resume-current"

    async def fake_run_query(query: str, params: dict):
        if "RETURN p.current_resume_fingerprint" in query:
            return [{"current_resume_fingerprint": current_fingerprint}]

        if "HELD_ROLE" in query and "HAS_ACHIEVEMENT" in query:
            return [
                {
                    "description": "Current achievement",
                    "resume_fingerprint": current_fingerprint,
                    "role_id": "role-current",
                },
                {
                    "description": "Historical achievement",
                    "resume_fingerprint": "resume-old",
                    "role_id": "role-old",
                },
            ]

        if "HELD_ROLE" in query and "Role" in query:
            return [
                {
                    "id": "role-current",
                    "title": "Current Role",
                    "is_current": True,
                    "resume_fingerprint": current_fingerprint,
                },
                {
                    "id": "role-old",
                    "title": "Historical Role",
                    "is_current": True,
                    "resume_fingerprint": "resume-old",
                },
            ]

        if "HAS_SKILL" in query:
            return [
                {
                    "id": "skill-current",
                    "name": "Current Skill",
                    "resume_fingerprint": current_fingerprint,
                },
                {
                    "id": "skill-old",
                    "name": "Historical Skill",
                    "resume_fingerprint": "resume-old",
                },
            ]

        if "EARNED_DEGREE" in query:
            return [
                {
                    "id": "degree-current",
                    "institution": "Current University",
                    "degree_type": "master",
                    "field": "Computer Science",
                    "year": "2024",
                    "resume_fingerprint": current_fingerprint,
                },
                {
                    "id": "degree-old",
                    "institution": "Historical University",
                    "degree_type": "bachelor",
                    "field": "Computer Science",
                    "year": "2020",
                    "resume_fingerprint": "resume-old",
                },
            ]

        if "HAS_CERTIFICATION" in query:
            return [
                {
                    "id": "cert-current",
                    "name": "Current Certification",
                    "resume_fingerprint": current_fingerprint,
                },
                {
                    "id": "cert-old",
                    "name": "Historical Certification",
                    "resume_fingerprint": "resume-old",
                },
            ]

        if "HAS_ADDITIONAL_EVIDENCE" in query:
            return [
                {
                    "id": "evidence-current",
                    "text": "Current evidence",
                    "data_json": "{}",
                    "resume_fingerprint": current_fingerprint,
                },
                {
                    "id": "evidence-old",
                    "text": "Historical evidence",
                    "data_json": "{}",
                    "resume_fingerprint": "resume-old",
                },
            ]

        return []

    monkeypatch.setattr(profile_queries, "run_query", fake_run_query)

    result = await profile_queries.get_full_profile("snapshot-person")

    assert result["current_resume_fingerprint"] == current_fingerprint
    assert [row["id"] for row in result["roles"]] == ["role-current"]
    assert [row["id"] for row in result["skills"]] == ["skill-current"]
    assert [row["id"] for row in result["education"]] == ["degree-current"]
    assert [row["description"] for row in result["achievements"]] == [
        "Current achievement"
    ]
    assert [row["id"] for row in result["certifications"]] == ["cert-current"]
    assert [row["id"] for row in result["additional_evidence"]] == [
        "evidence-current"
    ]


def test_current_resume_filter_excludes_fingerprintless_legacy_facts():
    current_fingerprint = "resume-current"
    rows = [
        {"id": "current", "resume_fingerprint": current_fingerprint},
        {"id": "historical", "resume_fingerprint": "resume-old"},
        {"id": "legacy", "resume_fingerprint": None},
        {
            "id": "discovery",
            "resume_fingerprint": None,
            "source": "discovery",
        },
    ]

    assert profile_queries._filter_current_resume_rows(
        rows, current_fingerprint
    ) == [
        {"id": "current", "resume_fingerprint": current_fingerprint},
        {
            "id": "discovery",
            "resume_fingerprint": None,
            "source": "discovery",
        },
    ]
    assert profile_queries._filter_current_resume_rows(rows, None) == rows


def test_education_dedupe_preserves_distinct_degree_types():
    rows = [
        {
            "id": "degree-bachelor",
            "institution": "Example University",
            "degree": "B.Tech",
            "degree_type": "bachelor",
            "field": "Computer Science",
            "year": "2020",
        },
        {
            "id": "degree-master",
            "institution": "Example University",
            "degree": "M.Tech",
            "degree_type": "master",
            "field": "Computer Science",
            "year": "2020",
        },
    ]

    merged = profile_queries._merge_education_rows(rows)

    assert [row["id"] for row in merged] == ["degree-bachelor", "degree-master"]
    assert {row["degree_type"] for row in merged} == {"bachelor", "master"}


# -- What the reads cost, and what the coach is asked to read ------------------


def test_the_profile_reads_are_issued_together():
    """Eighteen reads keyed on one person, none consuming another's result.

    In sequence that was eighteen Aura round trips for one page load, and the
    page was slow enough that it needed a spinner to explain itself.
    """
    import inspect
    from career_dna_service.graph.queries import profile

    source = inspect.getsource(profile.get_full_profile)

    assert "asyncio.gather" in source
    # The snapshot has to land first; everything after it goes at once.
    assert source.index("_active_person_snapshot") < source.index("asyncio.gather")
    assert "await run_query" not in source


@pytest.mark.asyncio
async def test_the_coach_gets_prose_and_the_agents_keep_the_dump(monkeypatch):
    """One narrative, two consumers that want opposite things.

    The structured dump is most of the text - on a real profile 26,000 of
    30,000 characters, ids and hashes and a phone number four times over - so a
    model asked to open by naming someone's current role was reading a few
    hundred tokens of story under several thousand of metadata.
    """
    from career_dna_service.graph.queries import profile as profile_module

    async def _profile(_person_id):
        return {
            "roles": [{"id": "r1", "title": "Staff Engineer", "is_current": True}],
            "skills": [{"name": "Python"}],
            "education": [], "achievements": [], "certifications": [],
            "goals": [], "motivators": [], "work_style": [], "constraints": [],
            "hidden_strengths": [], "defining_stories": [], "platforms": [],
            "proof_of_work": [], "additional_evidence": [],
            "summary": {"current_role": {"id": "r1", "title": "Staff Engineer"}},
        }

    monkeypatch.setattr(profile_module, "get_full_profile", _profile)

    lossless = await profile_module.get_career_narrative("p1")
    prose = await profile_module.get_career_narrative("p1", lossless=False)

    assert "Structured Career DNA" in lossless
    assert "Structured Career DNA" not in prose
    # The prose still carries the facts; it drops the second copy of them.
    assert "Staff Engineer" in prose
    assert "Python" in prose
    assert len(prose) < len(lossless)


# -- A project delivered in a role is not the role ------------------------------


def _role_row(**overrides):
    row = {
        "id": "role-x", "sequence": 9, "title": None, "title_canonical": None,
        "title_raw": None, "canonical": None, "company": "Applied AI Consulting",
        "employer": "Applied AI Consulting", "employer_raw": "Applied AI Consulting",
        "employer_canonical": "Applied AI Consulting", "seniority": None,
        "function": None, "start_date": "2020-01-01", "end_date": None,
        "start_date_raw": "2020-01", "end_date_raw": "present", "is_current": True,
        "employment_type": None, "entry_kind": "employment", "location_raw": None,
        "title_confidence": 0.9, "employer_confidence": 0.9, "source": "resume",
        "resume_fingerprint": "fp", "description": "",
    }
    row.update(overrides)
    return row


@pytest.fixture
def projects_first_graph(monkeypatch):
    """The graph answers in resume order, and this resume lists its PROJECTS
    section first - so the first row, and the first is_current row, is a
    project. Both of the old fallbacks named it as the person's job."""

    async def fake_run_query(query: str, params: dict):
        if "HELD_ROLE" in query and "Role" in query and "HAS_ACHIEVEMENT" not in query:
            return [
                _role_row(id="role-project", sequence=1, title="Scrum Master AI Agent",
                          entry_kind="project"),
                _role_row(id="role-job", sequence=2, title="Principal Engineer"),
                _role_row(id="role-old", sequence=3, title="Software Engineer",
                          company="Hitachi Vantara", employer="Hitachi Vantara",
                          is_current=False, start_date="2018-01-01",
                          end_date="2020-01-01", start_date_raw="2018",
                          end_date_raw="2020"),
            ]
        return []

    monkeypatch.setattr(profile_queries, "run_query", fake_run_query)


@pytest.mark.asyncio
async def test_the_current_role_is_a_position_not_a_project(projects_first_graph):
    result = await profile_queries.get_full_profile("person-1")

    assert result["summary"]["current_role"]["title"] == "Principal Engineer"
    # Every row is still there, labelled, for the readers that want it.
    assert [r["entry_kind"] for r in result["roles"]] == [
        "project", "employment", "employment",
    ]
    assert result["summary"]["total_roles"] == 2
    assert result["summary"]["total_positions"] == 2
    assert result["summary"]["total_projects"] == 1
    assert result["summary"]["total_work_entries"] == 3


@pytest.mark.asyncio
async def test_the_narrative_tells_an_agent_which_entries_were_jobs(projects_first_graph):
    narrative = await profile_queries.get_career_narrative("person-1", lossless=False)

    assert "Current: Principal Engineer at Applied AI Consulting" in narrative
    assert "Past: Software Engineer at Hitachi Vantara" in narrative
    assert "Projects and engagements: Scrum Master AI Agent at Applied AI Consulting" in (
        narrative
    )
    # Never counted among the jobs.
    assert "Past: Scrum Master" not in narrative


@pytest.mark.asyncio
async def test_a_profile_written_before_entry_kind_keeps_its_current_role(monkeypatch):
    """Nodes from before the field carry none; the query coalesces them to
    employment, and the reader must not require the key either."""

    async def fake_run_query(query: str, params: dict):
        if "HELD_ROLE" in query and "Role" in query and "HAS_ACHIEVEMENT" not in query:
            legacy = _role_row(id="role-legacy", sequence=1, title="Staff Engineer")
            del legacy["entry_kind"]
            return [legacy]
        return []

    monkeypatch.setattr(profile_queries, "run_query", fake_run_query)

    result = await profile_queries.get_full_profile("person-1")

    assert result["summary"]["current_role"]["title"] == "Staff Engineer"
