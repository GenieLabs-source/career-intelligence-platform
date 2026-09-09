from __future__ import annotations

"""
Referral matching — user posts a job, Brain finds best-fit candidates from Career DNA graph.
"""

from ..neo4j_client import run_query
from ...privacy.auth import erased_person_ids


async def find_candidates_for_role(
    required_skills: list[str],
    seniority: str,
    location_pref: str | None,
    limit: int = 20,
    *,
    include_person_id: bool = False,
) -> list[dict]:
    """
    Match candidates to a referred role using Career DNA graph.
    Returns ranked candidate list (anonymised — no PII).
    """
    candidates = await run_query("""
        MATCH (p:Person)-[hs:HAS_SKILL]->(s:Skill)
        WHERE p.deleted_at IS NULL
          AND (
            coalesce(s.id, s.canonical_id) IN $skills OR
            coalesce(s.taxonomy_id, s.canonical_id) IN $skills OR
            coalesce(s.name, s.display_name) IN $skills
          )
        WITH p,
             coalesce(s.taxonomy_id, s.canonical_id, s.id) AS matched_skill,
             max(hs.confidence) AS skill_confidence
        WITH p, COUNT(DISTINCT matched_skill) AS skill_matches,
             SUM(skill_confidence) AS total_conf
        WHERE skill_matches >= 1
        MATCH (p)-[:HELD_ROLE]->(r:Role)
        WHERE r.seniority_band = $seniority OR $seniority = 'any'
        WITH p, skill_matches, total_conf,
             COLLECT(DISTINCT r.title)[0] AS latest_role,
             COLLECT(DISTINCT r.company)[0] AS latest_company
        RETURN p.id AS internal_person_id,
               latest_role, latest_company,
               skill_matches, round(total_conf / skill_matches, 2) AS avg_confidence
        ORDER BY skill_matches DESC, avg_confidence DESC
        LIMIT $limit
    """, {
        "skills": required_skills,
        "seniority": seniority or "any",
        "limit": limit,
    })

    rows = [dict(candidate) for candidate in candidates]
    erased = await erased_person_ids(
        str(row.get("internal_person_id", ""))
        for row in rows
    )
    visible = []
    for row in rows:
        person_id = str(row.pop("internal_person_id", ""))
        if not person_id or person_id in erased:
            continue
        row.pop("person_id", None)
        if include_person_id:
            row["person_id"] = person_id
        row["display_name"] = f"Candidate {len(visible) + 1}"
        visible.append(row)
    return visible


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
