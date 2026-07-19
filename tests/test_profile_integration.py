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

    suffix = uuid.uuid4().hex
    node_ids = {
        "person_id": f"live-profile-reader-{suffix}",
        "employer_id": f"emp-live-fingrid-{suffix}",
        "role_id": f"role-live-{suffix}",
        "role_achievement_id": f"role-achievement-live-{suffix}",
        "legacy_achievement_id": f"legacy-achievement-live-{suffix}",
        "skill_id": f"skill-live-fastapi-{suffix}",
        "degree_id": f"degree-live-{suffix}",
        "institution_id": f"inst-live-nit-{suffix}",
        "education_id": f"education-live-{suffix}",
        "certification_id": f"certification-live-{suffix}",
    }
    person_id = node_ids["person_id"]

    async def cleanup() -> None:
        await run_write(
            """
            MATCH (n)
            WHERE n.person_id = $person_id
               OR (n:Person AND n.id = $person_id)
               OR (n:Employer AND n.canonical_id = $employer_id)
               OR (n:Role AND n.id = $role_id)
               OR (n:Achievement AND n.id IN [
                    $role_achievement_id, $legacy_achievement_id
                  ])
               OR (n:Skill AND n.canonical_id = $skill_id)
               OR (n:Degree AND n.id = $degree_id)
               OR (n:Institution AND n.canonical_id = $institution_id)
               OR (n:Education AND n.id = $education_id)
               OR (n:Certification AND n.id = $certification_id)
            DETACH DELETE n
            """,
            node_ids,
        )

    try:
        try:
            await run_query("RETURN 1 AS ok")
        except Exception as exc:
            pytest.skip(f"Neo4j is not reachable: {exc}")

        await cleanup()
        await run_write(
            """
            CREATE (p:Person {id: $person_id})
            CREATE (e:Employer {canonical_id: $employer_id, name_canonical: 'FinGrid'})
            CREATE (r:Role {
              id: $role_id,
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
              id: $role_achievement_id,
              description: 'Improved API latency by 38%.',
              metric_type: 'percentage',
              metric_value: 38,
              metric_unit: '%',
              impact: 'Improved API latency'
            })
            CREATE (r)-[:HAS_ACHIEVEMENT]->(roleAchievement)
            CREATE (legacyAchievement:Achievement {
              id: $legacy_achievement_id,
              description: 'Improved API latency by 38%.',
              metric: '38 %',
              confidence: 0.95,
              verification_status: 'verified'
            })
            CREATE (p)-[:HAS_ACHIEVEMENT]->(legacyAchievement)
            CREATE (s:Skill {canonical_id: $skill_id, name: 'FastAPI'})
            CREATE (p)-[:HAS_SKILL {
              confidence: 0.91,
              source: 'resume',
              proficiency: 0.82,
              years_of_use: 4,
              is_primary: true
            }]->(s)
            CREATE (d:Degree {
              id: $degree_id,
              degree_type: 'bachelor',
              field: 'Computer Science',
              start_year: 2013,
              end_year: 2017,
              honors: 'Distinction'
            })
            CREATE (i:Institution {
              canonical_id: $institution_id,
              name: 'National Institute of Technology'
            })
            CREATE (p)-[:EARNED_DEGREE]->(d)
            CREATE (d)-[:FROM_INSTITUTION]->(i)
            CREATE (ed:Education {
              id: $education_id,
              institution: 'National Institute of Technology',
              degree: 'B.Tech',
              field: 'Computer Science',
              graduation_year: 2017,
              gpa: 8.4
            })
            CREATE (p)-[:HAS_EDUCATION]->(ed)
            CREATE (c:Certification {
              id: $certification_id,
              name: 'AWS Certified Solutions Architect',
              issuer: 'Amazon Web Services'
            })
            CREATE (p)-[:HAS_CERTIFICATION {year: 2022}]->(c)
            CREATE (g:Goal {
              person_id: $person_id,
              target_role: 'Staff Platform Engineer',
              target_timeline_months: 18,
              target_industries: ['Climate Tech'],
              target_companies: ['GreenGrid'],
              target_locations: ['Pune'],
              confidence: 0.91,
              source: 'discovery_chat'
            })
            CREATE (p)-[:HAS_GOAL]->(g)
            CREATE (m:Motivator {
              person_id: $person_id,
              primary_drivers: ['meaningful impact', 'technical mastery'],
              drains: ['bureaucracy'],
              growth_vs_stability: 'growth',
              confidence: 0.88,
              source: 'discovery_chat'
            })
            CREATE (p)-[:HAS_MOTIVATOR]->(m)
            CREATE (ws:WorkStyle {
              person_id: $person_id,
              collaboration: 'small_team',
              structure: 'high_structure',
              pace: 'fast',
              remote_preference: 'hybrid',
              confidence: 0.86,
              source: 'discovery_chat'
            })
            CREATE (p)-[:HAS_WORK_STYLE]->(ws)
            CREATE (constraint:Constraint {
              person_id: $person_id,
              locations: ['Pune'],
              open_to_relocation: false,
              notice_period_days: 60,
              industry_exclusions: ['Gambling'],
              confidence: 0.9,
              source: 'discovery_chat'
            })
            CREATE (p)-[:HAS_CONSTRAINT]->(constraint)
            """,
            node_ids,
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
        assert profile["goals"][0]["target_role"] == "Staff Platform Engineer"
        assert profile["goals"][0]["target_companies"] == ["GreenGrid"]
        assert profile["motivators"][0]["primary_drivers"] == [
            "meaningful impact",
            "technical mastery",
        ]
        assert profile["work_style"][0]["collaboration"] == "small_team"
        assert profile["constraints"][0]["notice_period_days"] == 60
        assert "Senior Backend Engineer at FinGrid" in narrative
        assert "Improved API latency by 38%" in narrative
        assert "AWS Certified Solutions Architect by Amazon Web Services" in narrative
        assert "Staff Platform Engineer" in narrative
        assert "Climate Tech" in narrative
        assert "meaningful impact" in narrative
        assert "small_team" in narrative
        assert "Gambling" in narrative
        assert correlation["passed"] is True
        assert correlation["coverage"] == 100
    finally:
        try:
            await cleanup()
        finally:
            await close_driver()


@pytest.mark.asyncio
async def test_live_resume_snapshot_replacement_rolls_back_and_prunes_duplicates():
    _require_live_neo4j()

    from career_dna_service.graph.neo4j_client import (
        close_driver,
        run_query,
        run_write,
        run_write_batch,
    )
    from career_dna_service.graph.queries.profile import get_full_profile
    from career_dna_service.ingestion.resume_pipeline import (
        _resume_graph_prune_statements,
        _stable_id,
    )

    suffix = uuid.uuid4().hex
    person_id = f"live-resume-snapshot-{suffix}"
    old_fingerprint = f"old-{suffix}"
    new_fingerprint = f"new-{suffix}"
    legacy_role_id = str(uuid.uuid4())
    legacy_achievement_id = str(uuid.uuid4())
    legacy_degree_id = str(uuid.uuid4())
    legacy_certification_name = f"Legacy Certification {suffix}"
    role_query = """
        MERGE (p:Person {id: $person_id})
        MERGE (r:Role {id: $role_id})
        SET r.title_canonical = $title,
            r.title_raw = $title,
            r.is_current = true,
            r.source = 'resume',
            r.resume_fingerprint = $resume_fingerprint
        MERGE (p)-[held:HELD_ROLE]->(r)
        SET held.sequence = 1,
            held.source = 'resume',
            held.resume_fingerprint = $resume_fingerprint
    """
    pointer_query = """
        MATCH (p:Person {id: $person_id})
        SET p.current_resume_fingerprint = $resume_fingerprint
    """
    old_params = {
        "person_id": person_id,
        "role_id": f"role-current-{suffix}",
        "title": "Historical Platform Engineer",
        "resume_fingerprint": old_fingerprint,
    }
    old_extra_params = {
        "person_id": person_id,
        "role_id": f"role-stale-{suffix}",
        "title": "Historical Software Engineer",
        "resume_fingerprint": old_fingerprint,
    }
    new_params = {
        "person_id": person_id,
        "role_id": old_params["role_id"],
        "title": "Current Staff Engineer",
        "resume_fingerprint": new_fingerprint,
    }
    legacy_params = {
        "person_id": person_id,
        "role_id": legacy_role_id,
        "achievement_id": legacy_achievement_id,
        "degree_id": legacy_degree_id,
        "certification_name": legacy_certification_name,
    }
    legacy_query = """
        MERGE (p:Person {id: $person_id})
        CREATE (role:Role {
          id: $role_id,
          title_raw: 'Markerless Legacy Engineer',
          title_canonical: 'Markerless Legacy Engineer',
          schema_version: 1
        })
        MERGE (p)-[:HELD_ROLE {sequence: 3}]->(role)
        CREATE (achievement:Achievement {
          id: $achievement_id,
          description: 'Markerless legacy achievement',
          schema_version: 1
        })
        MERGE (role)-[:HAS_ACHIEVEMENT]->(achievement)
        CREATE (degree:Degree {
          id: $degree_id,
          degree_type: 'master',
          field: 'Legacy Systems',
          schema_version: 1
        })
        MERGE (p)-[:EARNED_DEGREE]->(degree)
        MERGE (certification:Certification {
          name: $certification_name,
          issuer: 'Legacy Issuer'
        })
        SET certification.schema_version = 1
        MERGE (p)-[:HAS_CERTIFICATION {year: 2020}]->(certification)
    """

    async def cleanup() -> None:
        await run_write(
            """
            MATCH (p:Person {id: $person_id})
            OPTIONAL MATCH (p)-[:HELD_ROLE]->(r:Role)
            OPTIONAL MATCH (p)-[:EARNED_DEGREE|HAS_EDUCATION]->(d:Degree)
            WITH p, collect(DISTINCT r) + collect(DISTINCT d) AS owned
            FOREACH (node IN owned | DETACH DELETE node)
            DETACH DELETE p
            """,
            {"person_id": person_id},
        )
        await run_write(
            """
            MATCH (node)
            WHERE node.id IN [$achievement_id, $degree_id, $role_id]
               OR (node:Certification AND node.name = $certification_name)
            DETACH DELETE node
            """,
            legacy_params,
        )

    try:
        try:
            await run_query("RETURN 1 AS ok")
        except Exception as exc:
            pytest.skip(f"Neo4j is not reachable: {exc}")

        await cleanup()
        await run_write_batch([
            (role_query, old_params),
            (role_query, old_extra_params),
            (legacy_query, legacy_params),
            (pointer_query, old_params),
        ])

        with pytest.raises(Exception):
            await run_write_batch([
                (role_query, new_params),
                ("MATCH (", {}),
                (pointer_query, new_params),
            ])

        rolled_back_rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})
            OPTIONAL MATCH (p)-[:HELD_ROLE]->(r:Role)
            RETURN p.current_resume_fingerprint AS current,
                   collect(r.resume_fingerprint) AS fingerprints
            """,
            {"person_id": person_id},
        )
        rolled_back_profile = await get_full_profile(person_id)

        assert rolled_back_rows[0]["current"] == old_fingerprint
        assert sorted(rolled_back_rows[0]["fingerprints"]) == [
            old_fingerprint,
            old_fingerprint,
        ]
        assert {role["title"] for role in rolled_back_profile["roles"]} == {
            "Historical Platform Engineer",
            "Historical Software Engineer",
        }

        replacement_batch = [
            (role_query, new_params),
            (pointer_query, new_params),
            *_resume_graph_prune_statements(
                person_id=person_id,
                resume_fingerprint=new_fingerprint,
                source_id=_stable_id("resume-source", person_id),
            ),
        ]
        await run_write_batch(replacement_batch)
        await run_write_batch(replacement_batch)

        committed_rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})-[:HELD_ROLE]->(r:Role)
            RETURN p.current_resume_fingerprint AS current,
                   collect(r.resume_fingerprint) AS fingerprints
            """,
            {"person_id": person_id},
        )
        committed_profile = await get_full_profile(person_id)

        assert committed_rows[0]["current"] == new_fingerprint
        assert committed_rows[0]["fingerprints"] == [new_fingerprint]
        assert [role["title"] for role in committed_profile["roles"]] == [
            "Current Staff Engineer"
        ]
        legacy_rows = await run_query(
            """
            MATCH (p:Person {id: $person_id})
            OPTIONAL MATCH (legacy_role:Role {id: $role_id})
            OPTIONAL MATCH (legacy_achievement:Achievement {id: $achievement_id})
            OPTIONAL MATCH (legacy_degree:Degree {id: $degree_id})
            OPTIONAL MATCH (p)-[legacy_cert:HAS_CERTIFICATION]
                  ->(:Certification {name: $certification_name})
            RETURN count(legacy_role) AS roles,
                   count(legacy_achievement) AS achievements,
                   count(legacy_degree) AS degrees,
                   count(legacy_cert) AS certifications
            """,
            legacy_params,
        )
        assert legacy_rows == [{
            "roles": 0,
            "achievements": 0,
            "degrees": 0,
            "certifications": 0,
        }]
    finally:
        try:
            await cleanup()
        finally:
            await close_driver()


