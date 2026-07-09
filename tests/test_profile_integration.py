from __future__ import annotations

import os
import uuid

import pytest

from career_dna_service.validation.cv_correlation import correlate_cv_to_career_dna


def _load_dotenv_defaults() -> None:
    env_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
    if not os.path.exists(env_path):
        return
    with open(env_path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


def _require_live_neo4j():
    if os.environ.get("RUN_NEO4J_INTEGRATION") != "1":
        pytest.skip("Set RUN_NEO4J_INTEGRATION=1 to run live Neo4j profile tests")
    _load_dotenv_defaults()
    missing = [key for key in ("NEO4J_URI", "NEO4J_USER", "NEO4J_PASSWORD") if not os.environ.get(key)]
    if missing:
        pytest.skip(f"Missing Neo4j environment variables: {', '.join(missing)}")


@pytest.mark.asyncio
async def test_full_profile_reader_against_live_neo4j_resume_and_legacy_shapes():
    _require_live_neo4j()

    from career_dna_service.graph.neo4j_client import close_driver, run_query, run_write
    from career_dna_service.graph.queries.profile import get_career_narrative, get_full_profile

    person_id = f"live-profile-reader-{uuid.uuid4().hex}"

    async def cleanup() -> None:
        await run_write(
            """
            OPTIONAL MATCH (p:Person {id: $pid})
            OPTIONAL MATCH (p)-[:HELD_ROLE]->(r:Role)
            OPTIONAL MATCH (r)-[:AT_EMPLOYER]->(e:Employer)
            OPTIONAL MATCH (r)-[:HAS_ACHIEVEMENT]->(ra:Achievement)
            OPTIONAL MATCH (p)-[:HAS_ACHIEVEMENT]->(pa:Achievement)
            OPTIONAL MATCH (p)-[:HAS_SKILL]->(s:Skill)
            OPTIONAL MATCH (p)-[:EARNED_DEGREE]->(d:Degree)
            OPTIONAL MATCH (d)-[:FROM_INSTITUTION]->(i:Institution)
            OPTIONAL MATCH (p)-[:HAS_EDUCATION]->(ed:Education)
            OPTIONAL MATCH (p)-[:HAS_CERTIFICATION]->(c:Certification)
            DETACH DELETE p, r, e, ra, pa, s, d, i, ed, c
            """,
            {"pid": person_id},
        )

    try:
        try:
            await run_query("RETURN 1 AS ok")
        except Exception as exc:
            pytest.skip(f"Neo4j is not reachable: {exc}")

        await cleanup()
        await run_write(
            """
            CREATE (p:Person {id: $pid})
            CREATE (e:Employer {canonical_id: 'emp-live-fingrid', name_canonical: 'FinGrid'})
            CREATE (r:Role {
              id: 'role-live-1',
              title_raw: 'Sr Backend Eng',
              title_canonical: 'Senior Backend Engineer',
              seniority_band: 'senior',
              function_canonical: 'engineering',
              start_date: date('2021-01-01'),
              is_current: true,
              description: 'Built FastAPI services.'
            })
            CREATE (p)-[:HELD_ROLE {sequence: 1}]->(r)
            CREATE (r)-[:AT_EMPLOYER]->(e)
            CREATE (roleAchievement:Achievement {
              description: 'Improved API latency by 38%.',
              metric_type: 'percentage',
              metric_value: 38,
              metric_unit: '%',
              impact: 'Improved API latency'
            })
            CREATE (r)-[:HAS_ACHIEVEMENT]->(roleAchievement)
            CREATE (legacyAchievement:Achievement {
              description: 'Improved API latency by 38%.',
              metric: '38 %',
              confidence: 0.95,
              verification_status: 'verified'
            })
            CREATE (p)-[:HAS_ACHIEVEMENT]->(legacyAchievement)
            CREATE (s:Skill {canonical_id: 'skill:fastapi', name: 'FastAPI'})
            CREATE (p)-[:HAS_SKILL {
              confidence: 0.91,
              source: 'resume',
              proficiency: 0.82,
              years_of_use: 4,
              is_primary: true
            }]->(s)
            CREATE (d:Degree {
              id: 'degree-live-1',
              degree_type: 'bachelor',
              field: 'Computer Science',
              start_year: 2013,
              end_year: 2017,
              honors: 'Distinction'
            })
            CREATE (i:Institution {
              canonical_id: 'inst-live-nit',
              name: 'National Institute of Technology'
            })
            CREATE (p)-[:EARNED_DEGREE]->(d)
            CREATE (d)-[:FROM_INSTITUTION]->(i)
            CREATE (ed:Education {
              institution: 'National Institute of Technology',
              degree: 'B.Tech',
              field: 'Computer Science',
              graduation_year: 2017,
              gpa: 8.4
            })
            CREATE (p)-[:HAS_EDUCATION]->(ed)
            CREATE (c:Certification {
              name: 'AWS Certified Solutions Architect',
              issuer: 'Amazon Web Services'
            })
            CREATE (p)-[:HAS_CERTIFICATION {year: 2022}]->(c)
            """,
            {"pid": person_id},
        )

        profile = await get_full_profile(person_id)
        narrative = await get_career_narrative(person_id)
        correlation = correlate_cv_to_career_dna(
            resume_text=(
                "Senior Backend Engineer at FinGrid. Built FastAPI services. "
                "Improved API latency by 38%. B.Tech in Computer Science from "
                "National Institute of Technology in 2017. AWS Certified Solutions "
                "Architect by Amazon Web Services in 2022."
            ),
            profile=profile,
            report_text=narrative,
            expected_facts={
                "roles": [{"title": "Senior Backend Engineer", "company": "FinGrid"}],
                "skills": ["FastAPI"],
                "achievements": [{"description_terms": ["Improved API latency"], "metric": "38%"}],
                "education": [{
                    "institution": "National Institute of Technology",
                    "degree": "B.Tech",
                    "field": "Computer Science",
                    "year": "2017",
                }],
                "certifications": [{
                    "name": "AWS Certified Solutions Architect",
                    "issuer": "Amazon Web Services",
                    "year": "2022",
                }],
                "unsupported_claims": ["Kubernetes", "people management"],
            },
        )

        assert profile["roles"][0]["title_canonical"] == "Senior Backend Engineer"
        assert profile["roles"][0]["company"] == "FinGrid"
        assert profile["skills"][0]["name"] == "FastAPI"

        assert len(profile["education"]) == 1
        assert profile["education"][0]["gpa"] == 8.4
        assert profile["education"][0]["honors"] == "Distinction"
        assert profile["education"][0]["degree_aliases"] == ["B.Tech"]

        assert len(profile["achievements"]) == 1
        achievement = profile["achievements"][0]
        assert achievement["metric_type"] == "percentage"
        assert achievement["metric_value"] == 38
        assert achievement["metric_unit"] == "%"
        assert achievement["metric"] == "38%"
        assert achievement["confidence"] == 0.95
        assert achievement["status"] == "verified"
        assert achievement["role_title"] == "Senior Backend Engineer"

        assert profile["certifications"][0]["name"] == "AWS Certified Solutions Architect"
        assert "Senior Backend Engineer at FinGrid" in narrative
        assert "Improved API latency by 38%" in narrative
        assert "AWS Certified Solutions Architect by Amazon Web Services" in narrative
        assert correlation["passed"] is True
        assert correlation["coverage"] == 100
    finally:
        try:
            await cleanup()
        finally:
            await close_driver()
