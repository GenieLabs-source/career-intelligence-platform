from __future__ import annotations

"""
Referral matching — user posts a job, Brain finds best-fit candidates from Career DNA graph.
"""

from ..neo4j_client import run_query


async def find_candidates_for_role(
    required_skills: list[str],
    seniority: str,
    location_pref: str | None,
    limit: int = 20,
) -> list[dict]:
    """
    Match candidates to a referred role using Career DNA graph.
    Returns ranked candidate list (anonymised — no PII).
    """
    candidates = await run_query("""
        MATCH (p:Person)-[hs:HAS_SKILL]->(s:Skill)
        WHERE s.canonical_id IN $skills OR s.display_name IN $skills
        WITH p, COUNT(DISTINCT s) AS skill_matches, SUM(hs.confidence) AS total_conf
        WHERE skill_matches >= 1
        MATCH (p)-[:HELD_ROLE]->(r:Role)
        WHERE r.seniority_band = $seniority OR $seniority = 'any'
        WITH p, skill_matches, total_conf,
             COLLECT(DISTINCT r.title)[0] AS latest_role,
             COLLECT(DISTINCT r.company)[0] AS latest_company
        RETURN p.id AS person_id,
               'Candidate #' + toString(id(p)) AS display_name,
               latest_role, latest_company,
               skill_matches, round(total_conf / skill_matches, 2) AS avg_confidence
        ORDER BY skill_matches DESC, avg_confidence DESC
        LIMIT $limit
    """, {
        "skills": required_skills,
        "seniority": seniority or "any",
        "limit": limit,
    })

    return [dict(r) for r in candidates]


async def record_referral(
    referrer_person_id: str,
    referred_person_id: str,
    job_title: str,
    company: str,
) -> dict:
    """Record a referral in the graph."""
    await run_query("""
        MATCH (referrer:Person {id: $ref_id})
        MATCH (referred:Person {id: $target_id})
        MERGE (referrer)-[r:REFERRED]->(referred)
        SET r.job_title = $job_title,
            r.company = $company,
            r.referred_at = datetime()
        RETURN r
    """, {
        "ref_id": referrer_person_id,
        "target_id": referred_person_id,
        "job_title": job_title,
        "company": company,
    })
    return {"status": "recorded", "referrer": referrer_person_id, "referred": referred_person_id}