@pytest.mark.asyncio
async def test_live_markerless_v1_certification_only_migrates_per_owner():
    _require_live_neo4j()

    from career_dna_service.graph.neo4j_client import (
        close_driver,
        run_query,
        run_write,
        run_write_batch,
    )
    from career_dna_service.ingestion.resume_pipeline import (
        _resume_graph_prune_statements,
        _stable_id,
    )

    suffix = uuid.uuid4().hex
    first_person = f"legacy-cert-first-{suffix}"
    second_person = f"legacy-cert-second-{suffix}"
    certification_name = f"Legacy Certification Only {suffix}"

    async def cleanup() -> None:
        await run_write(
            """
            MATCH (node)
            WHERE node.id IN [$first_person, $second_person]
               OR (node:Certification AND node.name = $certification_name)
            DETACH DELETE node
            """,
            {
                "first_person": first_person,
                "second_person": second_person,
                "certification_name": certification_name,
            },
        )

    try:
        await cleanup()
        await run_write(
            """
            MERGE (first:Person {id: $first_person})
            MERGE (second:Person {id: $second_person})
            MERGE (certification:Certification {
              name: $certification_name,
              issuer: 'Legacy Issuer'
            })
            SET certification.schema_version = 1
            MERGE (first)-[:HAS_CERTIFICATION {year: 2020}]->(certification)
            MERGE (second)-[:HAS_CERTIFICATION {year: 2021}]->(certification)
            """,
            {
                "first_person": first_person,
                "second_person": second_person,
                "certification_name": certification_name,
            },
        )

        await run_write_batch(_resume_graph_prune_statements(
            person_id=first_person,
            resume_fingerprint=f"current-first-{suffix}",
            source_id=_stable_id("resume-source", first_person),
        ))
        shared_rows = await run_query(
            """
            MATCH (certification:Certification {name: $certification_name})
            OPTIONAL MATCH (first:Person {id: $first_person})
                  -[first_rel:HAS_CERTIFICATION]->(certification)
            OPTIONAL MATCH (second:Person {id: $second_person})
                  -[second_rel:HAS_CERTIFICATION]->(certification)
            RETURN count(DISTINCT certification) AS certifications,
                   count(DISTINCT first_rel) AS first_relationships,
                   count(DISTINCT second_rel) AS second_relationships
            """,
            {
                "first_person": first_person,
                "second_person": second_person,
                "certification_name": certification_name,
            },
        )
        assert shared_rows == [{
            "certifications": 1,
            "first_relationships": 0,
            "second_relationships": 1,
        }]

        await run_write_batch(_resume_graph_prune_statements(
            person_id=second_person,
            resume_fingerprint=f"current-second-{suffix}",
            source_id=_stable_id("resume-source", second_person),
        ))
        deleted_rows = await run_query(
            """
            MATCH (certification:Certification {name: $certification_name})
            RETURN count(certification) AS certifications
            """,
            {"certification_name": certification_name},
        )
        assert deleted_rows == [{"certifications": 0}]
    finally:
        try:
            await cleanup()
        finally:
            await close_driver()


@pytest.mark.asyncio
async def test_compact_profile_endpoint_excludes_legacy_resume_facts(monkeypatch):
    _require_live_neo4j()

    from career_dna_service import cache
    from career_dna_service.graph.neo4j_client import close_driver, run_write
    from career_dna_service.main import get_career_dna_profile

    suffix = uuid.uuid4().hex
    person_id = f"compact-profile-{suffix}"
    current_fingerprint = f"current-{suffix}"
    current_role_id = f"current-role-{suffix}"
    legacy_role_id = f"legacy-role-{suffix}"
    discovery_role_id = f"discovery-role-{suffix}"
    current_skill_id = f"skill:current-{suffix}"
    legacy_skill_id = f"skill:legacy-{suffix}"
    user_skill_id = f"skill:user-{suffix}"

    async def no_cache(*args, **kwargs):
        return None

    monkeypatch.setattr(cache, "get_career_dna", no_cache)
    monkeypatch.setattr(cache, "set_career_dna", no_cache)

    try:
        await run_write(
            """
            MERGE (p:Person {id: $person_id})
            SET p.current_resume_fingerprint = $current_fingerprint
            MERGE (current_role:Role {id: $current_role_id})
            SET current_role.title_canonical = 'Current Platform Engineer',
                current_role.resume_fingerprint = $current_fingerprint
            MERGE (p)-[current_held:HELD_ROLE]->(current_role)
            SET current_held.sequence = 1,
                current_held.resume_fingerprint = $current_fingerprint
            MERGE (legacy_role:Role {id: $legacy_role_id})
            SET legacy_role.title_canonical = 'Legacy Engineer'
            MERGE (p)-[legacy_held:HELD_ROLE]->(legacy_role)
            SET legacy_held.sequence = 0
            MERGE (discovery_role:Role {id: $discovery_role_id})
            SET discovery_role.title_canonical = 'Discovery Role',
                discovery_role.source = 'discovery'
            MERGE (p)-[discovery_held:HELD_ROLE]->(discovery_role)
            SET discovery_held.sequence = 2, discovery_held.source = 'discovery'
            MERGE (current_skill:Skill {canonical_id: $current_skill_id})
            SET current_skill.name = 'Current Skill'
            MERGE (p)-[current_has:HAS_SKILL {resume_fingerprint: $current_fingerprint}]
                  ->(current_skill)
            MERGE (legacy_skill:Skill {canonical_id: $legacy_skill_id})
            SET legacy_skill.name = 'Legacy Skill'
            MERGE (p)-[:HAS_SKILL]->(legacy_skill)
            MERGE (user_skill:Skill {canonical_id: $user_skill_id})
            SET user_skill.name = 'User Skill'
            MERGE (p)-[user_has:HAS_SKILL]->(user_skill)
            SET user_has.source = 'user_confirmed'
            """,
            {
                "person_id": person_id,
                "current_fingerprint": current_fingerprint,
                "current_role_id": current_role_id,
                "legacy_role_id": legacy_role_id,
                "discovery_role_id": discovery_role_id,
                "current_skill_id": current_skill_id,
                "legacy_skill_id": legacy_skill_id,
                "user_skill_id": user_skill_id,
            },
        )

        result = await get_career_dna_profile(person_id)

        assert [role["title"] for role in result["roles"]] == [
            "Current Platform Engineer",
            "Discovery Role",
        ]
        assert {skill["name"] for skill in result["skills"]} == {
            "Current Skill",
            "User Skill",
        }
    finally:
        try:
            await run_write(
                """
                MATCH (p:Person {id: $person_id})
                OPTIONAL MATCH (p)-[:HELD_ROLE]->(role:Role)
                OPTIONAL MATCH (p)-[:HAS_SKILL]->(skill:Skill)
                WITH p, collect(DISTINCT role) + collect(DISTINCT skill) AS owned
                FOREACH (node IN owned | DETACH DELETE node)
                DETACH DELETE p
                """,
                {"person_id": person_id},
            )
        finally:
            await close_driver()
